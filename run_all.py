"""
Run every provider and scan the resulting quotes for arbitrage opportunities.

"""

from __future__ import annotations

import argparse
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    try:
        result = subprocess.run(
            command,
            cwd=_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or "") + "\n" + (error.stderr or "")
        return provider, 124, output[-4000:]
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    return provider, result.returncode, output[-4000:]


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
            try:
                _, exit_code, output = future.result()
            except Exception as error:
                exit_code, output = 1, str(error)
            results[provider] = (exit_code, output)
            print(f"[{provider}] exit={exit_code}")
    return results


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
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--data-dir", type=Path, default=_ROOT / "scrap_providers" / "data")
    parser.add_argument("--skip-captures", action="store_true")
    parser.add_argument("--skip-arbitrage", action="store_true")
    return parser


def main() -> int:
    """
    Run provider captures and arbitrage analysis.

    Returns
    -------
    int
        Zero when the requested stages complete, otherwise a non-zero status.
    """
    args = build_parser().parse_args()
    if args.parallel < 1:
        print("--parallel must be at least 1", file=sys.stderr)
        return 2
    if args.timeout < 1:
        print("--timeout must be at least 1", file=sys.stderr)
        return 2

    providers = provider_names()
    if not args.skip_captures:
        print(f"Running {len(providers)} providers with parallelism={args.parallel}")
        results = run_providers(providers, args.parallel, args.timeout)
        failed = [name for name, (code, _) in results.items() if code != 0]
        if failed:
            print("Provider failures/timeouts: " + ", ".join(sorted(failed)))

    if not args.skip_arbitrage:
        return run_arbitrage(args.data_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
