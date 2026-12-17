"""Genera el listado de proveedores (casas con licencia DGOJ) a rastrear.

Uso:
    python build_providers_xlsx.py

Salida:
    proveedores.xlsx

Una fila por operador: titular de la licencia, marca comercial, dominio y URL.
La columna "Scraping" sirve para ir marcando el estado de cada adaptador.
"""

from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

# --------------------------------------------------------------------------
# Paleta (misma que el resto de planes)
# --------------------------------------------------------------------------
INK = "1F2937"          # texto principal
INK_SOFT = "4B5563"     # texto secundario
INK_FAINT = "9CA3AF"    # texto terciario
LINE = "D8DEE7"         # bordes
LINE_SOFT = "EDF1F6"    # bordes suaves
BAND = "F7F9FC"         # fila alterna

GREEN = "16A34A"
GREEN_BG = "E8F7EE"
BLUE = "2563EB"
BLUE_BG = "E8F0FE"
AMBER = "B45309"
AMBER_BG = "FEF3C7"
RED = "DC2626"
RED_BG = "FDE8E8"
VIOLET = "7C3AED"
VIOLET_BG = "F1EAFE"

HEAD_BG = "111827"
HEAD_TXT = "FFFFFF"

TITLE_FONT = Font(name="Segoe UI", size=16, bold=True, color=INK)
SUB_FONT = Font(name="Segoe UI", size=10, color=INK_SOFT)
SEC_FONT = Font(name="Segoe UI", size=12, bold=True, color=INK)
HEAD_FONT = Font(name="Segoe UI", size=10, bold=True, color=HEAD_TXT)
BODY_FONT = Font(name="Segoe UI", size=10, color=INK_SOFT)
BODY_STRONG = Font(name="Segoe UI", size=10, bold=True, color=INK)
MONO_FONT = Font(name="Consolas", size=10, color=BLUE)
LINK_FONT = Font(name="Segoe UI", size=10, color=BLUE, underline="single")

HEAD_FILL = PatternFill("solid", fgColor=HEAD_BG)
BAND_FILL = PatternFill("solid", fgColor=BAND)

THIN = Side(style="thin", color=LINE)
THIN_SOFT = Side(style="thin", color=LINE_SOFT)
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
BOX_SOFT = Border(left=THIN_SOFT, right=THIN_SOFT, top=THIN_SOFT, bottom=THIN_SOFT)

WRAP_TOP = Alignment(wrap_text=True, vertical="top")
WRAP_TOP_LEFT = Alignment(wrap_text=True, vertical="top", horizontal="left")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)


