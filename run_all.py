"""
Run every provider and scan the resulting quotes for arbitrage opportunities.

"""

from __future__ import annotations

import argparse
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path


_ROOT = Path(__file__).resolve().parent
_PROVIDERS_DIR = _ROOT / "scrap_providers" / "providers"
_PYTHON = Path(sys.executable)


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


def run_provider(provider: str, timeout: int) -> tuple[str, int, str]:
    """
    Run one provider module and return its exit status.

    Parameters
    ----------
    provider : str
        Provider package name.
    timeout : int
        Maximum runtime in seconds.

    Returns
    -------
    tuple[str, int, str]
        Provider name, exit code, and captured output.
    """
    command = [str(_PYTHON), "-m", f"scrap_providers.providers.{provider}"]
    print(f"[{provider}] starting live capture", flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=_ROOT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return provider, 124, "Timed out"
    return provider, result.returncode, ""


def run_providers(providers: list[str], parallel: int, timeout: int) -> dict[str, tuple[int, str]]:
    """
    Run provider captures with bounded parallelism.

    Parameters
    ----------
    providers : list[str]
        Provider package names.
    parallel : int
        Maximum provider captures running concurrently.
    timeout : int
        Maximum runtime per provider in seconds.

    Returns
    -------
    dict[str, tuple[int, str]]
        Provider exit codes and final captured output.
    """
    results: dict[str, tuple[int, str]] = {}
    with ThreadPoolExecutor(max_workers=parallel) as executor:
        futures = {
            executor.submit(run_provider, provider, timeout): provider
            for provider in providers
        }
        for future in as_completed(futures):
            provider = futures[future]
            _, exit_code, output = provider_future_result(future)
            results[provider] = (exit_code, output)
            print(f"[{provider}] exit={exit_code}")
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


def resolve_parallel(args: argparse.Namespace, provider_count: int) -> int | None:
    """
    Resolve requested provider parallelism or report invalid input.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line arguments.
    provider_count : int
        Number of discovered providers.

    Returns
    -------
    int or None
        Valid worker count, or None when the request is invalid.
    """
    parallel = max(1, provider_count) if args.parallel is None else args.parallel
    if parallel < 1:
        print("--parallel must be at least 1", file=sys.stderr)
        return None
    return parallel


def run_capture_stage(providers: list[str], parallel: int, timeout: int) -> None:
    """
    Run provider captures and report failures.

    Parameters
    ----------
    providers : list[str]
        Provider package names.
    parallel : int
        Maximum provider captures running concurrently.
    timeout : int
        Maximum runtime per provider in seconds.
    """
    print(f"Running {len(providers)} providers with parallelism={parallel}")
    print("Live provider captures remain enabled; Chromium will be launched by providers.")
    results = run_providers(providers, parallel, timeout)
    failed = [name for name, (code, _) in results.items() if code != 0]
    if failed:
        print("Provider failures/timeouts: " + ", ".join(sorted(failed)))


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
        default=None,
        help="Maximum provider captures running concurrently; default is all providers.",
    )
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--data-dir", type=Path, default=_ROOT / "scrap_providers" / "data")
    parser.add_argument("--skip-captures", action="store_true")
    parser.add_argument("--skip-arbitrage", action="store_true")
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
    if not skip_captures:
        run_capture_stage(providers, parallel, args.timeout)
    if not skip_arbitrage:
        return run_arbitrage(args.data_dir)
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
    if args.timeout < 1:
        print("--timeout must be at least 1", file=sys.stderr)
        return 2

    providers = provider_names()
    parallel = resolve_parallel(args, len(providers))
    if parallel is None:
        return 2
    return run_requested_stages(args, providers, parallel)


if __name__ == "__main__":
    raise SystemExit(main())
