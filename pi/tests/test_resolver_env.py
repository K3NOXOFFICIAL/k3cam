import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

PI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PI))
import k3cam_audio as ka  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def names(fixture):
    return ka.short_names((FIX / fixture).read_text())


class ResolverTest(unittest.TestCase):
    def test_default_is_pulse(self):
        self.assertEqual(ka.resolve_output("default", []), "pulse")

    def test_bluetooth_first_bluez_without_mac(self):
        self.assertEqual(ka.resolve_output("bluetooth", names("pi_sinks.txt")),
                         "pulse/bluez_output.AA_BB_CC_DD_EE_01.1")

    def test_bluetooth_mac_must_match(self):
        self.assertEqual(ka.resolve_output("bluetooth", names("pi_sinks.txt"), "11:22:33:44:55:66"),
                         "pulse/bluez_output.11_22_33_44_55_66.1")
        self.assertEqual(ka.resolve_output("bluetooth", names("pi_sinks.txt"), "aa:bb:cc:dd:ee:01"),
                         "pulse/bluez_output.AA_BB_CC_DD_EE_01.1")
        with self.assertRaises(ka.AudioError):
            ka.resolve_output("bluetooth", names("pi_sinks.txt"), "00:00:00:00:00:99")

    def test_bluetooth_legacy_bluez_sink(self):
        self.assertEqual(ka.resolve_output("bluetooth", ["alsa_output.usb-x", "bluez_sink.AA_BB.a2dp_sink"]),
                         "pulse/bluez_sink.AA_BB.a2dp_sink")

    def test_bluetooth_missing_on_pc(self):
        with self.assertRaises(ka.AudioError):
            ka.resolve_output("bluetooth", names("pc_sinks.txt"))

    def test_usb(self):
        self.assertEqual(ka.resolve_output("usb", names("pi_sinks.txt")),
                         "pulse/alsa_output.usb-C-Media_Electronics_Inc._USB_Audio_Device-00.analog-stereo")

    def test_jack_is_bcm2835_never_hdmi_or_usb(self):
        self.assertEqual(ka.resolve_output("jack", names("pi_sinks.txt")),
                         "pulse/alsa_output.platform-bcm2835_audio.stereo-fallback")

    def test_jack_pc_has_only_usb_and_hdmi(self):
        with self.assertRaises(ka.AudioError):
            ka.resolve_output("jack", names("pc_sinks.txt"))

    def test_jack_generic_analog(self):
        self.assertEqual(ka.resolve_output("jack", ["alsa_output.pci-0000_00_1f.3.hdmi-stereo",
                                                    "alsa_output.pci-0000_00_1f.3.analog-stereo"]),
                         "pulse/alsa_output.pci-0000_00_1f.3.analog-stereo")

    def test_unknown_kind(self):
        with self.assertRaises(ka.AudioError):
            ka.resolve_output("hdmi", names("pi_sinks.txt"))

    def test_local_source_keeps_real_default(self):
        default = "alsa_input.usb-FIFINE_Microphones_fifine_Microphone_REV1.0-00.analog-stereo"
        self.assertEqual(ka.resolve_local_source(names("pc_sources.txt"), default), default)

    def test_local_source_skips_k3cam_mic_and_monitors(self):
        self.assertEqual(ka.resolve_local_source(names("pi_sources.txt"), "k3cam_mic"),
                         "alsa_input.usb-C-Media_Electronics_Inc._USB_Audio_Device-00.mono-fallback")
        with self.assertRaises(ka.AudioError):
            ka.resolve_local_source(["k3cam_mic", "x.monitor"], "k3cam_mic")


class EnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "cfg" / "pi.env"

    def tearDown(self):
        self.tmp.cleanup()

    def test_update_keeps_unrelated_keys_comments_and_order(self):
        self.path.parent.mkdir()
        self.path.write_text("# head\nK3CAM_RTSP_URL=rtsp://u:pw@h:8554/x\n\nK3CAM_OUTPUT=default\nOTHER=1\n")
        os.chmod(self.path, 0o644)
        ka.update_env(self.path, {"K3CAM_OUTPUT": "usb", "K3CAM_OUTPUT_DEVICE": "pulse/a"})
        self.assertEqual(self.path.read_text(),
                         "# head\nK3CAM_RTSP_URL=rtsp://u:pw@h:8554/x\n\nK3CAM_OUTPUT=usb\nOTHER=1\n"
                         "K3CAM_OUTPUT_DEVICE=pulse/a\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["pi.env"])

    def test_duplicate_keys_all_updated(self):
        self.path.parent.mkdir()
        self.path.write_text("K3CAM_MIC=camera\nK3CAM_MIC=camera\n")
        ka.update_env(self.path, {"K3CAM_MIC": "local"})
        self.assertEqual(ka.read_env(self.path)["K3CAM_MIC"], "local")
        self.assertNotIn("camera", self.path.read_text())

    def test_created_from_example_only_if_missing(self):
        example = self.dir / "pi.env.example"
        example.write_text("# example\nK3CAM_MIC=camera\nK3CAM_WAKE_WORD=okay_nabu\n")
        ka.update_env(self.path, {"K3CAM_MIC": "local"}, example)
        self.assertEqual(self.path.read_text(), "# example\nK3CAM_MIC=local\nK3CAM_WAKE_WORD=okay_nabu\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        example.write_text("K3CAM_MIC=camera\nNEW=1\n")
        ka.update_env(self.path, {"K3CAM_MIC": "camera"}, example)
        self.assertNotIn("NEW", ka.read_env(self.path))

    def test_read_env_strips_quotes(self):
        self.path.parent.mkdir()
        self.path.write_text('A="x y"\n# B=2\nC=\n')
        self.assertEqual(ka.read_env(self.path), {"A": "x y", "C": ""})


if __name__ == "__main__":
    unittest.main()
