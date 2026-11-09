import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PI))
import k3cam_audio as ka  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
PW = "Zebra-Pw-9431x%40q"          # as written in the URL
PW_DECODED = "Zebra-Pw-9431x@q"    # as a tool may print it
URL = f"rtsp://k3cam:{PW}@k3server:8554/bedroom_audio"
BCM = "pulse/alsa_output.platform-bcm2835_audio.stereo-fallback"


class FakeSystem:
    """Stands in for pactl/systemctl/bluetoothctl/ffprobe; records every argv."""

    def __init__(self):
        self.calls = []
        self.sinks = (FIX / "pi_sinks.txt").read_text()
        self.sources = [(FIX / "pi_sources.txt").read_text()]  # one entry per poll, last repeats
        self.default_source = ""
        self.active = {ka.MIC_UNIT: "active", ka.LVA_UNIT: "active"}
        self.bt = {}
        self.ffprobe = (0, "codec_name=aac\nsample_rate=16000\n", "")

    def __call__(self, argv):
        self.calls.append(list(argv))
        a = tuple(argv)
        if a == ("pactl", "list", "short", "sinks"):
            return 0, self.sinks, ""
        if a == ("pactl", "list", "short", "sources"):
            return 0, self.sources.pop(0) if len(self.sources) > 1 else self.sources[0], ""
        if a == ("pactl", "get-default-source"):
            return 0, self.default_source + "\n", ""
        if a[:3] == ("systemctl", "--user", "restart"):
            return 0, "", ""
        if a[:3] == ("systemctl", "--user", "is-active"):
            state = self.active[a[3]]
            return (0 if state == "active" else 3), state + "\n", ""
        if a[0] == "bluetoothctl":
            return self.bt.get(a[1], (0, f"{a[1]} successful\n", ""))
        if a[0] == "ffprobe":
            return self.ffprobe
        raise AssertionError(f"unexpected command {argv}")

    def restarts(self):
        return [c[3:] for c in self.calls if c[:3] == ["systemctl", "--user", "restart"]]