# --------------------------------------------------------------------------
# Datos: (titular, marca, dominio, url)
# --------------------------------------------------------------------------
PROVIDERS: list[tuple[str, str, str, str]] = [
    ("888 ONLINE GAMES ESPAÑA", "888sport", "888sport.es", "https://www.888sport.es"),
    ("ARTXIBET 2022", "Kirolbet", "apuestas.kirolbet.es", "https://apuestas.kirolbet.es"),
    ("BANEGRAS UNIÓN", "Juegging", "apuestas.juegging.es", "https://apuestas.juegging.es"),
    ("BEATYA ONLINE", "AdmiralBet", "www.admiralbet.es", "https://www.admiralbet.es"),
    ("BETFAIR INTERNATIONAL SPAIN", "Betfair", "www.betfair.es", "https://www.betfair.es"),
    ("BETWAY SPAIN", "Betway", "www.betway.es", "https://www.betway.es"),
    ("CASINO BARCELONA INTERACTIVO", "Casino Barcelona", "www.casinobarcelona.es", "https://www.casinobarcelona.es"),
    ("CASINO MARBELLA INTERACTIVE", "Marca Apuestas", "www.marcaapuestas.es", "https://www.marcaapuestas.es"),
    ("CASUMO SPAIN", "Casumo", "www.casumo.es", "https://www.casumo.es"),
    ("CODERE ONLINE", "Codere", "www.codere.es", "https://www.codere.es"),
    ("COMAR INVERSIONES", "Casino Gran Vía", "www.casinogranvia.es", "https://www.casinogranvia.es"),
    ("DIGITAL DISTRIBUTION MANAGEMENT IBÉRICA", "777", "www.777.es", "https://www.777.es"),
    ("DZBT DEPORTES", "DAZN Bet", "www.daznbet.es", "https://www.daznbet.es"),
    ("EBINGO ONLINE ESPAÑA", "eBingo", "www.ebingo.es", "https://www.ebingo.es"),
    ("EFBET", "efbet", "www.efbet.es", "https://www.efbet.es"),
    ("EKASA APUESTAS ONLINE", "RETAbet", "www.retabet.es", "https://www.retabet.es"),
    ("ELECTRAWORKS CEUTA", "Bwin", "www.bwin.es", "https://www.bwin.es"),
    ("ESGAMING", "Gran Madrid", "www.casinogmonline.es", "https://www.casinogmonline.es"),
    ("ESTRELLA SOL INTERACTIVE", "Sol", "www.sol.es", "https://www.sol.es"),
    ("EURASIA SOLUTIONS", "Dafabet", "www.dafabet.es", "https://www.dafabet.es"),
    ("EUROAPUESTAS ONLINE", "Pastón", "www.paston.es", "https://www.paston.es"),
    ("EUROBOX", "TonyBet", "www.tonybet.es", "https://www.tonybet.es"),
    ("GAMES SPAIN OPERATIONS", "Monopoly Casino", "www.monopolycasino.es", "https://www.monopolycasino.es"),
    ("GAMESYS SPAIN", "Botemanía", "www.botemania.es", "https://www.botemania.es"),
    ("GIGA GAME ONLINE", "Pause&Play", "www.pauseandplaybet.es", "https://www.pauseandplaybet.es"),
    ("GOLDEN PARK GAMES", "Goldenpark", "www.goldenpark.es", "https://www.goldenpark.es"),
    ("HILLSIDE NEW MEDIA MALTA", "Bet365", "www.bet365.es", "https://www.bet365.es"),
    ("IBERIX GAMING", "Betinia", "www.betinia.es", "https://www.betinia.es"),
    ("INTERWETTEN ESPAÑA", "Interwetten", "www.interwetten.es", "https://www.interwetten.es"),
    ("KAIZEN GAMING XYZ", "—", "", ""),
    ("LEOESP", "LeoVegas", "www.leovegas.es", "https://www.leovegas.es"),
    ("LUCKIA GAMES", "Luckia", "www.luckia.es", "https://www.luckia.es"),
    ("MRG SPAIN", "Mr Green", "www.mrgreen.es", "https://www.mrgreen.es"),
    ("MURCIAPUESTA ONLINE", "Aupabet", "www.aupabet.es", "https://www.aupabet.es"),
    ("PAF GAMES", "PAF", "www.paf.es", "https://www.paf.es"),
    ("PREMIÈRE MEGAPLEX", "Betsson", "www.betsson.es", "https://www.betsson.es"),
    ("RANK DIGITAL CEUTA", "YoSports", "www.yosports.es", "https://www.yosports.es"),
    ("RFRANCO DIGITAL", "Yaass", "www.yaasscasino.es", "https://www.yaasscasino.es"),
    ("SPORTIUM APUESTAS DIGITAL", "Sportium", "www.sportium.es", "https://www.sportium.es"),
    ("SUERTIA INTERACTIVA", "OlyBet", "www.olybet.es", "https://www.olybet.es"),
    ("TSG INTERACTIVE SPAIN", "PokerStars Sports", "www.pokerstarssports.es", "https://www.pokerstarssports.es"),
    ("VERAMATIC ONLINE", "Jokerbet", "www.jokerbet.es", "https://www.jokerbet.es"),
    ("VERSUS ONLINE", "Versus", "www.versus.es", "https://www.versus.es"),
    ("WAGERFAIR", "1xBet", "www.1xbet.es", "https://www.1xbet.es"),
    ("WHG CEUTA", "William Hill", "www.williamhill.es", "https://www.williamhill.es"),
    ("WINAMAX", "Winamax", "www.winamax.es", "https://www.winamax.es"),
    ("ZEBETTING Y GAMING", "Zebet", "www.zebet.es", "https://www.zebet.es"),
]


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def set_widths(ws: Worksheet, widths: dict[str, float]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[col].width = width


def title_block(ws: Worksheet, title: str, subtitle: str, last_col: str) -> int:
    """Escribe el encabezado de una hoja. Devuelve la fila donde empieza la tabla."""
    ws.merge_cells(f"A1:{last_col}1")
    ws["A1"] = title
    ws["A1"].font = TITLE_FONT
    ws["A1"].alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 26

    ws.merge_cells(f"A2:{last_col}2")
    ws["A2"] = subtitle
    ws["A2"].font = SUB_FONT
    ws["A2"].alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 30

    ws.row_dimensions[3].height = 6
    return 4


def header_row(ws: Worksheet, row: int, headers: list[str]) -> None:
    for i, text in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=i, value=text)
        cell.font = HEAD_FONT
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
        cell.border = BOX
    ws.row_dimensions[row].height = 22


