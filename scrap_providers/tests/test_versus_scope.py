"""Offline tests for decoding the Versus feed and the quotes it yields."""

from __future__ import annotations

import base64
import json
import lzma
import struct
import unittest
from datetime import datetime, timezone
from unittest import mock

from scrap_providers.providers.versus import parser, scraper
from scrap_providers.providers.versus.errors import VersusParseError

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
FUTURE = int(NOW.timestamp()) + 3600
FORMATS = {1: "?", 3: "H", 5: "I", 7: "q"}


def text(value):
    raw = value.encode("utf-8")
    return struct.pack("<H", len(raw)) + raw


def column(name, kind, values, offset, texts):
    header_size = 23 + len(name)
    if kind == 1:
        packed = bytearray((len(values) + 7) // 8)
        for row, value in enumerate(values):
            packed[row // 8] |= value << row % 8
        body = bytes(packed)
    elif kind == 10:
        body = struct.pack(f"<{len(values)}I", *(texts[value] for value in values))
    else:
        body = struct.pack(f"<{len(values)}{FORMATS[kind]}", *values)
    head = struct.pack("<BIHIIBIB", 0xCE, header_size + len(body), header_size,
                       len(values), len(values), kind, 0, 0xCF)
    return head + text(name) + body


def build_slice(tables):
    """Encode {table: {column: (kind, values)}} the way the feed does."""
    count = len(tables)
    heap_start = 0x12 + 4 * count
    # Texts sit in a first table so that their offsets are known in advance.
    values = sorted({v for cols in tables.values() for k, vs in cols.values() if k == 10 for v in vs})
    prefix = struct.pack("<BIHHB", 0xCB, 0, 0, 1, 0xCC)
    offsets, heap = {}, b""
    base = heap_start + 4 + len(prefix) + 4 + len(text("BinBag")) + 21 + len(text("Bin"))
    for value in values:
        offsets[value] = base + len(heap)
        heap += text(value)
    blocks = [prefix + struct.pack("<I", 0) + text("BinBag")
              + struct.pack("<BIHIIBIB", 0xCE, 0, 0, 0, 0, 0, 0, 0xCF) + text("Bin") + heap]
    position = heap_start + 4 + len(blocks[0])
    starts = [heap_start + 4]
    for name, cols in tables.items():
        starts.append(position)
        head_size = 10 + 4 * len(cols) + len(text(name))
        encoded, column_offsets, cursor = [], [], position + head_size
        for key, (kind, vals) in cols.items():
            item = column(key, kind, vals, cursor, offsets)
            column_offsets.append(cursor)
            encoded.append(item)
            cursor += len(item)
        block = (struct.pack("<BIHHB", 0xCB, 0, head_size, len(cols), 0xCC)
                 + struct.pack(f"<{len(cols)}I", *column_offsets) + text(name) + b"".join(encoded))
        blocks.append(block)
        position += len(block)
    data = b"\xc9" + bytes(16) + b"\xca" + struct.pack(f"<{len(starts)}I", *starts) + b"".join(blocks)
    raw = lzma.compress(data, format=lzma.FORMAT_RAW, filters=[
        {"id": lzma.FILTER_LZMA1, "dict_size": 1 << 22, "lc": 3, "lp": 0, "pb": 2}])
    return struct.pack("<BIQ", 0x5D, 1 << 22, len(data)) + raw


def programme(*, sport="soccer", region="España", kind="MRES", handicap=0, start=FUTURE,
              active=True, codes=("{1}||2|0|", "{0}||1|1|", "Empate||X|2|"), prices=(4500, 1571, 4100)):
    texts = [sport, region, "Liga", "Local", "Visitante", *codes]
    count = len(codes)
    return build_slice({
        "Structure": {"node_id": (5, [1, 2, 3]), "parent_node_id": (5, [0, 1, 2]),
                      "dictionary_id": (5, [1, 2, 3])},
        "AdditionalValueKey": {"key_id": (5, [0]), "key": (10, ["SPORT_ID"])},
        "AdditionalValue": {"node_id": (7, [1]), "key_id": (5, [0]), "dictionary_id": (5, [1])},
        "MarketType": {"id": (3, [9]), "market_type": (10, [kind])},
        "Event": {"node_id": (7, [50]), "parent_node_id": (5, [3]), "start_date": (5, [start]),
                  "participant_home_dictionary_id": (5, [4]),
                  "participant_away_dictionary_id": (5, [5]),
                  "is_displayed": (1, [True]), "is_active": (1, [active])},
        "Market": {"node_id": (7, [60]), "parent_node_id": (7, [50]), "market_type_id": (3, [9]),
                   "is_active": (1, [True]), "is_displayed": (1, [True]),
                   "market_handicap": (5, [handicap])},
        "Result": {"node_id": (7, [70 + i for i in range(count)]), "parent_node_id": (7, [60] * count),
                   "dictionary_id": (5, [6 + i for i in range(count)]),
                   "odd_map_id": (3, list(range(count)))},
        "DictionaryEntry": {"id": (5, list(range(1, len(texts) + 1))), "value": (10, texts)},
        "OddMap": {"id": (3, [0, 1, 2, 8]), "dec": (5, [*prices, 2050][:3] + [2050])},
    })


def parse(*slices):
    payload = json.dumps({
        "captured_at": NOW.isoformat(),
        "slices": [base64.b64encode(item).decode() for item in slices],
    })
    return parser.parse_captured_events(
        payload, source_url="https://www.versus.es/apuestas", captured_at=NOW
    )


class VersusScopeTests(unittest.TestCase):
    def test_sides_follow_the_code_not_the_display_order(self):
        quotes = parse(programme())
        self.assertEqual(
            [("home", "Local", "1.571"), ("draw", "X", "4.1"), ("away", "Visitante", "4.5")],
            [(q.selection, q.selection_name, str(q.odds_decimal)) for q in quotes],
        )
        first = quotes[0]
        self.assertEqual(("1X2", "football", "España - Liga"),
                         (first.market, first.sport, first.competition))
        self.assertEqual(("Lun 28 dic", "14:00"), (first.event_date_label, first.event_time_local))
        self.assertEqual("https://www.versus.es/apuestas/sports/soccer/events/50", first.event_url)

    def test_two_way_result_is_a_moneyline(self):
        quotes = parse(programme(sport="tennis", kind="HTOH", codes=("{1}||P2|0|", "{0}||P1|1|")))
        self.assertEqual([("moneyline", "home"), ("moneyline", "away")],
                         [(q.market, q.selection) for q in quotes])

    def test_later_slices_change_prices_and_close_markets(self):
        price = build_slice({"ResultSmall": {"node_id": (7, [71]), "odd_map_id": (3, [8])}})
        self.assertEqual("2.05", str(parse(programme(), price)[0].odds_decimal))
        closed = build_slice({"MarketSmall": {
            "node_id": (7, [60]), "is_active": (1, [False]), "is_displayed": (1, [True])}})
        with self.assertRaises(VersusParseError):
            parse(programme(), closed)

    def test_rejects_what_is_not_an_open_full_match_result(self):
        for case in (
            {"kind": "H1RS"}, {"kind": "DNOB"}, {"kind": "MR12"}, {"handicap": 6},
            {"start": int(NOW.timestamp())}, {"active": False}, {"prices": (4500, 0, 4100)},
            {"codes": ("{1}||2|0|", "{0}||1|1|")}, {"sport": "horse_racing"},
            {"region": "Simulated Reality League"}, {"region": "3x3 Basketball"},
        ):
            with self.subTest(case=case), self.assertRaises(VersusParseError):
                parse(programme(**case))

    def test_video_games_are_not_the_real_sport(self):
        self.assertEqual("esports_football", parser.resolve_sport("soccer", ["eSoccer", "Battle"]))
        self.assertEqual("ebasket", parser.resolve_sport("esports", ["eBasketball", "Battle"]))
        self.assertEqual("esports", parser.resolve_sport("esports", ["CS2", "Major"]))

    def test_damaged_slice_is_an_error(self):
        with self.assertRaises(VersusParseError):
            parse(programme()[:-200])


class VersusScraperTests(unittest.TestCase):
    INDEX = {"repositoryId": 5, "fullIndex": 10, "baseIndex": 1, "partialIndex": 14,
             "upd2fullIndex": 12, "fullPartitions": 2, "updateToFullPartitions": 1}

    def test_slices_are_listed_in_the_order_they_apply(self):
        self.assertEqual(
            [(5, 8, 1, 0), (5, 2, 10, 0), (5, 2, 10, 1), (5, 3, 12, 0), (5, 1, 13, 0), (5, 1, 14, 0)],
            [tuple(name) for name in scraper._slice_names(self.INDEX)],
        )

    def test_withdrawn_slice_restarts_with_a_new_index(self):
        with mock.patch.object(scraper, "_read_index", return_value=self.INDEX) as index, \
                mock.patch.object(scraper, "_download_slices",
                                  side_effect=[scraper._SliceWithdrawn("x"), [b"a"]]):
            self.assertEqual([b"a"], scraper._capture_snapshot(1))
        self.assertEqual(2, index.call_count)


if __name__ == "__main__":
    unittest.main()
