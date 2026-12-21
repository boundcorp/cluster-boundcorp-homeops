#!/usr/bin/env python3
"""Read-only export of washer-only entities from the Home Assistant SQLite recorder DB.

Usage (from cluster devbox, writing to gitignored .washer-private/):
  mkdir -p .washer-private
  KUBECONFIG="$HOME/.kube/clusters/home" kubectl --context home -n home exec -i \\
    deploy/home-assistant -- python3 - --gzip < docs/washer/export_recorder_trace.py \\
    > .washer-private/washer_recorder_trace_full.csv.gz
"""
import argparse
import csv
import datetime
import gzip
import sqlite3
import sys

CORE_ENTITIES = (
    "sensor.washing_machine_vibration",
    "sensor.washermonitor_washing_machine_vibration_1m_mean",
    "binary_sensor.washing_machine_running",
    "sensor.washermonitor_washer_display_state",
)

HELPER_AND_CONTROL_ENTITIES = (
    "input_boolean.needs_dryer",
    "input_datetime.washer_finished_at",
    "input_number.washer_reminders_sent",
    "number.washermonitor_washer_post_finish_lcd_hours",
    "switch.washermonitor_washer_test_mode",
    "button.washermonitor_washer_test_button_a",
    "button.washermonitor_washer_test_notification",
    "automation.washer_finished_needs_dryer",
    "automation.washer_needs_dryer_reminders_1_2_4_8_12_h",
    "automation.washer_needs_dryer_cleared",
    "automation.washer_notification_action_moved_to_dryer",
    "script.washer_notify",
    "script.washer_test_notification",
)

ENTITIES = CORE_ENTITIES + HELPER_AND_CONTROL_ENTITIES


def _parse_utc_iso(value: str) -> float:
    dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def main() -> None:
    parser = argparse.ArgumentParser(description="Export washer-only HA recorder states as CSV.")
    parser.add_argument("--db", default="/config/home-assistant_v2.db", help="Path to HA SQLite DB")
    parser.add_argument("--gzip", action="store_true", help="Write gzip-compressed CSV to stdout")
    parser.add_argument(
        "--skip-raw-1s",
        action="store_true",
        help="Skip 1Hz sensor.washing_machine_vibration (export 5s 1m_mean + state entities only)",
    )
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="Export only the 4 core vibration/running/display entities",
    )
    parser.add_argument("--start-utc", default=None, help="Optional inclusive ISO-8601 UTC start bound")
    parser.add_argument("--end-utc", default=None, help="Optional inclusive ISO-8601 UTC end bound")
    args = parser.parse_args()

    selected = CORE_ENTITIES if args.core_only else ENTITIES
    entities = tuple(
        e for e in selected if not (args.skip_raw_1s and e == "sensor.washing_machine_vibration")
    )

    start_ts = _parse_utc_iso(args.start_utc) if args.start_utc else None
    end_ts = _parse_utc_iso(args.end_utc) if args.end_utc else None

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
    where_clauses = [f"metadata_id IN ({m_placeholders})"]
    params: list = list(mids)
    if start_ts is not None:
        where_clauses.append("COALESCE(last_updated_ts, last_changed_ts) >= ?")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("COALESCE(last_updated_ts, last_changed_ts) <= ?")
        params.append(end_ts)

    rows = conn.execute(
        f"""
        SELECT metadata_id, COALESCE(last_updated_ts, last_changed_ts), state
        FROM states
        WHERE {' AND '.join(where_clauses)}
        ORDER BY COALESCE(last_updated_ts, last_changed_ts), state_id
        """,
        tuple(params),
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
