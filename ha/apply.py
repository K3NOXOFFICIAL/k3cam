#!/usr/bin/env python3
"""Apply k3cam's Home Assistant artifacts (stdlib only, runs on kenos-pc).

  python3 ha/apply.py --dry                       show the plan, change nothing
  python3 ha/apply.py --broker 192.168.178.X:1883 backup, MQTT entry (if none), automations, reload
  python3 ha/apply.py --remove                    backup, delete k3cam_* automations + the MQTT entry we created

Additive only: every id is prefixed k3cam_. The HA token and the MQTT password are
held in memory only and redacted from every line this tool prints.
Test hooks (env): K3CAM_HA_ENV, K3CAM_APPLIED_FILE, K3CAM_MQTT_CRED_CMD,
K3CAM_BACKUP_POLL, K3CAM_BACKUP_GRACE, K3CAM_BACKUP_TIMEOUT.
"""
import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AUTOMATION_DIR = os.path.join(HERE, "automations")
PREFIX = "k3cam_"
HA_ENV = os.environ.get("K3CAM_HA_ENV", os.path.expanduser("~/.config/home-assistant/ha.env"))
APPLIED_FILE = os.environ.get("K3CAM_APPLIED_FILE", os.path.join(HERE, ".applied.json"))
MQTT_CRED_CMD = os.environ.get("K3CAM_MQTT_CRED_CMD", "ssh the host cat ~/k3cam/secrets/mqtt-ha.env")
BACKUP_SERVICE = ("backup", "create_automatic")  # verified in GET /api/services on HA 2026.11.0
BACKUP_MANAGER = "sensor.backup_backup_manager_state"
BACKUP_LAST_OK = "sensor.backup_last_successful_automatic_backup"
BACKUP_POLL = float(os.environ.get("K3CAM_BACKUP_POLL", "5"))
BACKUP_GRACE = float(os.environ.get("K3CAM_BACKUP_GRACE", "120"))
BACKUP_TIMEOUT = float(os.environ.get("K3CAM_BACKUP_TIMEOUT", "3600"))

_SECRETS = []


def say(*parts):
    line = " ".join(str(p) for p in parts)
    for s in _SECRETS:
        line = line.replace(s, "***")
    print(line, flush=True)


class Abort(Exception):
    pass


class HAError(Exception):
    def __init__(self, method, path, status, message):
        super().__init__(f"{method} {path} -> HTTP {status}: {message}")
        self.status = status


