#!/usr/bin/env python3
"""Read-only export of washer-only entities from the Home Assistant SQLite recorder DB.

Usage (from cluster devbox, writing to gitignored .washer-private/):
  mkdir -p .washer-private
  KUBECONFIG="$HOME/.kube/clusters/home" kubectl --context home -n home exec -i \\
    home-assistant-6d8b9cd4cd-ptdvn -- python3 - --gzip < docs/washer/export_recorder_trace.py \\
    > .washer-private/washer_recorder_trace.csv.gz
"""
import argparse
import csv
import gzip
import sqlite3
import sys

ENTITIES = (
    "sensor.washing_machine_vibration",
    "sensor.washermonitor_washing_machine_vibration_1m_mean",
    "binary_sensor.washing_machine_running",
    "sensor.washermonitor_washer_display_state",
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export washer-only HA recorder states as CSV.")
    parser.add_argument("--db", default="/config/home-assistant_v2.db", help="Path to HA SQLite DB")
    parser.add_argument("--gzip", action="store_true", help="Write gzip-compressed CSV to stdout")
    parser.add_argument(
        "--skip-raw-1s",
        action="store_true",
        help="Skip 1Hz sensor.washing_machine_vibration (export 5s 1m_mean + state entities only)",
    )
    args = parser.parse_args()

    entities = tuple(
        e for e in ENTITIES if not (args.skip_raw_1s and e == "sensor.washing_machine_vibration")
    )

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    placeholders = ",".join("?" for _ in entities)
    metas = conn.execute(
        f"SELECT metadata_id, entity_id FROM states_meta WHERE entity_id IN ({placeholders})",
        entities,
    ).fetchall()
    if not metas:
        print("No washer entities found in states_meta", file=sys.stderr)
        sys.exit(1)

    meta_map = {mid: eid for mid, eid in metas}
    mids = tuple(meta_map.keys())
    m_placeholders = ",".join("?" for _ in mids)
    rows = conn.execute(
        f"""
        SELECT metadata_id, COALESCE(last_updated_ts, last_changed_ts), state
        FROM states
        WHERE metadata_id IN ({m_placeholders})
        ORDER BY COALESCE(last_updated_ts, last_changed_ts), state_id
        """,
        mids,
    ).fetchall()

    out = gzip.open(sys.stdout.buffer, "wt", encoding="utf-8", newline="") if args.gzip else sys.stdout
    try:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["entity_id", "ts", "state"])
        for mid, ts, state in rows:
            if ts is None:
                continue
            writer.writerow([meta_map[mid], f"{ts:.6f}", "" if state is None else state])
    finally:
        if args.gzip:
            out.close()


if __name__ == "__main__":
    main()