class CliTest(unittest.TestCase):
    def setUp(self):
        for target in ("subprocess.run", "os.execv"):  # nothing may reach the real system
            p = mock.patch(target, side_effect=AssertionError(f"real {target} called"))
            p.start()
            self.addCleanup(p.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.env = Path(d.name) / "pi.env"
        self.env.write_text(f"# k3cam\nK3CAM_RTSP_URL={URL}\nK3CAM_MIC=camera\n"
                            "K3CAM_OUTPUT=default\nK3CAM_BT_MAC=\nK3CAM_WAKE_WORD=okay_nabu\n")
        self.sys = FakeSystem()
        self.t = 0.0
        self.sleeps = 0
        self.execs = []

    def sleep(self, s):
        self.sleeps += 1
        self.t += s

    def main(self, *argv):
        self.out, self.err = io.StringIO(), io.StringIO()
        return ka.main(list(argv), runner=self.sys, env_path=self.env, stdout=self.out,
                       stderr=self.err, sleep=self.sleep, clock=lambda: self.t,
                       exec_=lambda a, cwd: self.execs.append((a, cwd)))

    def read(self):
        return ka.read_env(self.env)

    # set-output
    def test_set_output_jack_writes_env_and_restarts_lva_only(self):
        self.assertEqual(self.main("set-output", "jack"), 0)
        env = self.read()
        self.assertEqual((env["K3CAM_OUTPUT"], env["K3CAM_OUTPUT_DEVICE"]), ("jack", BCM))
        self.assertEqual(env["K3CAM_RTSP_URL"], URL)
        self.assertTrue(self.env.read_text().startswith("# k3cam\n"))
        self.assertEqual(self.sys.restarts(), [[ka.LVA_UNIT]])

    def test_set_output_bluetooth_uses_paired_mac(self):
        self.env.write_text(self.env.read_text().replace("K3CAM_BT_MAC=", "K3CAM_BT_MAC=11:22:33:44:55:66"))
        self.assertEqual(self.main("set-output", "bluetooth"), 0)
        self.assertEqual(self.read()["K3CAM_OUTPUT_DEVICE"], "pulse/bluez_output.11_22_33_44_55_66.1")

    def test_set_output_missing_sink_changes_nothing(self):
        self.sys.sinks = (FIX / "pc_sinks.txt").read_text()
        before = self.env.read_text()
        self.assertEqual(self.main("set-output", "jack"), 1)
        self.assertIn("no jack sink found", self.err.getvalue())
        self.assertEqual(self.env.read_text(), before)
        self.assertEqual(self.sys.restarts(), [])

    # set-mic
    def test_set_mic_local_restarts_mic_then_lva(self):
        self.assertEqual(self.main("set-mic", "local"), 0)
        self.assertEqual(self.read()["K3CAM_MIC"], "local")
        self.assertEqual(self.sys.restarts(), [[ka.MIC_UNIT, ka.LVA_UNIT]])

    def test_set_mic_rejects_unknown(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main("set-mic", "bogus")

    # pair
    def test_pair_pairs_trusts_connects_and_stores_upper_mac(self):
        self.assertEqual(self.main("pair", "aa:bb:cc:dd:ee:01"), 0)
        self.assertEqual([c for c in self.sys.calls if c[0] == "bluetoothctl"],
                         [["bluetoothctl", s, "AA:BB:CC:DD:EE:01"] for s in ("pair", "trust", "connect")])
        self.assertEqual(self.read()["K3CAM_BT_MAC"], "AA:BB:CC:DD:EE:01")

    def test_pair_already_paired_is_fine(self):
        self.sys.bt["pair"] = (1, "Failed to pair: org.bluez.Error.AlreadyExists\n", "")
        self.assertEqual(self.main("pair", "AA:BB:CC:DD:EE:01"), 0)
        self.assertEqual(self.read()["K3CAM_BT_MAC"], "AA:BB:CC:DD:EE:01")

    def test_pair_failure_with_rc0_is_detected_and_not_stored(self):
        self.sys.bt["connect"] = (0, "Failed to connect: org.bluez.Error.Failed\n", "")
        self.assertEqual(self.main("pair", "AA:BB:CC:DD:EE:01"), 1)
        self.assertIn("connect", self.err.getvalue())
        self.assertEqual(self.read()["K3CAM_BT_MAC"], "")

    def test_pair_rejects_bad_mac_without_running_anything(self):
        self.assertEqual(self.main("pair", "AA:BB:CC;rm -rf"), 1)
        self.assertEqual(self.sys.calls, [])

    # doctor
    def test_doctor_never_prints_the_rtsp_password(self):
        self.sys.ffprobe = (1, "", f"[rtsp @ 0x55] method DESCRIBE failed: 401 Unauthorized\n"
                                   f"{URL}: Server returned 401 Unauthorized\n"
                                   f"auth user k3cam pass {PW_DECODED}\n")
        self.assertEqual(self.main("doctor"), 1)
        out, err = self.out.getvalue(), self.err.getvalue()
        for secret in (PW, PW_DECODED, "Zebra-Pw-9431x"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)
        self.assertIn("rtsp://k3cam:***@k3server:8554/bedroom_audio", out)
        self.assertIn("401 Unauthorized", out)
        self.assertIn(URL, [c[-1] for c in self.sys.calls if c[0] == "ffprobe"])

    def test_doctor_all_good(self):
        self.assertEqual(self.main("doctor"), 0)
        out = self.out.getvalue()
        self.assertIn("ok   rtsp: codec=aac sample_rate=16000", out)
        self.assertIn("ok   output default -> pulse", out)
        self.assertIn(f"ok   mic camera -> {ka.MIC_SOURCE} (present)", out)
        self.assertIn(f"ok   unit {ka.LVA_UNIT}: active", out)
        self.assertNotIn("FAIL", out)

    def test_doctor_reports_inactive_unit_and_missing_mic(self):
        self.sys.active[ka.LVA_UNIT] = "inactive"
        self.sys.sources = [(FIX / "pc_sources.txt").read_text()]
        self.assertEqual(self.main("doctor"), 1)
        out = self.out.getvalue()
        self.assertIn(f"FAIL unit {ka.LVA_UNIT}: inactive", out)
        self.assertIn(f"FAIL mic camera -> {ka.MIC_SOURCE} (missing)", out)

    # run-lva
    def lva(self, src, dev, wake="okay_nabu", lva_dir=None):
        lva_dir = Path(lva_dir or os.path.expanduser("~/linux-voice-assistant"))
        py = str(lva_dir / ".venv/bin/python3")
        return [([py, "-m", "linux_voice_assistant", "--name", "k3cam", "--wake-model", wake,
                  "--audio-input-device", src, "--audio-output-device", dev], str(lva_dir))]

    def test_run_lva_camera_waits_for_k3cam_mic(self):
        self.env.write_text(self.env.read_text() + f"K3CAM_OUTPUT_DEVICE={BCM}\n")
        empty = (FIX / "pc_sources.txt").read_text()
        self.sys.sources = [empty, empty, (FIX / "pi_sources.txt").read_text()]
        self.assertEqual(self.main("run-lva"), 0)
        self.assertEqual(self.sleeps, 2)
        self.assertEqual(self.execs, self.lva(ka.MIC_SOURCE, BCM))

    def test_run_lva_camera_wait_is_bounded(self):
        self.sys.sources = [(FIX / "pc_sources.txt").read_text()]
        self.assertEqual(self.main("run-lva"), 1)
        self.assertEqual(self.execs, [])
        self.assertLessEqual(self.sleeps, ka.MIC_WAIT + 1)
        self.assertIn("did not appear", self.err.getvalue())

    def test_run_lva_local_uses_default_source_and_env_dirs(self):
        usb = "alsa_input.usb-C-Media_Electronics_Inc._USB_Audio_Device-00.mono-fallback"
        self.sys.default_source = usb
        self.env.write_text(self.env.read_text().replace("K3CAM_MIC=camera", "K3CAM_MIC=local")
                            .replace("K3CAM_WAKE_WORD=okay_nabu", "K3CAM_WAKE_WORD=hey_mycroft")
                            + f"K3CAM_OUTPUT_DEVICE={BCM}\nK3CAM_LVA_DIR=/opt/lva\n")
        self.assertEqual(self.main("run-lva"), 0)
        self.assertEqual(self.execs, self.lva(usb, BCM, wake="hey_mycroft", lva_dir="/opt/lva"))
        self.assertEqual(self.sleeps, 0)

    def test_run_lva_without_device_resolves_output_kind(self):
        self.env.write_text(self.env.read_text().replace("K3CAM_OUTPUT=default", "K3CAM_OUTPUT=jack"))
        self.assertEqual(self.main("run-lva"), 0)
        self.assertEqual(self.execs, self.lva(ka.MIC_SOURCE, BCM))


class LauncherTest(unittest.TestCase):
    def test_launcher_is_executable_and_runs(self):
        exe = PI / "k3cam-audio"
        self.assertTrue(os.access(exe, os.X_OK))
        p = subprocess.run([sys.executable, str(exe), "--help"], capture_output=True, text=True,
                           timeout=30, env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        self.assertEqual(p.returncode, 0, p.stderr)
        for cmd in ("set-output", "set-mic", "pair", "doctor", "run-lva"):
            self.assertIn(cmd, p.stdout)


if __name__ == "__main__":
    unittest.main()
