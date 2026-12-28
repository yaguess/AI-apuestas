"""
Run every provider and scan the resulting quotes for arbitrage opportunities.

"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable

from scrap_providers.common_functions.run_lock import RunInProgressError, run_lock
from scrap_providers.common_functions.telegram import (
    TelegramError,
    load_config,
    send_blocks,
)
from surebet.alert_message import build_progress_summary, build_run_summary
from surebet.find_arbitrage import (
    find_opportunities,
    json_opportunity,
    latest_quotes,
    print_opportunities,
)
from surebet.opportunity_tracking import (
    close_active,
    opportunity_id,
    update_tracking,
)


_ROOT = Path(__file__).resolve().parent
_PROVIDERS_DIR = _ROOT / "scrap_providers" / "providers"
_PYTHON = Path(sys.executable)

# What: Provider captures run side by side unless --parallel says otherwise.
# Business rule: Each capture drives its own browser; more than a few exhaust a
# home computer's memory, which makes pages time out.
# Units: Count of providers.
DEFAULT_PARALLEL = 4

# What: Providers scheduled after fast providers.
# Business rule: The longest captures are scheduled after fast providers.
# Format: Provider package names, slowest first.
SLOWEST_PROVIDERS = ("betfair", "codere", "betsson", "bwin", "winamax", "sportium", "luckia", "olybet")


def provider_names() -> list[str]:
    """
    List provider packages that expose a runnable __main__ module.

    Returns
    -------
    list[str]
        Alphabetically sorted provider package names.
    """
    return sorted(
        path.name
        for path in _PROVIDERS_DIR.iterdir()
        if path.is_dir()
        and path.name != "__pycache__"
        and (path / "__main__.py").is_file()
    )


def run_provider(provider: str) -> tuple[str, int, str]:
    """
    Run one provider module and return its exit status.

    Parameters
    ----------
    provider : str
        Provider package name.

    Returns
    -------
    tuple[str, int, str]
        Provider name, exit code, and captured output.
    """
    command = [str(_PYTHON), "-m", f"scrap_providers.providers.{provider}"]
    print(f"[{provider}] starting live capture", flush=True)
    started = time.monotonic()
    result = subprocess.run(
        command,
        cwd=_ROOT,
    )
    print(f"[{provider}] took {(time.monotonic() - started) / 60:.1f} min", flush=True)
    return provider, result.returncode, ""


def slowest_last(providers: list[str]) -> list[str]:
    """
    Order providers so the slowest captures start last.

    Parameters
    ----------
    providers : list[str]
        Provider package names.

    Returns
    -------
    list[str]
        Fast providers, then the slowest providers.
    """
    ranks = {name: rank for rank, name in enumerate(SLOWEST_PROVIDERS)}
    return sorted(providers, key=lambda name: (name in SLOWEST_PROVIDERS, ranks.get(name, len(ranks))))


def run_providers(
    providers: list[str],
    parallel: int,
    on_progress: Callable[[list[str]], None] | None = None,
) -> dict[str, tuple[int, str]]:
    """
    Run provider captures with bounded parallelism.

    Parameters
    ----------
    providers : list[str]
        Provider package names.
    parallel : int
        Maximum provider captures running concurrently.
    on_progress : Callable[[list[str]], None] or None
        Called with the providers finished so far after each capture except the
        last. The other captures keep running meanwhile.

    Returns
    -------
    dict[str, tuple[int, str]]
        Provider exit codes and final captured output.
    """
    results: dict[str, tuple[int, str]] = {}
    with ThreadPoolExecutor(max_workers=parallel) as executor:
        futures = {
            executor.submit(run_provider, provider): provider
            for provider in slowest_last(providers)
        }
        for future in as_completed(futures):
            provider = futures[future]
            _, exit_code, output = provider_future_result(future)
            results[provider] = (exit_code, output)
            print(f"[{provider}] exit={exit_code}")
            if on_progress is not None and len(results) < len(providers):
                on_progress(list(results))
    return results


def provider_future_result(
    future: Future[tuple[str, int, str]],
) -> tuple[str, int, str]:
    """
    Convert a provider future outcome into a runnable result.

    Parameters
    ----------
    future : Future[tuple[str, int, str]]
        Provider future with a result method.

    Returns
    -------
    tuple[str, int, str]
        Provider name, exit code, and error output.
    """
    try:
        return future.result()
    except Exception as error:
        return "", 1, str(error)


def run_arbitrage(data_dir: Path) -> int:
    """
    Run the cross-provider arbitrage scanner.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.

    Returns
    -------
    int
        Scanner process exit code.
    """
    return subprocess.run(
        [str(_PYTHON), "-m", "surebet.find_arbitrage", "--data-dir", str(data_dir)],
        cwd=_ROOT,
    ).returncode


def scan_arbitrage(data_dir: Path) -> list[dict]:
    """
    Run the arbitrage scanner and return JSON opportunities.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.

    Returns
    -------
    list[dict]
        JSON-safe opportunity records.
    """
    result = subprocess.run(
        [
            str(_PYTHON),
            "-m",
            "surebet.find_arbitrage",
            "--data-dir",
            str(data_dir),
            "--json",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def filtered_candidates(opportunities: list[dict]) -> list[dict]:
    """
    Select opportunities whose gross ROI is between zero and eight percent.

    Parameters
    ----------
    opportunities : list[dict]
        JSON-safe opportunity records.

    Returns
    -------
    list[dict]
        Filtered opportunity records.
    """
    return [
        opportunity
        for opportunity in opportunities
        if Decimal("0") <= Decimal(opportunity["gross_roi"]) <= Decimal("0.08")
    ]


def opportunity_providers(opportunities: list[dict], available: set[str]) -> list[str]:
    """
    Find provider modules involved in one or more opportunities.

    Parameters
    ----------
    opportunities : list[dict]
        JSON-safe opportunity records.
    available : set[str]
        Discovered provider package names.

    Returns
    -------
    list[str]
        Provider modules that should be recaptured.
    """
    providers = {
        provider
        for opportunity in opportunities
        for _, provider in opportunity["best"].values()
        if provider in available
    }
    return sorted(providers)


def monitor_opportunities(
    data_dir: Path,
    tracking_file: Path,
    interval_seconds: float,
    available: set[str],
    initial: list[dict],
) -> None:
    """
    Recapture involved providers and track selected opportunities until closure.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.
    tracking_file : Path
        Tracking JSON file.
    interval_seconds : float
        Delay between monitoring cycles in seconds.
    available : set[str]
        Discovered provider package names.
    initial : list[dict]
        Initially selected opportunities.
    """
    update_tracking(tracking_file, initial)
    active_ids = {opportunity_id(item) for item in initial}
    print(
        f"Monitoring {len(active_ids)} filtered opportunity/ies "
        f"every {interval_seconds:g} seconds."
    )
    try:
        while active_ids:
            providers = opportunity_providers(initial, available)
            if not providers:
                break
            print("Recapturing involved providers: " + ", ".join(providers))
            run_capture_stage(providers, DEFAULT_PARALLEL)
            observed = filtered_candidates(scan_arbitrage(data_dir))
            observed = [item for item in observed if opportunity_id(item) in active_ids]
            state = update_tracking(tracking_file, observed, allowed_ids=active_ids)
            active_ids = set(state["active"])
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        close_active(tracking_file)
        print("\nMonitoring stopped; active opportunities were closed.")


def select_run_mode() -> tuple[bool, bool]:
    """
    Ask whether to rerun providers or run only the arbitrage calculator.

    Returns
    -------
    tuple[bool, bool]
        Whether provider captures and the arbitrage stage should be skipped.
    """
    if not sys.stdin.isatty():
        return False, False

    print("Select run mode:")
    print("  1. Rerun providers, then calculate arbitrage (default)")
    print("  2. Run arbitrage calculator only")
    while True:
        choice = input("Choice [1]: ").strip().lower()
        if choice in ("", "1"):
            return False, False
        if choice in ("2", "arbitrage", "arbitrage only"):
            return True, False
        print("Please enter 1 or 2.")


def resolve_parallel(args: argparse.Namespace) -> int | None:
    """
    Resolve requested provider parallelism or report invalid input.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line arguments.

    Returns
    -------
    int or None
        Valid worker count, or None when the request is invalid.
    """
    if args.parallel < 1:
        print("--parallel must be at least 1", file=sys.stderr)
        return None
    return args.parallel


def run_capture_stage(
    providers: list[str],
    parallel: int,
    on_progress: Callable[[list[str]], None] | None = None,
) -> list[str]:
    """
    Run provider captures and report failures.

    Parameters
    ----------
    providers : list[str]
        Provider package names.
    parallel : int
        Maximum provider captures running concurrently.
    on_progress : Callable[[list[str]], None] or None
        Called with the providers finished so far after each capture except the
        last.

    Returns
    -------
    list[str]
        Alphabetically sorted providers whose capture failed.
    """
    print(f"Running {len(providers)} providers with parallelism={parallel}")
    print("Live provider captures remain enabled; Chromium will be launched by providers.")
    results = run_providers(providers, parallel, on_progress)
    failed = sorted(name for name, (code, _) in results.items() if code != 0)
    if failed:
        print("Provider failures/timeouts: " + ", ".join(failed))
    return failed


def notify(blocks: list[str]) -> None:
    """
    Send a run summary to Telegram.

    Parameters
    ----------
    blocks : list[str]
        Text blocks to send.

    Note
    ----
    A notification failure is printed but never fails the run itself.
    """
    try:
        send_blocks(load_config(), blocks)
        print("Telegram message sent.")
    except TelegramError as error:
        print(f"Telegram message not sent: {error}", file=sys.stderr)


def report_progress(
    data_dir: Path, finished: list[str], total: int, telegram: bool
) -> None:
    """
    Scan the finished providers and report the opportunities found so far.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.
    finished : list[str]
        Providers whose capture has ended.
    total : int
        Number of providers in the run.
    telegram : bool
        Whether to send the opportunities to Telegram.

    Note
    ----
    A scan failure is printed but never stops the captures. Nothing is sent
    while there are no opportunities.
    """
    try:
        found = find_opportunities(latest_quotes(data_dir, finished))
    except (OSError, ValueError, ArithmeticError) as error:
        print(f"Partial arbitrage scan failed: {error}", file=sys.stderr)
        return
    print(f"Partial arbitrage scan, {len(finished)}/{total} providers finished:")
    print_opportunities(found)
    candidates = filtered_candidates([json_opportunity(item) for item in found])
    if telegram and candidates:
        now = datetime.now().astimezone()
        notify(build_progress_summary(candidates, len(finished), total, now))


def clear_capture_directory(directory: Path) -> None:
    """
    Delete every file and subdirectory inside one capture directory.

    Parameters
    ----------
    directory : Path
        Raw or quote capture directory to empty.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for entry in directory.iterdir():
        if entry.is_symlink() or entry.is_file():
            entry.unlink()
        elif entry.is_dir():
            shutil.rmtree(entry)


