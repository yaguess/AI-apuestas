"""Generate an Excalidraw diagram of the Bet365 scraper code organization.

The diagram follows the real data flow:

    CLI -> capture (live or offline) -> raw HTML checkpoint -> parse -> store -> quotes

The raw HTML is an intermediate artefact written by the live scraper *before*
parsing, and read back by the offline path. Only the quotes file is terminal.

Run:
    .\\.venv\\Scripts\\python.exe build_scraper_excalidraw.py
"""

from __future__ import annotations

import json
from pathlib import Path

OUT_PATH = Path(__file__).with_name("scraper_arquitectura.excalidraw")

_state = 987654321


def _rand() -> int:
    global _state
    _state = (_state * 1103515245 + 12345) % (2**31)
    return _state


elements: list[dict] = []

# --- Geometry -----------------------------------------------------------
SPINE_X = 600
SPINE_W = 300
SIDE_W = 300
LEFT_X = 180
RIGHT_X = 1020

CORE = "#0891b2"
CORE_FILL = "#cffafe"
ENTRY = "#2563eb"
ENTRY_FILL = "#e8f0fe"
DATA = "#059669"
DATA_FILL = "#d1fae5"
CHECK = "#d97706"       # intermediate artefact
CHECK_FILL = "#fef3c7"
FINAL = "#7c3aed"       # terminal output
FINAL_FILL = "#ede9fe"
SUPPORT = "#6b7280"
SUPPORT_FILL = "#f3f4f6"


def _text(
    el_id: str,
    x: float,
    y: float,
    w: float,
    h: float,
    content: str,
    *,
    size: int = 14,
    color: str = "#1e1e1e",
    align: str = "left",
    valign: str = "top",
    container: str | None = None,
) -> dict:
    return {
        "type": "text",
        "version": 1,
        "versionNonce": _rand(),
        "isDeleted": False,
        "id": el_id,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "angle": 0,
        "x": x,
        "y": y,
        "width": w,
        "height": h,
        "strokeColor": color,
        "backgroundColor": "transparent",
        "seed": _rand(),
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
        "text": content,
        "fontSize": size,
        "fontFamily": 2,
        "textAlign": align,
        "verticalAlign": valign,
        "containerId": container,
        "originalText": content,
        "lineHeight": 1.25,
        "baseline": round(size * 0.86),
        "autoResize": True,
    }


def _rect(
    el_id: str,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    stroke: str,
    fill: str,
    text_id: str | None = None,
    radius: int = 3,
    dashed: bool = False,
) -> dict:
    return {
        "type": "rectangle",
        "version": 1,
        "versionNonce": _rand(),
        "isDeleted": False,
        "id": el_id,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "dashed" if dashed else "solid",
        "roughness": 1,
        "opacity": 100,
        "angle": 0,
        "x": x,
        "y": y,
        "width": w,
        "height": h,
        "strokeColor": stroke,
        "backgroundColor": fill,
        "seed": _rand(),
        "groupIds": [],
        "frameId": None,
        "roundness": {"type": radius},
        "boundElements": [{"type": "text", "id": text_id}] if text_id else [],
        "updated": 1,
        "link": None,
        "locked": False,
    }


def _arrow(
    el_id: str,
    start_id: str,
    end_id: str,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    color: str = "#6b7280",
    dashed: bool = False,
) -> dict:
    (sx, sy), (ex, ey) = start, end
    return {
        "type": "arrow",
        "version": 1,
        "versionNonce": _rand(),
        "isDeleted": False,
        "id": el_id,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "dashed" if dashed else "solid",
        "roughness": 1,
        "opacity": 100,
        "angle": 0,
        "x": sx,
        "y": sy,
        "width": abs(ex - sx),
        "height": abs(ey - sy),
        "strokeColor": color,
        "backgroundColor": "transparent",
        "seed": _rand(),
        "groupIds": [],
        "frameId": None,
        "roundness": {"type": 2},
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
        "points": [[0, 0], [ex - sx, ey - sy]],
        "lastCommittedPoint": None,
        "startBinding": {"elementId": start_id, "focus": 0, "gap": 4},
        "endBinding": {"elementId": end_id, "focus": 0, "gap": 4},
        "startArrowhead": None,
        "endArrowhead": "arrow",
        "elbowed": False,
    }


def box(
    el_id: str,
    x: float,
    y: float,
    w: float,
    h: float,
    content: str,
    *,
    stroke: str = ENTRY,
    fill: str = ENTRY_FILL,
    dashed: bool = False,
) -> None:
    tid = f"{el_id}-t"
    elements.append(
        _rect(el_id, x, y, w, h, stroke=stroke, fill=fill, text_id=tid, dashed=dashed)
    )
    elements.append(
        _text(tid, x, y, w, h, content, align="center", valign="middle", container=el_id)
    )


