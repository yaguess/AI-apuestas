# AI-apuestas

Tooling for analysing sports-betting odds: a read-only provider scraper and an
arbitrage ("surebet") sizing module.

## Contents

| Path | Purpose |
|---|---|
| `scrap_providers/` | Read-only scraper that captures and parses public odds pages into JSONL/CSV. See `scrap_providers/README.md`. |
| `surebet/` | Pure, I/O-free records and math for arbitrage sizing and financial evaluation. |
| `build_providers_xlsx.py` | Builds `proveedores.xlsx` from the provider catalogue. |
| `build_scraper_excalidraw.py` | Generates the Excalidraw architecture diagrams. |
| `*.excalidraw`, `*.svg`, `plan.html` | Design/planning artifacts. |

## Scope and ethics

Read-only prototypes over **public** odds pages. No login, betting, account
automation, CAPTCHA bypass, proxy rotation, or concurrent polling. Stop on
access blocks rather than attempting to circumvent them, and check each site's
current terms and robots rules before expanding coverage.

## Setup

From the repository root, using the project virtual environment:

```powershell
& .\.venv\Scripts\python.exe -m pip install -r scrap_providers\requirements.txt
& .\.venv\Scripts\python.exe -m playwright install chromium
```

## Common commands

```powershell
# Run every provider, then scan stored quotes for arbitrage opportunities
& .\.venv\Scripts\python.exe run_all.py

# Run captures with custom concurrency/time limits
& .\.venv\Scripts\python.exe run_all.py --parallel 5 --timeout 120

# Run the scraper
& .\.venv\Scripts\python.exe -m scrap_providers.providers.bet365

# Scan quotes only
& .\.venv\Scripts\python.exe -m surebet.find_arbitrage

# Parse a saved HTML capture offline (no network)
& .\.venv\Scripts\python.exe -m scrap_providers.providers.bet365 --html-file scrap_providers\data\raw\bet365\<date>\<file>.html

# Offline tests
& .\.venv\Scripts\python.exe -m unittest discover -s scrap_providers\tests -v
```

Provider captures all run concurrently by default (the worker count equals the
number of discovered providers). Use `--parallel N` to set a lower limit. The
arbitrage scan starts after every provider capture has finished.

When run interactively without stage flags, `run_all.py` asks whether to rerun
providers and calculate arbitrage, or to run only the arbitrage calculator.
Use `--skip-captures` for calculator-only runs and `--skip-arbitrage` for
provider-only runs in scripts or other non-interactive sessions.

## Not tracked

Scraped runtime artifacts live under `scrap_providers/data/` and are git-ignored
(see `.gitignore` and `scrap_providers/data/.gitignore`). Only fixtures and
source are versioned.
