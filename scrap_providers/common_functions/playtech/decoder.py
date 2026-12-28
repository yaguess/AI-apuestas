"""Decode the compressed slices of the Playtech content feed.

Each slice is an LZMA stream wrapping a set of named tables whose columns
describe their own type, and applying the slices in order yields the current
programme:

* ``Structure`` is the tree of sports, regions, and competitions.
* ``Event``, ``Market``, and ``Result`` are the matches, their markets, and the
  selections, each pointing at its parent.
* ``DictionaryEntry`` holds every text, and ``OddMap`` every price.
* A table whose name ends in ``Small`` changes some columns of existing rows.
"""

from __future__ import annotations

import lzma
import struct
from typing import Any

from .errors import FeedFormatError

# What: Tables read from every slice, with the columns that identify a row.
# Business rule: The other tables hold races, outrights, and virtual games, which
# are out of scope.
# Format: Dict of table name to a tuple of column names.
TABLE_KEYS = {
    "Structure": ("node_id",),
    "Event": ("node_id",),
    "Market": ("node_id",),
    "Result": ("node_id",),
    "DictionaryEntry": ("id",),
    "OddMap": ("id",),
    "MarketType": ("id",),
    "AdditionalValueKey": ("key_id",),
    "AdditionalValue": ("node_id", "key_id"),
    "NodesInPlayDetail": ("node_id",),
}

# What: Suffix of the tables that change some columns of existing rows.
# Format: Case-sensitive table-name suffix.
UPDATE_SUFFIX = "Small"

# What: LZMA settings the feed compresses its slices with.
# Business rule: The streams also carry an end marker that the standard reader
# rejects next to a known size, so they are read as raw data with these settings.
# Format: Properties byte the settings correspond to, then the decoder options.
LZMA_PROPERTIES = 0x5D
LZMA_OPTIONS = {"id": lzma.FILTER_LZMA1, "lc": 3, "lp": 0, "pb": 2}

# What: Layout of the compression header: properties, dictionary size, data size.
# Format: ``struct`` format string.
LZMA_HEADER = struct.Struct("<BIQ")

# What: Position of the table offsets in a decompressed slice.
# Units: Bytes from the start of the slice.
TABLE_OFFSETS_START = 0x12

# What: Marker byte in front of a table and of a column.
# Business rule: A missing marker means the feed changed format, and guessing
# would invent prices.
# Format: Integer byte values.
TABLE_MARKER = 0xCB
COLUMN_MARKER = 0xCE

# What: Table header: marker, size, header size, column count, inner marker.
# Format: ``struct`` format string.
TABLE_HEADER = struct.Struct("<BIHHB")

# What: Column header: marker, size, header size, stored rows, rows, type,
# reserved, inner marker.
# Format: ``struct`` format string.
COLUMN_HEADER = struct.Struct("<BIHIIBIB")

# What: Column types holding packed booleans and references to texts.
# Format: Integer type codes used by the feed.
BOOLEAN_TYPE = 1
TEXT_TYPE = 10

# What: Column types holding plain little-endian numbers.
# Format: Dict of feed type code to ``struct`` format character.
NUMBER_FORMATS = {0: "B", 3: "H", 4: "i", 5: "I", 6: "I", 7: "q"}

Row = dict[str, Any]
Tables = dict[str, dict[Any, Row]]


def merge_slices(slices: list[bytes]) -> Tables:
    """
    Apply every slice in order.

    Parameters
    ----------
    slices : list[bytes]
        Compressed slices, oldest first.

    Returns
    -------
    Tables
        Latest version of every row, by table and identifier.

    Raises
    ------
    FeedFormatError
        If a slice does not follow the known format.
    """
    tables: Tables = {name: {} for name in TABLE_KEYS}
    for content in slices:
        try:
            _apply_slice(tables, _decompress(content))
        except (struct.error, lzma.LZMAError, IndexError, KeyError, UnicodeDecodeError) as exc:
            raise FeedFormatError(
                f"A feed slice cannot be decoded: {type(exc).__name__}"
            ) from exc
    return tables


def _decompress(content: bytes) -> bytes:
    """
    Decompress one slice.

    Parameters
    ----------
    content : bytes
        Compressed slice.

    Returns
    -------
    bytes
        Decompressed slice.

    Raises
    ------
    FeedFormatError
        If the settings are not the known ones or data is missing.
    """
    properties, dictionary_size, size = LZMA_HEADER.unpack_from(content)
    if properties != LZMA_PROPERTIES:
        raise FeedFormatError(f"Unknown slice compression settings: {properties:#x}")
    decoder = lzma.LZMADecompressor(
        lzma.FORMAT_RAW, filters=[{**LZMA_OPTIONS, "dict_size": dictionary_size}]
    )
    data = decoder.decompress(content[LZMA_HEADER.size:], size)
    if len(data) != size:
        raise FeedFormatError(f"Slice holds {len(data)} bytes instead of {size}")
    return data


def _apply_slice(tables: Tables, data: bytes) -> None:
    """
    Apply the rows of one slice to the merged tables.

    Parameters
    ----------
    tables : Tables
        Merged tables, changed in place.
    data : bytes
        Decompressed slice.
    """
    for name, columns in _table_columns(data).items():
        target = name.removesuffix(UPDATE_SUFFIX)
        if target not in TABLE_KEYS:
            continue
        rows = _table_rows(data, columns)
        if name == target:
            _replace_rows(tables[target], rows, TABLE_KEYS[target])
        else:
            _update_rows(tables[target], rows, TABLE_KEYS[target])


