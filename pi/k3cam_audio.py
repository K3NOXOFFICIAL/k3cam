"""k3cam Pi audio: output/mic resolution and pi.env handling (python >= 3.11, stdlib only)."""
import os
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_PATH = Path.home() / ".config/k3cam/pi.env"
EXAMPLE_PATH = HERE / "pi.env.example"
MIC_SOURCE = "k3cam_mic"
OUTPUTS = ("jack", "bluetooth", "usb", "default")


class AudioError(Exception):
    pass


def short_names(text):
    """Names (2nd column) from `pactl list short sinks|sources`."""
    names = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 2 and cols[1]:
            names.append(cols[1])
    return names


def resolve_output(kind, sinks, bt_mac=""):
    """Return the LVA --audio-output-device value for an output kind."""
    if kind == "default":
        return "pulse"
    if kind == "bluetooth":
        mac = bt_mac.replace(":", "_").lower()
        hits = [s for s in sinks
                if s.startswith(("bluez_output.", "bluez_sink.")) and mac in s.lower()]
    elif kind == "usb":
        hits = [s for s in sinks if s.startswith("alsa_output.usb-")]
    elif kind == "jack":
        hits = [s for s in sinks
                if s.startswith("alsa_output.") and not s.startswith("alsa_output.usb-")
                and "hdmi" not in s.lower() and ("analog" in s or "bcm2835" in s)]
    else:
        raise AudioError(f"unknown output {kind!r} (use {'|'.join(OUTPUTS)})")
    if not hits:
        extra = f" for {bt_mac}" if kind == "bluetooth" and bt_mac else ""
        raise AudioError(f"no {kind} sink found{extra}")
    return "pulse/" + hits[0]


def resolve_local_source(sources, default=""):
    """The Pi's own mic: the default source unless it is k3cam_mic or a monitor."""
    ok = [s for s in sources if s != MIC_SOURCE and not s.endswith(".monitor")]
    if default in ok:
        return default
    if not ok:
        raise AudioError("no local microphone source found")
    return ok[0]


def _parse(line):
    s = line.strip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    key, val = s.split("=", 1)
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    return key.strip(), val


def read_env(path):
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return {}
    return dict(kv for kv in map(_parse, text.splitlines()) if kv)


def update_env(path, updates, example=EXAMPLE_PATH):
    """Set keys in place (keeping other lines), append new ones; atomic write, mode 0600."""
    path = Path(path)
    if path.exists():
        text = path.read_text()
    elif Path(example).exists():
        text = Path(example).read_text()
    else:
        text = ""
    lines = text.splitlines()
    done = set()
    for i, line in enumerate(lines):
        kv = _parse(line)
        if kv and kv[0] in updates:
            lines[i] = f"{kv[0]}={updates[kv[0]]}"
            done.add(kv[0])
    lines += [f"{k}={v}" for k, v in updates.items() if k not in done]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pi.env.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