def read_env_text(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    return out


class HA:
    def __init__(self, url, token, dry):
        self.url, self.token, self.dry = url.rstrip("/"), token, dry

    def call(self, method, path, body=None, timeout=30):
        if self.dry and method != "GET":
            raise Abort(f"refusing {method} {path} in --dry")
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("message", "")
            except (ValueError, AttributeError):
                msg = ""
            raise HAError(method, path, e.code, msg or e.reason) from None
        return json.loads(raw) if raw else None

    def get(self, path):
        return self.call("GET", path)

    def states(self):
        return {s["entity_id"]: s for s in self.get("/api/states")}

    def state(self, entity_id):
        try:
            return self.get("/api/states/" + entity_id)["state"]
        except HAError as e:
            if e.status == 404:
                return None
            raise


def load_automations():
    out = []
    for name in sorted(os.listdir(AUTOMATION_DIR)):
        if name.startswith(PREFIX) and name.endswith(".json"):
            with open(os.path.join(AUTOMATION_DIR, name)) as f:
                cfg = json.load(f)
            if cfg.get("id") != name[:-5]:
                raise Abort(f"{name}: id {cfg.get('id')!r} does not match the file name")
            out.append(cfg)
    return out


def prune(cfg, states, notify_services):
    """Keep only live lights/phones in the automation's top-level variables; return what was skipped."""
    v = cfg.get("variables") or {}
    skipped = []
    if "lights" in v:
        skipped += [x for x in v["lights"] if x not in states]
        v["lights"] = [x for x in v["lights"] if x in states]
    if "phones" in v:
        live = [x for x in v["phones"] if x.startswith("notify.") and x[7:] in notify_services]
        skipped += [x for x in v["phones"] if x not in live]
        v["phones"] = live
    return skipped


def k3cam_automation_ids(states):
    ids = []
    for eid, s in states.items():
        aid = str(s.get("attributes", {}).get("id", ""))
        if eid.startswith("automation.") and aid.startswith(PREFIX):
            ids.append(aid)
    return sorted(ids)


def mqtt_entries(ha):
    return [e for e in ha.get("/api/config/config_entries/entry") if e.get("domain") == "mqtt"]


def read_applied():
    try:
        with open(APPLIED_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_applied(data):
    with open(APPLIED_FILE, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def fetch_mqtt_credentials():
    try:
        res = subprocess.run(shlex.split(MQTT_CRED_CMD), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Abort(f"cannot read the MQTT ha credentials ({type(e).__name__})") from None
    env = read_env_text(res.stdout)
    if res.returncode != 0 or not env.get("MQTT_USER") or not env.get("MQTT_PASSWORD"):
        raise Abort(f"cannot read the MQTT ha credentials (exit {res.returncode}, missing MQTT_USER/MQTT_PASSWORD)")
    _SECRETS.append(env["MQTT_PASSWORD"])
    return env["MQTT_USER"], env["MQTT_PASSWORD"]


def run_backup(ha):
    mgr = ha.state(BACKUP_MANAGER)
    if mgr != "idle":
        raise Abort(f"backup manager is not idle ({mgr}); not starting a backup")
    before = ha.state(BACKUP_LAST_OK)
    say(f"backup: calling {'.'.join(BACKUP_SERVICE)} and waiting for it to finish")
    try:
        # the service call blocks until the backup is written (HA 2026.11.0)
        ha.call("POST", "/api/services/%s/%s" % BACKUP_SERVICE, {}, timeout=BACKUP_TIMEOUT)
        deadline = time.monotonic() + BACKUP_GRACE  # grace for the sensors to catch up
    except HAError as e:
        raise Abort(f"backup failed: {e}") from None
    except (TimeoutError, socket.timeout):
        deadline = time.monotonic() + BACKUP_TIMEOUT  # still running: keep polling
    while True:
        mgr, last = ha.state(BACKUP_MANAGER), ha.state(BACKUP_LAST_OK)
        if mgr == "idle" and last not in (None, "unknown", "unavailable", before):
            say(f"backup: done (last successful {last})")
            return
        if time.monotonic() > deadline:
            raise Abort(f"backup did not complete (manager {mgr}, last successful still {last})")
        time.sleep(BACKUP_POLL)


def create_mqtt_entry(ha, host, port, user, password):
    flow = ha.call("POST", "/api/config/config_entries/flow", {"handler": "mqtt", "show_advanced_options": False})
    fid = flow.get("flow_id")
    try:
        if flow.get("type") == "menu":
            flow = ha.call("POST", f"/api/config/config_entries/flow/{fid}", {"next_step_id": "broker"})
        if flow.get("type") != "form" or flow.get("step_id") != "broker":
            raise Abort(f"unexpected MQTT flow step {flow.get('type')}/{flow.get('step_id')}")
        flow = ha.call("POST", f"/api/config/config_entries/flow/{fid}", {
            "broker": host, "port": port, "username": user, "password": password,
            "other_settings": {"set_client_cert": False, "set_ca_cert": "off", "transport": "tcp"}})
        if flow.get("type") != "create_entry":
            raise Abort(f"MQTT flow did not create an entry (step {flow.get('step_id')}, errors {flow.get('errors')})")
    except (Abort, HAError):
        try:
            ha.call("DELETE", f"/api/config/config_entries/flow/{fid}")
        except HAError:
            pass
        raise
    return flow["result"]["entry_id"]


def apply(ha, args):
    services = {d["domain"]: set(d["services"]) for d in ha.get("/api/services")}
    states = ha.states()
    automations = load_automations()
    entries = mqtt_entries(ha)
    have_backup = BACKUP_SERVICE[1] in services.get(BACKUP_SERVICE[0], set())

    say("plan:")
    if args.no_backup:
        say("  backup: SKIPPED (--no-backup)")
    else:
        say(f"  backup: {'.'.join(BACKUP_SERVICE)} {'found' if have_backup else 'MISSING'}, run first and wait")
    if entries:
        say(f"  mqtt: entry exists ({entries[0].get('title')}), not touched")
    else:
        say(f"  mqtt: create entry via config flow, broker {args.broker or '<--broker host:port required>'}, user from mqtt-ha.env")
    existing = set(k3cam_automation_ids(states))
    for cfg in automations:
        skipped = prune(cfg, states, services.get("notify", set()))
        v = cfg.get("variables", {})
        say(f"  automation: {'update' if cfg['id'] in existing else 'create'} {cfg['id']}")
        for key in ("lights", "phones"):
            if key in v:
                say(f"    {key} (live): {', '.join(v[key]) or '-'}")
        if skipped:
            say(f"    skipped, not found in HA: {', '.join(skipped)}")
    say("  then: automation.reload")

    if args.dry:
        say("dry run: no changes made")
        return 0

    if not args.no_backup and not have_backup:
        raise Abort("backup service not found; refusing to change anything (use --no-backup to override)")
    broker = None
    if not entries:
        if not args.broker or ":" not in args.broker:
            raise Abort("no MQTT entry exists: pass --broker host:port")
        host, port = args.broker.rsplit(":", 1)
        broker = (host, int(port), *fetch_mqtt_credentials())

    if not args.no_backup:
        run_backup(ha)
    if broker:
        entry_id = create_mqtt_entry(ha, *broker)
        applied = read_applied()
        applied["mqtt_entry_id"] = entry_id
        write_applied(applied)
        say(f"mqtt: created entry {entry_id}")
    for cfg in automations:
        if not cfg["id"].startswith(PREFIX):
            raise Abort(f"refusing non-{PREFIX} id {cfg['id']}")
        ha.call("POST", f"/api/config/automation/config/{cfg['id']}", cfg)
        say(f"automation: saved {cfg['id']}")
    ha.call("POST", "/api/services/automation/reload", {})
    say("automation: reloaded")
    return 0


def remove(ha, args):
    states = ha.states()
    ids = k3cam_automation_ids(states)
    applied = read_applied()
    ours = applied.get("mqtt_entry_id")
    entry = next((e for e in mqtt_entries(ha) if e.get("entry_id") == ours), None) if ours else None

    say("plan:")
    say(f"  backup: {'SKIPPED (--no-backup)' if args.no_backup else '.'.join(BACKUP_SERVICE) + ' first'}")
    for aid in ids:
        say(f"  automation: delete {aid}")
    say(f"  mqtt: {'delete entry ' + ours + ' (created by apply.py)' if entry else 'no entry created by apply.py, not touched'}")
    if args.dry:
        say("dry run: no changes made")
        return 0
    if not ids and not entry:
        say("nothing to remove")
        return 0
    if not args.no_backup:
        run_backup(ha)
    for aid in ids:
        if not aid.startswith(PREFIX):
            raise Abort(f"refusing to delete non-{PREFIX} automation {aid}")
        ha.call("DELETE", f"/api/config/automation/config/{aid}")
        say(f"automation: deleted {aid}")
    if entry:
        ha.call("DELETE", f"/api/config/config_entries/entry/{ours}")
        applied.pop("mqtt_entry_id", None)
        write_applied(applied)
        say(f"mqtt: deleted entry {ours}")
    if ids:
        ha.call("POST", "/api/services/automation/reload", {})
        say("automation: reloaded")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="Apply k3cam HA artifacts (additive, k3cam_* only).")
    p.add_argument("--dry", action="store_true", help="print the plan, make no changes")
    p.add_argument("--remove", action="store_true", help="delete k3cam_* automations and the MQTT entry this tool created")
    p.add_argument("--no-backup", action="store_true", help="skip the HA backup before changes")
    p.add_argument("--broker", help="MQTT broker host:port (needed only when HA has no MQTT entry)")
    args = p.parse_args(argv)
    try:
        with open(HA_ENV) as f:
            env = read_env_text(f.read())
        if not env.get("HA_URL") or not env.get("HA_TOKEN"):
            raise Abort(f"{HA_ENV} lacks HA_URL or HA_TOKEN")
        _SECRETS.append(env["HA_TOKEN"])
        ha = HA(env["HA_URL"], env["HA_TOKEN"], args.dry)
        return remove(ha, args) if args.remove else apply(ha, args)
    except Abort as e:
        say(f"ABORT: {e}")
    except HAError as e:
        say(f"ERROR: {e}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        say(f"ERROR: {type(e).__name__}: {getattr(e, 'reason', e)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
