#!/usr/bin/env python3
"""Read-only, sanitized live washer state inspector for Home Assistant.

Queries only washer-related HA entities via `kubectl exec` into the Running
`deploy/home-assistant` pod without ever passing secrets in CLI arguments,
environment dumps, or stdout/stderr logs.

Modes:
  1. REST API inside pod (`http://127.0.0.1:8123/api/states/<entity_id>`) when
     an auth token is supplied via `HA_TOKEN` env var, `--token-file`, or
     `--token-stdin` (passed internally to the pod via stdin, never in argv).
  2. Read-only fallback (no token required): reads latest washer states from
     `/config/home-assistant_v2.db` (`mode=ro`) and `/config/.storage/core.restore_state`.
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

WATCHED_ENTITIES = (
    "binary_sensor.washing_machine_running",
    "sensor.washing_machine_vibration",
    "sensor.washermonitor_washing_machine_vibration_1m_mean",
    "sensor.washermonitor_washer_display_state",
    "switch.washermonitor_washer_test_mode",
    "number.washermonitor_washer_post_finish_lcd_hours",
    "input_boolean.needs_dryer",
    "input_datetime.washer_finished_at",
    "input_number.washer_reminders_sent",
    "automation.washer_finished_needs_dryer",
    "automation.washer_needs_dryer_reminders_1_2_4_8_12_h",
    "automation.washer_needs_dryer_cleared",
    "automation.washer_notification_action_moved_to_dryer",
    "script.washer_notify",
    "script.washer_test_notification",
)

SAFE_ATTR_KEYS = frozenset({"friendly_name", "unit_of_measurement", "timestamp", "min", "max", "step"})
_REDACT_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._-]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")

POD_PROBE_SCRIPT = r"""
import datetime, json, pathlib, sqlite3, sys, urllib.error, urllib.request

payload = json.loads(sys.stdin.read())
entities = payload["entities"]
safe_keys = set(payload["safe_attr_keys"])
token = payload.get("token") or ""
mode = "storage+recorder-ro"
results = {}

def fmt_ts(ts):
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