def section(marker_id: str, label_id: str, y: float, label: str, note: str = "") -> None:
    elements.append(_rect(marker_id, 60, y, 6, 26, stroke=ENTRY, fill=ENTRY, radius=2))
    elements.append(_text(label_id, 78, y - 4, 460, 25, label, size=20))
    if note:
        elements.append(
            _text(f"{label_id}-n", 560, y + 2, 620, 16, note, size=13, color="#9ca3af")
        )


# --- Header -------------------------------------------------------------
elements.append(_text("title", 60, 40, 1100, 42, "Scraper Bet365 — Flujo de datos", size=34))
elements.append(
    _text(
        "subtitle",
        60,
        92,
        1100,
        20,
        "El HTML crudo es un punto de control intermedio · solo las cuotas son salida final",
        size=14,
        color="#6b7280",
    )
)

# --- Core backdrop (behind the parse spine) -----------------------------
elements.append(
    _rect("core-bg", 540, 790, 420, 870, stroke="#a5f3fc", fill="#f0fdff", radius=3)
)
elements.append(
    _text("core-bg-t", 560, 806, 380, 20, "NÚCLEO COMPARTIDO", size=12, color="#0891b2")
)

# --- 01 Entrada ---------------------------------------------------------
section("s01", "s01l", 150, "01  Entrada", "un único punto de arranque")
box(
    "cli",
    SPINE_X,
    185,
    SPINE_W,
    100,
    "__main__.py — CLI\n\nargparse: --format, --html-file,\n--single-tab, --headed",
)

# --- 02 Captura ---------------------------------------------------------
section("s02", "s02l", 345, "02  Captura", "dos caminos, mismo contrato")
box(
    "scraper",
    LEFT_X,
    380,
    SIDE_W,
    140,
    "scraper.py — en vivo\n\nPlaywright, una sola sesión.\nRecorre cada pestaña de\ndeporte una vez y combina\nlos pods capturados.",
)
box(
    "offline",
    RIGHT_X,
    380,
    SIDE_W,
    140,
    "offline.py — sin red\n\nLee un HTML ya guardado.\nNo lanza navegador.\nMismo parser y mismo\ntramo final.",
)

# --- 03 Punto de control ------------------------------------------------
section("s03", "s03l", 570, "03  Punto de control", "artefacto intermedio, no salida")
box(
    "raw",
    450,
    605,
    600,
    95,
    "raw/bet365/YYYY-MM-DD/hhmmss-ms.html\n\nHTML renderizado tal cual se capturó.\n"
    "Permite reparsear sin volver a pedir la página.",
    stroke=CHECK,
    fill=CHECK_FILL,
)

# --- Origen del HTML (callout junto al punto de control) ----------------
box(
    "html-origin",
    70,
    605,
    360,
    140,
    "Origen del HTML\n\n"
    "Bet365 (web)\n"
    "→ Playwright renderiza\n"
    "→ page.locator(...).evaluate()\n"
    "→ variable html   (scraper.py:138)\n"
    "→ save_raw_html() (scraper.py:153)",
    stroke=CHECK,
    fill="#fffbeb",
    dashed=True,
)

# --- 04 Parseo ----------------------------------------------------------
section("s04", "s04l", 810, "04  Parseo", "el tipo de mercado lo decide el encabezado")
box(
    "parser",
    SPINE_X,
    845,
    SPINE_W,
    140,
    "parser.py — parse_homepage_markets\n\nMisma fila cpr-07 para todos\nlos mercados. El encabezado\ndecide:\n"
    "1 X 2 → 1X2 (3 cuotas)\n1 2 → moneyline (2 cuotas)\nHándicap → descartar",
    stroke=CORE,
    fill=CORE_FILL,
)

# --- Resolución de deporte (callout junto al parser) --------------------
box(
    "sport-map",
    RIGHT_X,
    845,
    SIDE_W,
    140,
    "resolve_sport()\n\n54 deportes exactos\n+ 26 palabras clave\n+ slug de respaldo\n\n"
    "Boxeo, MMA, NFL, fútbol\naustraliano, balonmano…",
    stroke=CORE,
    fill="#ecfeff",
    dashed=True,
)

# --- 05 Núcleo compartido ----------------------------------------------
section("s05", "s05l", 1035, "05  Núcleo compartido", "una sola ruta de datos")
box(
    "pipeline",
    SPINE_X,
    1070,
    SPINE_W,
    130,
    "pipeline.py\n\nparse_and_store()\n\nEl tramo común:\nparsear → almacenar.",
    stroke=CORE,
    fill=CORE_FILL,
)