def body_cell(
    ws: Worksheet,
    row: int,
    col: int,
    value,
    *,
    strong: bool = False,
    mono: bool = False,
    link: bool = False,
    band: bool = False,
    align: Alignment = WRAP_TOP_LEFT,
) -> None:
    cell = ws.cell(row=row, column=col, value=value)
    if link:
        cell.font = LINK_FONT
        cell.hyperlink = value
    elif mono:
        cell.font = MONO_FONT
    elif strong:
        cell.font = BODY_STRONG
    else:
        cell.font = BODY_FONT
    cell.alignment = align
    cell.border = BOX_SOFT
    if band:
        cell.fill = BAND_FILL


def chip(ws: Worksheet, row: int, col: int, text: str, fg: str, bg: str) -> None:
    cell = ws.cell(row=row, column=col, value=text)
    cell.font = Font(name="Segoe UI", size=9, bold=True, color=fg)
    cell.fill = PatternFill("solid", fgColor=bg)
    cell.alignment = CENTER
    cell.border = BOX_SOFT


# --------------------------------------------------------------------------
# Hoja 1 · Proveedores
# --------------------------------------------------------------------------
def sheet_proveedores(wb: Workbook) -> None:
    ws = wb.create_sheet("Proveedores")
    set_widths(ws, {"A": 5, "B": 40, "C": 22, "D": 30, "E": 34, "F": 16})

    r = title_block(
        ws,
        "Proveedores a rastrear — casas con licencia DGOJ",
        "Una fila por operador: titular de la licencia, marca comercial, dominio y URL. "
        "La columna «Scraping» sirve para ir marcando el estado de cada adaptador.",
        "F",
    )

    header_row(ws, r, ["#", "Titular de la licencia", "Marca", "Dominio", "URL", "Scraping"])
    r += 1

    for i, (titular, marca, dominio, url) in enumerate(PROVIDERS, start=1):
        band = i % 2 == 0
        body_cell(ws, r, 1, i, strong=True, band=band, align=CENTER)
        body_cell(ws, r, 2, titular, strong=True, band=band)
        body_cell(ws, r, 3, marca, band=band)
        body_cell(ws, r, 4, dominio or "—", mono=True, band=band)
        if url:
            body_cell(ws, r, 5, url, link=True, band=band)
        else:
            body_cell(ws, r, 5, "Sin dominio en la ficha", band=band)
        chip(ws, r, 6, "pendiente", INK_SOFT, LINE_SOFT)
        ws.row_dimensions[r].height = 20
        r += 1

    # Fila de totales
    r += 1
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=5)
    total = ws.cell(row=r, column=1, value=f"Total de operadores: {len(PROVIDERS)}")
    total.font = SEC_FONT
    total.alignment = Alignment(vertical="center", horizontal="left")
    r += 1
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=5)
    note = ws.cell(
        row=r,
        column=1,
        value="Fuente: registro de operadores con licencia de la DGOJ. "
        "Verificar cada dominio antes de implementar su adaptador.",
    )
    note.font = Font(name="Segoe UI", size=9, color=INK_FAINT)
    note.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)

    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:F{4 + len(PROVIDERS)}"


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> None:
    wb = Workbook()
    wb.remove(wb.active)  # quita la hoja por defecto

    sheet_proveedores(wb)

    wb.active = 0
    out = "proveedores.xlsx"
    wb.save(out)
    print(f"Generado: {out}")
    print(f"Operadores: {len(PROVIDERS)}")


if __name__ == "__main__":
    main()