def clear_capture_data(data_dir: Path) -> None:
    """
    Empty the provider raw and quote capture directories.

    Parameters
    ----------
    data_dir : Path
        Capture root containing raw and quotes directories.

    """
    resolved_data_dir = data_dir.resolve()
    for directory_name in ("raw", "quotes"):
        directory = (resolved_data_dir / directory_name).resolve()
        if directory.parent != resolved_data_dir:
            continue
        clear_capture_directory(directory)
    print("Cleared raw and quotes capture directories.")


def build_parser() -> argparse.ArgumentParser:
    """
    Build the all-provider runner command-line parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser.
    """
    parser = argparse.ArgumentParser(
        description="Run all provider captures and then scan quote files for arbitrage."
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=DEFAULT_PARALLEL,
        help=f"Maximum provider captures running concurrently; default is {DEFAULT_PARALLEL}.",
    )
    parser.add_argument("--data-dir", type=Path, default=_ROOT / "scrap_providers" / "data")
    parser.add_argument("--skip-captures", action="store_true")
    parser.add_argument("--skip-arbitrage", action="store_true")
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Do not send opportunities or the run summary to Telegram.",
    )
    parser.add_argument(
        "--monitor",
        action="store_true",
        help="After the initial scan, monitor 0-8%% opportunities until they disappear.",
    )
    parser.add_argument(
        "--monitor-interval",
        type=float,
        default=60.0,
        help="Seconds between monitoring recaptures; default is 60.",
    )
    parser.add_argument(
        "--tracking-file",
        type=Path,
        default=_ROOT / "scrap_providers" / "data" / "opportunity_tracking.json",
    )
    return parser


