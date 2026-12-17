# Provider scrapers

Read-only prototypes for public odds pages. No login, betting, account automation,
CAPTCHA bypass, proxy rotation, or concurrent polling.

## Bet365: current scope

- Source: public Spanish homepage (`https://www.bet365.es/#/HO/`) plus all accessible A-Z sport routes.
- Data: **1X2** and **moneyline** result markets only.
- One output record per selection, with decimal odds and a `market` field.
- Saves the rendered HTML before parsing, then appends JSONL or CSV.
- One request per invocation; no automatic retries or scheduler.

The scraper starts on the public homepage, visits highlighted sport tabs, then
discovers accessible A-Z sport routes from Bet365's public header response.
Routes that return unavailable/closed pages are skipped; no retries or access
control bypass is attempted.

The section header decides which market a row is:

| Header | Market | Selections | Taken |
|---|---|---|---|
| `1 X 2` | `1X2` | home / draw / away | yes |
| `1 2` | `moneyline` | home / away | yes |
| `Hándicap / Total / Línea de dinero` | — | — | **skipped** |

Spread/total grids are skipped because they need a line value the schema does
not model. Events that appear in more than one tab are deduplicated by sport,
event, market, and selection.

### Sport resolution

Each tab name is mapped to a stable sport identifier by `resolve_sport()`:

1. **Exact match** against `SPORT_BY_TAB` (54 entries) — covers every sport the
   site lists, including boxing, MMA, American football, Australian football,
   handball, volleyball, baseball, cricket, golf, cycling, motorsport, racing,
   and winter sports.
2. **Keyword fallback** against `SPORT_KEYWORDS` — handles tabs whose name
   changes with the event, such as `WTA Limoges` → `tennis`.
3. **Slug fallback** — an unrecognised name becomes a slug (`Curling Mixto` →
   `curling-mixto`) instead of a bare `unknown`, so new sports stay
   distinguishable in the output.

Because coverage depends on what is open and accessible at capture time, the
number of events varies. The latest automatic run produced 55 events / 159
quotes across football, esports football, tennis, and darts.

The homepage does not expose a complete event start timestamp. The output
preserves `event_date_label` and `event_time_local` verbatim. It does **not**
guess the year or timezone-convert an incomplete date.

## Setup

From the repository root, using the project virtual environment:

```powershell
& .\.venv\Scripts\python.exe -m pip install -r scrap_providers\requirements.txt
& .\.venv\Scripts\python.exe -m playwright install chromium
```

## Run

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.bet365
```

CSV instead of JSONL:

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.bet365 --format csv
```

Capture only highlighted homepage tabs:

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.bet365 --homepage-only
```

Capture only the initially selected tab:

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.bet365 --single-tab
```

Use `--headed` to watch the browser and `--print-json` to inspect every field.
Generated files are local artifacts under `scrap_providers/data/`:

```text
raw/bet365/YYYY-MM-DD/hhmmss-ms.html
quotes/bet365/YYYY-MM-DD.jsonl   # or .csv
```

## Parse saved HTML offline

`--html-file` reads an existing rendered HTML capture and does not launch
Chromium or make a network request. The original file is referenced by
`raw_file`; it is not copied or modified. Normalized quotes are still appended
to the selected JSONL/CSV output. Use `--url` to preserve the page's source URL.

```powershell
& .\.venv\Scripts\python.exe -m scrap_providers.bet365 --html-file scrap_providers\data\raw\bet365\2026-12-17\162954-240.html
```

Both entry points share the same parser and the same `parse_and_store()` tail,
so a saved capture and a live run produce identical records.

## How market type is decided

Every market on the page uses the **same row markup** (`div.cpr-07` with
`span.cpr-d7` participants and `span[data-content]` prices). What differs is the
section header:

| Header | Prices | Treated as |
|---|---|---|
| `1 X 2` | 3 | **captured as 1X2** |
| `1 2` | 2 | **captured as moneyline** |
| `Hándicap / Total / Línea de dinero` | 6 | skipped (spread grid) |

So the parser reads the header to classify a section, then validates that the
row has exactly three prices for `1X2` or exactly two for `moneyline`. There is
no separate parser per page type.

## Offline tests

```powershell
& .\.venv\Scripts\python.exe -m unittest discover -s scrap_providers\tests -v
```

The HTML fixtures are synthetic and contain no copied site assets. Tests do not
make network requests.

## Next decisions

1. Add a canonical event start time only when the source supplies enough data.
2. Decide whether JSONL, CSV, or both are needed downstream.
3. Add snapshot history before introducing any scheduled capture.

Check the site's current terms and robots rules before expanding coverage. Stop
on access blocks or CAPTCHAs rather than attempting to circumvent them.