def _replace_rows(table: dict[Any, Row], rows: list[Row], key: tuple[str, ...]) -> None:
    """
    Store complete rows, replacing older versions.

    Parameters
    ----------
    table : dict[Any, Row]
        Rows by identifier, changed in place.
    rows : list[Row]
        Complete rows.
    key : tuple[str, ...]
        Columns identifying a row.
    """
    for row in rows:
        table[_row_key(row, key)] = row


def _update_rows(table: dict[Any, Row], rows: list[Row], key: tuple[str, ...]) -> None:
    """
    Change the given columns of rows that already exist.

    Parameters
    ----------
    table : dict[Any, Row]
        Rows by identifier, changed in place.
    rows : list[Row]
        Rows holding only the changed columns.
    key : tuple[str, ...]
        Columns identifying a row.
    """
    for row in rows:
        existing = table.get(_row_key(row, key))
        if existing is not None:
            existing.update(row)


def _row_key(row: Row, key: tuple[str, ...]) -> Any:
    """
    Build the identifier of a row.

    Parameters
    ----------
    row : Row
        Row to identify.
    key : tuple[str, ...]
        Columns identifying a row.

    Returns
    -------
    Any
        The column's value, or a tuple when several columns identify the row.
    """
    if len(key) == 1:
        return row[key[0]]
    return tuple(row[column] for column in key)


def _table_columns(data: bytes) -> dict[str, tuple[int, ...]]:
    """
    Locate the tables of a slice.

    Parameters
    ----------
    data : bytes
        Decompressed slice.

    Returns
    -------
    dict[str, tuple[int, ...]]
        Column offsets by table name.

    Raises
    ------
    FeedFormatError
        If an offset does not lead to a table.
    """
    # The first table starts right after the offsets, which gives their number.
    first = struct.unpack_from("<I", data, TABLE_OFFSETS_START)[0]
    count = (first - TABLE_OFFSETS_START) // struct.calcsize("<I")
    tables: dict[str, tuple[int, ...]] = {}
    for offset in struct.unpack_from(f"<{count}I", data, TABLE_OFFSETS_START):
        marker, _, _, column_count, _ = TABLE_HEADER.unpack_from(data, offset)
        if marker != TABLE_MARKER:
            raise FeedFormatError("A feed slice does not hold a table where expected")
        layout = f"<{column_count}I"
        columns_start = offset + TABLE_HEADER.size
        name = _text_at(data, columns_start + struct.calcsize(layout))
        tables[name] = struct.unpack_from(layout, data, columns_start)
    return tables


def _table_rows(data: bytes, columns: tuple[int, ...]) -> list[Row]:
    """
    Read the rows of one table.

    Parameters
    ----------
    data : bytes
        Decompressed slice.
    columns : tuple[int, ...]
        Offsets of the table's columns.

    Returns
    -------
    list[Row]
        Rows as dictionaries of column name to value.

    Raises
    ------
    FeedFormatError
        If the columns have different lengths.
    """
    names, values = zip(*(_column(data, offset) for offset in columns))
    if len({len(column) for column in values}) != 1:
        raise FeedFormatError("A feed table has columns of different lengths")
    return [dict(zip(names, row)) for row in zip(*values)]


def _column(data: bytes, offset: int) -> tuple[str, list[Any]]:
    """
    Read the name and values of one column.

    Parameters
    ----------
    data : bytes
        Decompressed slice.
    offset : int
        Position of the column.

    Returns
    -------
    tuple[str, list[Any]]
        Column name and one value per row.

    Raises
    ------
    FeedFormatError
        If the offset does not lead to a column.
    """
    marker, _, header_size, _, rows, kind, _, _ = COLUMN_HEADER.unpack_from(data, offset)
    if marker != COLUMN_MARKER:
        raise FeedFormatError("A feed table does not hold a column where expected")
    name = _text_at(data, offset + COLUMN_HEADER.size)
    return name, _column_values(data, offset + header_size, rows, kind)


def _column_values(data: bytes, start: int, rows: int, kind: int) -> list[Any]:
    """
    Read the values of one column.

    Parameters
    ----------
    data : bytes
        Decompressed slice.
    start : int
        Position of the first value.
    rows : int
        Number of rows.
    kind : int
        Feed type code of the column.

    Returns
    -------
    list[Any]
        One value per row.

    Raises
    ------
    FeedFormatError
        If the type is not a known one.
    """
    if kind == BOOLEAN_TYPE:
        return [bool(data[start + row // 8] >> row % 8 & 1) for row in range(rows)]
    if kind == TEXT_TYPE:
        positions = struct.unpack_from(f"<{rows}I", data, start)
        return [_text_at(data, position) if position else "" for position in positions]
    if kind not in NUMBER_FORMATS:
        raise FeedFormatError(f"A feed column has unknown type {kind}")
    return list(struct.unpack_from(f"<{rows}{NUMBER_FORMATS[kind]}", data, start))


def _text_at(data: bytes, offset: int) -> str:
    """
    Read a length-prefixed text.

    Parameters
    ----------
    data : bytes
        Decompressed slice.
    offset : int
        Position of the text's length.

    Returns
    -------
    str
        Decoded text.
    """
    length = struct.unpack_from("<H", data, offset)[0]
    start = offset + struct.calcsize("<H")
    return data[start:start + length].decode("utf-8")
