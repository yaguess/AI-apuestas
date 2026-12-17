"""Raw snapshots and append-only normalized quote storage."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from ..models import Quote


def save_raw_html(data_dir: Path, html: str, captured_at: datetime) -> Path:
    day = captured_at.date().isoformat()
    timestamp = captured_at.strftime("%H%M%S-%f")[:-3]
    path = data_dir / "raw" / "bet365" / day / f"{timestamp}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def append_quotes(data_dir: Path, quotes: list[Quote], captured_at: datetime, output_format: str) -> Path:
    day = captured_at.date().isoformat()
    path = data_dir / "quotes" / "bet365" / f"{day}.{output_format}"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [quote.to_dict() for quote in quotes]

    if output_format == "jsonl":
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    elif output_format == "csv":
        write_header = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(records[0]))
            if write_header:
                writer.writeheader()
            writer.writerows(records)
    else:
        raise ValueError(f"Unsupported output format: {output_format}")
    return path