# --- 06 Modelo ----------------------------------------------------------
section("s06", "s06l", 1245, "06  Modelo", "formato de salida común")
box(
    "models",
    SPINE_X,
    1280,
    SPINE_W,
    130,
    "models.py — Quote\n\nDataclass frozen con slots.\nOdds en Decimal.\nFecha en UTC ISO 8601.",
    stroke=DATA,
    fill=DATA_FILL,
)

# --- 07 Almacenamiento --------------------------------------------------
section("s07", "s07l", 1455, "07  Almacenamiento", "append-only")
box(
    "storage",
    SPINE_X,
    1490,
    SPINE_W,
    130,
    "storage.py\n\nappend_quotes()\nañade JSONL/CSV.\nConserva histórico.",
    stroke=DATA,
    fill=DATA_FILL,
)

# --- 08 Salida final ----------------------------------------------------
section("s08", "s08l", 1665, "08  Salida final", "único artefacto terminal")
box(
    "quotes",
    SPINE_X,
    1700,
    SPINE_W,
    110,
    "quotes/bet365/\nYYYY-MM-DD.jsonl  (o .csv)\n\nRegistros normalizados.",
    stroke=FINAL,
    fill=FINAL_FILL,
)

# --- Apoyo (dashed = relación secundaria) -------------------------------
box(
    "errors",
    RIGHT_X,
    1070,
    SIDE_W,
    130,
    "errors.py\n\nBet365Error\nBet365ParseError\n\nSin dependencias\ncirculares.",
    stroke=SUPPORT,
    fill=SUPPORT_FILL,
    dashed=True,
)
box(
    "tests",
    LEFT_X,
    1070,
    SIDE_W,
    130,
    "tests/\n\nFixtures sintéticos.\n19 pruebas offline.\nSin peticiones de red.",
    stroke=SUPPORT,
    fill=SUPPORT_FILL,
    dashed=True,
)

# --- Arrows -------------------------------------------------------------
# Entry fans out to the two capture paths.
elements.append(_arrow("a1", "cli", "scraper", (750, 285), (330, 380)))
elements.append(_arrow("a2", "cli", "offline", (750, 285), (1170, 380)))
# Live capture writes the checkpoint; offline reads it back.
elements.append(_arrow("a3", "scraper", "raw", (330, 520), (600, 605), color=CHECK))
elements.append(_arrow("a4", "raw", "offline", (1050, 652), (1170, 520), color=CHECK, dashed=True))
# Where the saved HTML actually comes from.
elements.append(_arrow("a12", "html-origin", "raw", (430, 675), (450, 675), color=CHECK))
# The checkpoint feeds the single parser.
elements.append(_arrow("a5", "raw", "parser", (750, 700), (750, 845)))
# The shared spine.
elements.append(_arrow("a6", "parser", "pipeline", (750, 985), (750, 1070)))
elements.append(_arrow("a7", "pipeline", "models", (750, 1200), (750, 1280)))
elements.append(_arrow("a8", "models", "storage", (750, 1410), (750, 1490)))
elements.append(_arrow("a9", "storage", "quotes", (750, 1620), (750, 1700)))
# Support relationships.
elements.append(_arrow("a10", "parser", "sport-map", (900, 915), (1020, 915), color=CORE, dashed=True))
elements.append(_arrow("a11", "tests", "pipeline", (480, 1135), (600, 1135), color=SUPPORT, dashed=True))
elements.append(_arrow("a13", "pipeline", "errors", (900, 1135), (1020, 1135), color=SUPPORT, dashed=True))

# --- Edge labels --------------------------------------------------------
elements.append(_text("lbl-write", 300, 545, 220, 18, "escribe", size=12, color=CHECK))
elements.append(_text("lbl-read", 1080, 545, 220, 18, "lee", size=12, color=CHECK))

# --- Footer -------------------------------------------------------------
elements.append(
    _text(
        "footer",
        60,
        1870,
        1100,
        40,
        "Herramienta de recolección de solo lectura: no ejecuta apuestas ni automatiza cuentas.\n"
        "Contrastar términos de uso y normativa con fuentes oficiales (DGOJ).",
        size=12,
        color="#9ca3af",
    )
)

# --- Serialize ----------------------------------------------------------
for i, el in enumerate(elements, start=1):
    el["index"] = f"a{i:04d}"

document = {
    "type": "excalidraw",
    "version": 2,
    "source": "https://marketplace.visualstudio.com/items?itemName=pomdtr.excalidraw-editor",
    "elements": elements,
    "appState": {
        "gridSize": 20,
        "gridStep": 5,
        "gridModeEnabled": False,
        "viewBackgroundColor": "#ffffff",
    },
    "files": {},
}

OUT_PATH.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"Wrote {OUT_PATH} with {len(elements)} elements")