if token:
    mode = "rest"
    for eid in entities:
        req = urllib.request.Request(
            f"http://127.0.0.1:8123/api/states/{eid}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            attrs = {k: v for k, v in (data.get("attributes") or {}).items() if k in safe_keys}
            results[eid] = {
                "source": "rest",
                "state": data.get("state"),
                "last_changed": data.get("last_changed"),
                "last_updated": data.get("last_updated"),
                "attributes": attrs,
            }
        except urllib.error.HTTPError as e:
            results[eid] = {"source": "rest", "error": f"HTTP {e.code}"}
        except Exception as e:
            results[eid] = {"source": "rest", "error": type(e).__name__}
else:
    rs_path = pathlib.Path("/config/.storage/core.restore_state")
    if rs_path.exists():
        rs = json.loads(rs_path.read_text(encoding="utf-8"))
        wanted = set(entities)
        for item in rs.get("data", []):
            st = item.get("state") or {}
            eid = st.get("entity_id")
            if eid in wanted:
                attrs = {k: v for k, v in (st.get("attributes") or {}).items() if k in safe_keys}
                results[eid] = {
                    "source": "core.restore_state",
                    "state": st.get("state"),
                    "last_changed": st.get("last_changed"),
                    "last_updated": st.get("last_updated"),
                    "attributes": attrs,
                }
    db_path = pathlib.Path("/config/home-assistant_v2.db")
    if db_path.exists():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        placeholders = ",".join("?" for _ in entities)
        rows = conn.execute(
            f'''
            SELECT m.entity_id, s.state, s.last_changed_ts, s.last_updated_ts
            FROM states_meta m
            JOIN states s ON s.state_id = (
                SELECT s2.state_id FROM states s2
                WHERE s2.metadata_id = m.metadata_id
                ORDER BY s2.state_id DESC LIMIT 1
            )
            WHERE m.entity_id IN ({placeholders})
            ''',
            tuple(entities),
        ).fetchall()
        for eid, st, lc, lu in rows:
            prev = results.get(eid) or {}
            results[eid] = {
                "source": "recorder_ro",
                "state": st,
                "last_changed": fmt_ts(lc),
                "last_updated": fmt_ts(lu),
                "attributes": prev.get("attributes") or {},
            }

print(json.dumps({"mode": mode, "entities": results}, sort_keys=True))
"""


def sanitize_output(data: dict) -> dict:
    """Strictly allowlist fields and redact any accidental token-like strings."""
    clean_entities = {}
    for eid in WATCHED_ENTITIES:
        raw = (data.get("entities") or {}).get(eid)
        if not isinstance(raw, dict):
            clean_entities[eid] = {"state": "missing"}
            continue
        attrs = {
            k: (_REDACT_RE.sub("[REDACTED]", v) if isinstance(v, str) else v)
            for k, v in (raw.get("attributes") or {}).items()
            if k in SAFE_ATTR_KEYS
        }
        entry = {"source": str(raw.get("source", ""))}
        if "error" in raw:
            entry["error"] = _REDACT_RE.sub("[REDACTED]", str(raw["error"]))
        else:
            st = raw.get("state")
            entry["state"] = _REDACT_RE.sub("[REDACTED]", st) if isinstance(st, str) else st
            entry["last_changed"] = raw.get("last_changed")
            entry["last_updated"] = raw.get("last_updated")
            if attrs:
                entry["attributes"] = attrs
        clean_entities[eid] = entry
    return {"mode": str(data.get("mode", "")), "entities": clean_entities}


def find_ha_pod(kubectl_bin: str, kubeconfig: str, context: str, namespace: str) -> str:
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    res = subprocess.run(
        [
            kubectl_bin,
            "--context",
            context,
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/name=home-assistant",
            "--field-selector=status.phase=Running",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    pod = res.stdout.strip()
    if not pod:
        raise RuntimeError("No Running home-assistant pod found")
    return pod


def read_token(args: argparse.Namespace) -> str:
    if args.token_stdin:
        return sys.stdin.read().strip()
    if args.token_file:
        return pathlib.Path(args.token_file).read_text(encoding="utf-8").strip()
    return os.environ.get("HA_TOKEN", "").strip()


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only sanitized washer entity state check.")
    parser.add_argument("--kubectl", default="/usr/local/bin/kubectl", help="Path to kubectl binary")
    parser.add_argument("--kubeconfig", default=os.path.expanduser("~/.kube/clusters/home"), help="Kubeconfig path")
    parser.add_argument("--context", default="home", help="Kubernetes context")
    parser.add_argument("--namespace", default="home", help="Kubernetes namespace")
    parser.add_argument("--token-file", default=None, help="Optional file containing HA Bearer token (never logged)")
    parser.add_argument("--token-stdin", action="store_true", help="Read HA Bearer token from stdin (never logged)")
    parser.add_argument("--json", action="store_true", help="Output sanitized JSON instead of text table")
    args = parser.parse_args()

    kubectl_bin = args.kubectl if os.path.exists(args.kubectl) else "kubectl"
    pod = find_ha_pod(kubectl_bin, args.kubeconfig, args.context, args.namespace)
    token = read_token(args)

    payload = json.dumps(
        {
            "entities": list(WATCHED_ENTITIES),
            "safe_attr_keys": sorted(SAFE_ATTR_KEYS),
            "token": token,
        }
    )
    env = os.environ.copy()
    env["KUBECONFIG"] = args.kubeconfig
    res = subprocess.run(
        [
            kubectl_bin,
            "--context",
            args.context,
            "-n",
            args.namespace,
            "exec",
            "-i",
            pod,
            "--",
            "python3",
            "-c",
            POD_PROBE_SCRIPT,
        ],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    clean = sanitize_output(json.loads(res.stdout))
    clean["pod"] = pod

    if args.json:
        print(json.dumps(clean, indent=2, sort_keys=True))
        return

    print(f"pod={pod} mode={clean['mode']}")
    for eid in WATCHED_ENTITIES:
        info = clean["entities"][eid]
        if "error" in info:
            print(f"  {eid}: ERROR {info['error']}")
        else:
            extra = f" attrs={info['attributes']}" if info.get("attributes") else ""
            print(f"  {eid}: {info.get('state')} (updated={info.get('last_updated')}, src={info.get('source')}){extra}")


if __name__ == "__main__":
    main()
