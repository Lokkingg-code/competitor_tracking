#!/usr/bin/env python3
"""Export airline procurement portal URLs from Airtable for the RFP portal watcher (local file only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import build_airline_insights as snapshot_builder
from scripts.sync_airline_insights import AIRLINE_TABLE, cell_text, fetch_table

OUTPUT_PATH = ROOT / "data" / "raw" / "capture_rfp-portals.json"
FIELDS = ("Airline", "HQ", "RFP Website")


def portal_rows(records: list[dict], world: dict) -> list[dict]:
    by_name, by_alias = snapshot_builder.feature_indexes(world)
    rows = []
    for record in records:
        fields = record.get("fields") or {}
        airline = cell_text(fields.get("Airline")).strip()
        url = cell_text(fields.get("RFP Website")).strip()
        if not airline or not url or snapshot_builder.key(airline) in snapshot_builder.EXCLUDED_ENTITIES:
            continue
        location = snapshot_builder.country_info(cell_text(fields.get("HQ")), by_name, by_alias)
        rows.append({"airline": airline, "url": url, "country": location.get("map_name") or cell_text(fields.get("HQ")), "region": location.get("region") or ""})
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args()
    token = os.environ.get("AIRTABLE_API_TOKEN")
    if not token:
        print("AIRTABLE_API_TOKEN is unset; skipping airline portal export.")
        return 0
    world = json.loads((ROOT / "assets" / "ne_110m_admin_0_countries.geojson").read_text(encoding="utf-8"))
    rows = portal_rows(fetch_table(AIRLINE_TABLE, FIELDS, token), world)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Exported {len(rows)} airline procurement portals to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
