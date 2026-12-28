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

## Markets

We are only interested in two match-result markets:

- **1X2**: three-way result (home, draw, away).
- **Moneyline**: two-way result (home, away), for sports without a draw.

All other markets, such as totals, handicaps, and player props, are out of scope.

## Sports

We are interested in these sports, the union of those selected across all providers:

- American football
- Australian football
- Badminton
- Bandy
- Baseball
- Basketball
- Beach volleyball
- Billiards
- Bowling
- Boxing
- Chess
- Combat sports (other)
- Cricket
- Curling
- Darts
- Disc golf
- Esports
- Floorball
- Football
- Futsal
- Gaelic football
- Golf
- Handball
- Hockey
- Hurling
- Ice hockey
- Lacrosse
- MMA
- Padel
- Pelota
- Pro wrestling (WWE)
- Rugby league
- Rugby union
- Snooker
- Squash
- Table tennis
- Tennis
- Volleyball
- Water polo
- Wrestling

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

# Run captures with custom concurrency
& .\.venv\Scripts\python.exe run_all.py --parallel 5

# Run the scraper
& .\.venv\Scripts\python.exe -m scrap_providers.providers.bet365

# Scan quotes only
& .\.venv\Scripts\python.exe -m surebet.find_arbitrage

# Parse a saved HTML capture offline (no network)
& .\.venv\Scripts\python.exe -m scrap_providers.providers.bet365 --html-file scrap_providers\data\raw\bet365\<date>\<file>.html

# Offline tests
& .\.venv\Scripts\python.exe -m unittest discover -s scrap_providers\tests -v
```

Four provider captures run at a time by default, starting with the slowest. Use
`--parallel N` to change the limit; each capture needs memory for a browser. The
arbitrage scan runs each time a provider finishes, using the providers finished so
far, and once more at the end with all of them.

Choosing the interactive “Rerun providers, then calculate arbitrage” mode empties
`scrap_providers/data/raw/` and `scrap_providers/data/quotes/` before starting
captures, so providers begin from clean capture directories.

To monitor filtered opportunities after the initial run:

```powershell
& .\.venv\Scripts\python.exe run_all.py --monitor --monitor-interval 60
```

Monitoring starts with opportunities whose gross ROI is from 0% through 8%
(inclusive), reruns only providers involved in those opportunities, and records
active lifetime and closed incidents in `scrap_providers/data/opportunity_tracking.json`.

When run interactively without stage flags, `run_all.py` asks whether to rerun
providers and calculate arbitrage, or to run only the arbitrage calculator.
Use `--skip-captures` for calculator-only runs and `--skip-arbitrage` for
provider-only runs in scripts or other non-interactive sessions.

## Telegram messages

While providers are being captured, each partial scan that finds opportunities
sends all the current ones to Telegram, so an opportunity is repeated until the run
ends or it disappears. Every run that reaches the final scan ends with a summary:
opportunities with their league and start time, the amount to bet on each outcome per 100 €, the guaranteed
return with those bets, the age of their odds, and providers that failed. Bets
use at most one decimal, so the return can be slightly below the gross margin.
Opportunities that make no profit with those bets are discarded by the scanner.
Each bet links to the match page on Betsson, Sportium, and OlyBet, and to the site's
general page elsewhere. Amounts are not filled in on the site; type them in.
A warning lists each site's league and time when their start times differ by more
than 30 minutes, because the odds may belong to different matches.

1. In Telegram, send `/newbot` to `@BotFather` and copy the token.
2. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`.
3. Send your new bot any message, then link your chat and get a test message:

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.common_functions.telegram --setup
```

Only opportunities from 0% through 8% gross ROI are sent. To ask from your phone
which of them are still available, keep the bot running and send it `/check`:

```powershell
& .\.venv\Scripts\python.exe telegram_bot.py
```

It recaptures only the sites involved and answers using only those fresh odds.
It ignores every chat except yours, and refuses while another run is in progress.

Use `--test` instead of `--setup` to resend the test message, and
`run_all.py --no-telegram` to run without sending. Never commit `.env`.

## Not tracked

Scraped runtime artifacts live under `scrap_providers/data/` and are git-ignored
(see `.gitignore` and `scrap_providers/data/.gitignore`). Only fixtures and
source are versioned.
