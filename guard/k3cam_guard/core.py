"""Pure core of k3cam-guard: parsing, dedup, export window, state, discovery, retention.

No MQTT import here, so the stdlib unittest suite runs on hosts without paho.
"""
import json
import math
import os
import re
import shutil
import time
from collections import OrderedDict

PRE_S = 180 * 60            # export starts 180 min before the incident
POST_S = 10 * 60            # and ends 10 min after it
EXPORT_MARGIN_S = 60        # wait this long past the window end so Frigate has flushed the segments

INCIDENT_TOPIC = "k3cam/incident"
STATUS_TOPIC = "k3cam/export/status"
AVAILABILITY_TOPIC = "k3cam/guard/availability"
HA_STATUS_TOPIC = "homeassistant/status"

SWITCHES = ("dry_run", "alerts_enabled")
DEFAULT_SWITCH = "ON"

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_INCIDENT_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}_[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def switch_set_topic(name):
    return f"k3cam/switch/{name}/set"


def switch_state_topic(name):
    return f"k3cam/switch/{name}/state"


def switch_from_set_topic(topic):
    """Return the switch name for a `k3cam/switch/<name>/set` topic, else None."""
    for name in SWITCHES:
        if topic == switch_set_topic(name):
            return name
    return None


# --- incidents -----------------------------------------------------------------

class InvalidIncident(ValueError):
    pass


def parse_incident(payload):
    """Validate a `k3cam/incident` payload; return a clean dict or raise InvalidIncident.

    camera and event_id end up in a URL and a folder name, so they must be plain ids.
    """
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as e:
        raise InvalidIncident(f"not JSON: {e}") from None
    if not isinstance(data, dict):
        raise InvalidIncident("not a JSON object")
    for key in ("camera", "event_id"):
        value = data.get(key)
        if not isinstance(value, str) or not _SAFE_ID.match(value):
            raise InvalidIncident(f"bad {key}")
    ts = data.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts <= 0:
        raise InvalidIncident("bad ts")
    reason = data.get("reason")
    return {
        "camera": data["camera"],
        "event_id": data["event_id"],
        "ts": float(ts),
        "reason": reason if isinstance(reason, str) else "",
    }


class Dedup:
    """Remembers the last `maxlen` keys; first_time() is True once per key."""

    def __init__(self, maxlen=1024):
        self.maxlen = maxlen
        self._seen = OrderedDict()

    def first_time(self, key):
        if key in self._seen:
            self._seen.move_to_end(key)
            return False
        self._seen[key] = None
        while len(self._seen) > self.maxlen:
            self._seen.popitem(last=False)
        return True

    def __len__(self):
        return len(self._seen)


def export_window(ts):
    """Export range [ts-180min, ts+10min] as whole epoch seconds (Frigate truncates to int)."""
    t = int(ts)
    return t - PRE_S, t + POST_S


def export_delay(ts, now):
    """Seconds to wait before exporting, so the +10 min half of the window has been recorded."""
    return max(0.0, ts + POST_S + EXPORT_MARGIN_S - now)


def incident_dir_name(ts, event_id):
    """`<YYYY-MM-DD_HHMMSS>_<event_id>`, timestamp in UTC."""
    return time.strftime("%Y-%m-%d_%H%M%S", time.gmtime(ts)) + "_" + event_id


# --- switch state ------------------------------------------------------------------

def default_state():
    return {name: DEFAULT_SWITCH for name in SWITCHES}


def load_state(path):
    """Read the switch state. Missing, corrupt or invalid entries fall back to ON."""
    state = default_state()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return state
    if isinstance(data, dict):
        for name in SWITCHES:
            if data.get(name) in ("ON", "OFF"):
                state[name] = data[name]
    return state


def save_state(path, state):
    """Atomic write: temp file in the same directory, fsync, rename."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({name: state[name] for name in SWITCHES}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def parse_switch_command(payload):
    """`ON`/`OFF` or None for anything else (garbage never changes a switch)."""
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    except UnicodeDecodeError:
        return None
    text = text.strip()
    return text if text in ("ON", "OFF") else None


# --- MQTT discovery ----------------------------------------------------------------

DEVICE = {
    "identifiers": ["k3cam"],
    "name": "k3cam",
    "manufacturer": "k3nox",
    "model": "k3cam-guard",
}


def _switch_config(name, label):
    return {
        "name": label,
        "unique_id": f"k3cam_{name}",
        "default_entity_id": f"switch.k3cam_{name}",
        "command_topic": switch_set_topic(name),
        "state_topic": switch_state_topic(name),
        "payload_on": "ON",
        "payload_off": "OFF",
        "state_on": "ON",
        "state_off": "OFF",
        "qos": 1,
        "availability_topic": AVAILABILITY_TOPIC,
        "device": DEVICE,
    }


def discovery_messages():
    """(topic, payload-dict) for the five entities, published retained."""
    entities = [
        ("switch", "dry_run", _switch_config("dry_run", "Dry run")),
        ("switch", "alerts_enabled", _switch_config("alerts_enabled", "Alerts enabled")),
        ("sensor", "bedroom_person_count", {
            "name": "Bedroom person count",
            "unique_id": "k3cam_bedroom_person_count",
            "default_entity_id": "sensor.k3cam_bedroom_person_count",
            "state_topic": "frigate/bedroom/person",
            "state_class": "measurement",
            "device": DEVICE,
        }),
        ("camera", "last_snapshot", {
            "name": "Last snapshot",
            "unique_id": "k3cam_last_snapshot",
            "default_entity_id": "camera.k3cam_last_snapshot",
            "topic": "frigate/bedroom/person/snapshot",
            "device": DEVICE,
        }),
        ("sensor", "last_export", {
            "name": "Last export",
            "unique_id": "k3cam_last_export",
            "default_entity_id": "sensor.k3cam_last_export",
            "state_topic": STATUS_TOPIC,
            "value_template": "{{ value_json.state }}",
            "json_attributes_topic": STATUS_TOPIC,
            "availability_topic": AVAILABILITY_TOPIC,
            "device": DEVICE,
        }),
    ]
    return [(f"homeassistant/{component}/k3cam/{obj}/config", cfg) for component, obj, cfg in entities]


# --- retention ---------------------------------------------------------------------

def plan_prune(entries, max_count, max_bytes):
    """Pick incident folders to delete, oldest first.

    entries: [(name, size_bytes)]; names sort chronologically (UTC timestamp prefix).
    Keeps the newest folders while both the count and the cumulative size stay within
    limits; the newest one is always kept, even when it alone exceeds the cap.
    """
    newest_first = sorted(entries, reverse=True)
    kept, total = 0, 0
    for i, (_, size) in enumerate(newest_first):
        if i > 0 and (kept + 1 > max_count or total + size > max_bytes):
            return [name for name, _ in reversed(newest_first[i:])]
        kept += 1
        total += size
    return []


def scan_incidents(root):
    """[(name, size_bytes)] for every incident folder under root; foreign entries are ignored."""
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return []
    entries = []
    for name in names:
        path = os.path.join(root, name)
        if not _INCIDENT_DIR.match(name) or not os.path.isdir(path) or os.path.islink(path):
            continue
        size = 0
        for dirpath, _, files in os.walk(path):
            for fn in files:
                try:
                    size += os.lstat(os.path.join(dirpath, fn)).st_size
                except OSError:
                    pass
        entries.append((name, size))
    return entries


def apply_prune(root, names):
    """Delete the given incident folders; return the deleted paths."""
    deleted = []
    for name in names:
        if not _INCIDENT_DIR.match(name):
            continue
        path = os.path.join(root, name)
        shutil.rmtree(path)
        deleted.append(path)
    return deleted
