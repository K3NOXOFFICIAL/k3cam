"""k3cam Pi audio: output/mic resolution and pi.env handling (python >= 3.11, stdlib only)."""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

HERE = Path(__file__).resolve().parent
ENV_PATH = Path.home() / ".config/k3cam/pi.env"
EXAMPLE_PATH = HERE / "pi.env.example"
MIC_SOURCE = "k3cam_mic"
OUTPUTS = ("jack", "bluetooth", "usb", "default")
MICS = ("camera", "local")
MIC_UNIT = "k3cam-mic.service"
LVA_UNIT = "k3cam-lva.service"
MIC_WAIT = 30.0
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
URL_PASS_RE = re.compile(r"(rtsps?://[^:/@\s]+:)[^@\s]+@")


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


# ---- CLI -----------------------------------------------------------------
# Everything outside Python (pactl, systemctl, bluetoothctl, ffprobe) goes
# through one runner: runner(argv) -> (rc, stdout, stderr). Tests inject a fake.

def run(argv, timeout=30):
    """Default runner. Never raises: subprocess errors embed argv (the RTSP URL)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout}s"
    return p.returncode, p.stdout, p.stderr


def exec_lva(argv, cwd):
    os.chdir(cwd)
    os.execv(argv[0], argv)


def mask(text, env):
    """The one masking function: hide the RTSP password (raw, decoded, any userinfo)."""
    pw = urlsplit(env.get("K3CAM_RTSP_URL", "")).password or ""
    for secret in {pw, unquote(pw)}:
        if secret:
            text = text.replace(secret, "***")
    return URL_PASS_RE.sub(r"\1***@", text)


class Ctx:
    def __init__(self, env_path, runner, stdout, stderr, sleep, clock, exec_):
        self.env_path, self.runner = Path(env_path), runner
        self.stdout, self.stderr = stdout, stderr
        self.sleep, self.clock, self.exec_ = sleep, clock, exec_
        self.env = read_env(self.env_path)

    def emit(self, text, err=False):
        """The only output path; every line is masked."""
        stream = self.stderr if err else self.stdout
        for line in str(text).splitlines() or [""]:
            stream.write(mask(line, self.env) + "\n")

    def check(self, argv):
        rc, out, err = self.runner(argv)
        if rc != 0:
            raise AudioError(f"{argv[0]} {argv[1]} failed (rc {rc}): {(err or out).strip()}")
        return out

    def sinks(self):
        return short_names(self.check(["pactl", "list", "short", "sinks"]))

    def sources(self):
        return short_names(self.check(["pactl", "list", "short", "sources"]))

    def local_source(self, sources):
        rc, out, _ = self.runner(["pactl", "get-default-source"])
        return resolve_local_source(sources, out.strip() if rc == 0 else "")

    def restart(self, *units):
        self.check(["systemctl", "--user", "restart", *units])

    def update(self, updates):
        update_env(self.env_path, updates)
        self.env.update(updates)


def cmd_set_output(ctx, kind):
    dev = resolve_output(kind, ctx.sinks(), ctx.env.get("K3CAM_BT_MAC", ""))
    ctx.update({"K3CAM_OUTPUT": kind, "K3CAM_OUTPUT_DEVICE": dev})
    ctx.restart(LVA_UNIT)
    ctx.emit(f"output {kind} -> {dev}; restarted {LVA_UNIT}")
    return 0


def cmd_set_mic(ctx, mic):
    ctx.update({"K3CAM_MIC": mic})
    ctx.restart(MIC_UNIT, LVA_UNIT)
    ctx.emit(f"mic {mic}; restarted {MIC_UNIT} {LVA_UNIT}")
    return 0


def cmd_pair(ctx, mac):
    mac = mac.upper()
    if not MAC_RE.match(mac):
        raise AudioError(f"not a MAC address: {mac!r}")
    for step in ("pair", "trust", "connect"):
        rc, out, err = ctx.runner(["bluetoothctl", step, mac])
        text = (out + err).strip()
        if step == "pair" and "AlreadyExists" in text:
            continue
        # older bluetoothctl exits 0 on failure, so read the text too
        if rc != 0 or "Failed" in text or "not available" in text:
            raise AudioError(f"bluetoothctl {step} {mac} failed: {text}")
    ctx.update({"K3CAM_BT_MAC": mac})
    ctx.emit(f"paired {mac}; now run: k3cam-audio set-output bluetooth")
    return 0


def probe_rtsp(ctx, url):
    """(ok, lines) from ffprobe on the audio stream; lines may contain the URL."""
    rc, out, err = ctx.runner([
        "ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "5000000",
        "-select_streams", "a:0", "-show_entries", "stream=codec_name,sample_rate",
        "-of", "default=noprint_wrappers=1", url])
    info = dict(kv for kv in map(_parse, out.splitlines()) if kv)
    if rc == 0 and info.get("codec_name"):
        return True, [f"rtsp: codec={info['codec_name']} sample_rate={info.get('sample_rate', '?')}"]
    why = (err or out).strip() or "no audio stream"
    return False, [f"rtsp: probe failed (rc {rc})"] + ["  " + line for line in why.splitlines()]


def cmd_doctor(ctx):
    env, bad = ctx.env, 0

    def item(ok, text):
        nonlocal bad
        bad += not ok
        ctx.emit(("ok   " if ok else "FAIL ") + text)

    ctx.emit(f"env: {ctx.env_path} ({'present' if ctx.env_path.exists() else 'MISSING'})")
    for key in ("K3CAM_RTSP_URL", "K3CAM_MIC", "K3CAM_OUTPUT", "K3CAM_OUTPUT_DEVICE",
                "K3CAM_BT_MAC", "K3CAM_WAKE_WORD"):
        ctx.emit(f"  {key}={env.get(key, '')}")
    sinks = sources = []
    try:
        sinks = ctx.sinks()
        sources = ctx.sources()
    except AudioError as e:
        item(False, str(e))
    ctx.emit("sinks: " + (", ".join(sinks) or "(none)"))
    ctx.emit("sources: " + (", ".join(sources) or "(none)"))
    kind = env.get("K3CAM_OUTPUT", "default")
    try:
        item(True, f"output {kind} -> {resolve_output(kind, sinks, env.get('K3CAM_BT_MAC', ''))}")
    except AudioError as e:
        item(False, f"output {kind}: {e}")
    mic = env.get("K3CAM_MIC", "camera")
    if mic == "local":
        try:
            item(True, f"mic local -> {ctx.local_source(sources)}")
        except AudioError as e:
            item(False, f"mic local: {e}")
    else:
        item(MIC_SOURCE in sources, f"mic {mic} -> {MIC_SOURCE} "
             f"({'present' if MIC_SOURCE in sources else 'missing'})")
    url = env.get("K3CAM_RTSP_URL", "")
    if url:
        ok, lines = probe_rtsp(ctx, url)
        item(ok, "\n".join(lines))
    else:
        item(False, "rtsp: K3CAM_RTSP_URL not set")
    for unit in (MIC_UNIT, LVA_UNIT):
        rc, out, _ = ctx.runner(["systemctl", "--user", "is-active", unit])
        state = out.strip() or "unknown"
        item(rc == 0 and state == "active", f"unit {unit}: {state}")
    return 1 if bad else 0


def lva_argv(ctx, src, dev):
    lva = Path(os.path.expanduser(ctx.env.get("K3CAM_LVA_DIR") or "~/linux-voice-assistant"))
    py = str(lva / ".venv/bin/python3")
    return lva, [py, "-m", "linux_voice_assistant", "--name", "k3cam",
                 "--wake-model", ctx.env.get("K3CAM_WAKE_WORD") or "okay_nabu",
                 "--audio-input-device", src, "--audio-output-device", dev]


def cmd_run_lva(ctx, wait=MIC_WAIT):
    env = ctx.env
    mic = env.get("K3CAM_MIC") or "camera"
    if mic == "camera":
        deadline = ctx.clock() + wait
        while MIC_SOURCE not in ctx.sources():
            if ctx.clock() >= deadline:
                raise AudioError(f"{MIC_SOURCE} did not appear within {wait:.0f}s "
                                 f"(is {MIC_UNIT} running?)")
            ctx.sleep(1)
        src = MIC_SOURCE
    elif mic == "local":
        src = ctx.local_source(ctx.sources())
    else:
        raise AudioError(f"unknown K3CAM_MIC {mic!r} (use {'|'.join(MICS)})")
    dev = env.get("K3CAM_OUTPUT_DEVICE") or resolve_output(
        env.get("K3CAM_OUTPUT") or "default", ctx.sinks(), env.get("K3CAM_BT_MAC", ""))
    cwd, argv = lva_argv(ctx, src, dev)
    ctx.emit(f"exec {' '.join(argv)}")
    ctx.exec_(argv, str(cwd))
    return 0


def parser():
    p = argparse.ArgumentParser(prog="k3cam-audio", description="k3cam Pi audio control")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("set-output", help="pick the speaker").add_argument("kind", choices=OUTPUTS)
    sub.add_parser("set-mic", help="camera mic or the Pi's own").add_argument("mic", choices=MICS)
    sub.add_parser("pair", help="pair+trust+connect a bluetooth speaker").add_argument("mac")
    sub.add_parser("doctor", help="show resolved devices, RTSP and unit state")
    sub.add_parser("run-lva", help="ExecStart of k3cam-lva.service")
    return p


def main(argv=None, *, runner=run, env_path=ENV_PATH, stdout=None, stderr=None,
         sleep=time.sleep, clock=time.monotonic, exec_=exec_lva):
    args = parser().parse_args(argv)
    ctx = Ctx(env_path, runner, stdout or sys.stdout, stderr or sys.stderr, sleep, clock, exec_)
    try:
        if args.cmd == "set-output":
            return cmd_set_output(ctx, args.kind)
        if args.cmd == "set-mic":
            return cmd_set_mic(ctx, args.mic)
        if args.cmd == "pair":
            return cmd_pair(ctx, args.mac)
        if args.cmd == "doctor":
            return cmd_doctor(ctx)
        return cmd_run_lva(ctx)
    except Exception as e:  # never a raw traceback: it could carry the URL
        ctx.emit(f"k3cam-audio {args.cmd}: {e}", err=True)
        return 1