def run_requested_stages(
    args: argparse.Namespace,
    providers: list[str],
    parallel: int,
) -> int:
    """
    Run the stages selected by arguments or the interactive prompt.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line arguments.
    providers : list[str]
        Provider package names.
    parallel : int
        Maximum provider captures running concurrently.

    Returns
    -------
    int
        Requested stages exit status.
    """
    skip_captures = args.skip_captures
    skip_arbitrage = args.skip_arbitrage
    if not skip_captures and not skip_arbitrage:
        skip_captures, skip_arbitrage = select_run_mode()
    failed: list[str] = []
    if not skip_captures:
        clear_capture_data(args.data_dir)
        on_progress = None
        if not skip_arbitrage:
            def on_progress(finished: list[str]) -> None:
                report_progress(
                    args.data_dir, finished, len(providers), not args.no_telegram
                )
        failed = run_capture_stage(providers, parallel, on_progress)
    if not skip_arbitrage:
        status = run_arbitrage(args.data_dir)
        if status != 0:
            return status
        candidates = filtered_candidates(scan_arbitrage(args.data_dir))
        update_tracking(args.tracking_file, candidates)
        if not args.no_telegram:
            notify(build_run_summary(candidates, failed, datetime.now().astimezone()))
        if args.monitor:
            if candidates:
                monitor_opportunities(
                    args.data_dir,
                    args.tracking_file,
                    args.monitor_interval,
                    set(providers),
                    candidates,
                )
            else:
                print("No opportunities in the 0-8% gross-ROI range to monitor.")
        return status
    return 0


def main() -> int:
    """
    Run provider captures and arbitrage analysis.

    Returns
    -------
    int
        Zero when the requested stages complete, otherwise a non-zero status.
    """
    args = build_parser().parse_args()
    if args.monitor_interval <= 0:
        print("--monitor-interval must be greater than 0", file=sys.stderr)
        return 2
    providers = provider_names()
    parallel = resolve_parallel(args)
    if parallel is None:
        return 2
    try:
        with run_lock(args.data_dir):
            return run_requested_stages(args, providers, parallel)
    except RunInProgressError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
