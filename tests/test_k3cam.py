"""Unit tests for the k3cam stack CLI and compose contract (stdlib only)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_loader = importlib.machinery.SourceFileLoader("k3cam_cli", str(REPO / "k3cam"))
_spec = importlib.util.spec_from_loader("k3cam_cli", _loader)
k3cam = importlib.util.module_from_spec(_spec)
_loader.exec_module(k3cam)


def fake_hasher(root, plain):
    """Stand-in for mosquitto_passwd -U: rewrite in place with fake hashes."""
    lines = [l.split(":", 1)[0] + ":$7$fakehash" for l in plain.read_text().splitlines()]
    plain.write_text("\n".join(lines) + "\n")


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


class Workdir(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "frigate").mkdir()
        shutil.copy(REPO / ".env.example", self.root / ".env.example")
        shutil.copy(REPO / k3cam.TEMPLATE, self.root / k3cam.TEMPLATE)

    def run_quiet(self, fn, *a, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            fn(*a, **kw)
        return out.getvalue() + err.getvalue()

    def all_secret_values(self):
        return k3cam.secret_values(self.root)


class InitSecretsTest(Workdir):
    FILES = ["mqtt-frigate.env", "mqtt-guard.env", "mqtt-ha.env", "go2rtc.env", "camera.env",
             "mosquitto.passwd"]

    def test_creates_all_files_0600_with_contract_keys(self):
        self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        for name in self.FILES:
            self.assertEqual(mode(self.root / "secrets" / name), 0o600, name)
        for name in ("mqtt-frigate.env", "mqtt-guard.env", "mqtt-ha.env"):
            env = k3cam.parse_env(self.root / "secrets" / name)
            self.assertTrue(env["MQTT_USER"])
            self.assertGreaterEqual(len(env["MQTT_PASSWORD"]), 32)
        fr = k3cam.parse_env(self.root / "secrets/mqtt-frigate.env")
        self.assertEqual(fr["FRIGATE_MQTT_PASSWORD"], fr["MQTT_PASSWORD"])
        g = k3cam.parse_env(self.root / "secrets/go2rtc.env")
        self.assertTrue(g["FRIGATE_GO2RTC_USER"])
        self.assertGreaterEqual(len(g["FRIGATE_GO2RTC_PASS"]), 32)
        self.assertEqual(set(k3cam.parse_env(self.root / "secrets/camera.env")),
                         {"FRIGATE_CAM_USER", "FRIGATE_CAM_PASS"})
        users = [l.split(":")[0] for l in (self.root / "secrets/mosquitto.passwd").read_text().split()]
        self.assertEqual(sorted(users), ["frigate", "guard", "ha"])
        self.assertFalse((self.root / "secrets/mosquitto.passwd.plain").exists())
        self.assertTrue((self.root / ".env").exists())

    def test_env_gets_deploy_user_uid_gid(self):
        with mock.patch.object(k3cam.os, "getuid", return_value=4242), \
                mock.patch.object(k3cam.os, "getgid", return_value=4343):
            self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        env = k3cam.parse_env(self.root / ".env")
        self.assertEqual((env["K3CAM_UID"], env["K3CAM_GID"]), ("4242", "4343"))

    def test_existing_env_keeps_user_values_and_gets_missing_keys(self):
        (self.root / ".env").write_text("K3CAM_UID=7\nK3CAM_DATA=/x\n")
        with mock.patch.object(k3cam.os, "getuid", return_value=4242), \
                mock.patch.object(k3cam.os, "getgid", return_value=4343):
            self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        env = k3cam.parse_env(self.root / ".env")
        self.assertEqual((env["K3CAM_UID"], env["K3CAM_GID"], env["K3CAM_DATA"]), ("7", "4343", "/x"))

    def test_passwords_distinct(self):
        self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        self.assertEqual(len(self.all_secret_values()), 4)  # 3 mqtt + go2rtc

    def test_second_run_changes_nothing(self):
        self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        snap = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        hasher = mock.Mock()
        out = self.run_quiet(k3cam.init_secrets, self.root, hasher=hasher)
        hasher.assert_not_called()
        after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(snap, after)
        self.assertNotIn("created", out)

    def test_stdout_contains_no_secret_value(self):
        out = self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        out += self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        vals = self.all_secret_values()
        self.assertTrue(vals)
        for v in vals:
            self.assertNotIn(v, out)
        self.assertIn("created secrets/mqtt-ha.env", out)

    def test_hash_command_has_no_password_in_argv(self):
        self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        argv = " ".join(k3cam.mosquitto_hash_cmd(self.root, "mosquitto.passwd.plain"))
        self.assertIn("mosquitto_passwd -U /s/mosquitto.passwd.plain", argv)
        self.assertIn("eclipse-mosquitto:2", argv)
        for v in self.all_secret_values():
            self.assertNotIn(v, argv)


class RenderTest(Workdir):
    def prepare(self, user="camuser"):
        self.run_quiet(k3cam.init_secrets, self.root, hasher=fake_hasher)
        k3cam.write_private(self.root / "secrets/camera.env",
                            "FRIGATE_CAM_USER=camuser\nFRIGATE_CAM_PASS=Sup3rS3cretCamPass\n")
        k3cam.set_env_keys(self.root / ".env", {"K3CAM_CAM_USER": user})

    def rendered(self):
        return (self.root / k3cam.RENDERED).read_text()

    def test_render_uses_placeholders_and_no_secret(self):
        self.prepare()
        self.run_quiet(k3cam.render, self.root)
        out = self.rendered()
        self.assertIn("rtsp://camuser:{FRIGATE_CAM_PASS}@192.168.178.11:554/stream1", out)
        self.assertIn("rtsp://camuser:{FRIGATE_CAM_PASS}@192.168.178.11:554/stream2", out)
        for ph in ("{FRIGATE_GO2RTC_USER}", "{FRIGATE_GO2RTC_PASS}",
                   "{FRIGATE_MQTT_USER}", "{FRIGATE_MQTT_PASSWORD}"):
            self.assertIn(ph, out)
        self.assertNotIn("${", out)
        for v in self.all_secret_values():
            self.assertNotIn(v, out)
        self.assertNotIn("5000", out)

    def test_render_contract_names(self):
        self.prepare()
        self.run_quiet(k3cam.render, self.root)
        out = self.rendered()
        for name in ("bedroom_main:", "bedroom_sub:", "bedroom_audio:", "  bedroom:"):
            self.assertIn(name, out)
        self.assertRegex(out, r"bedroom_sub\n\s+input_args: \S+\n\s+roles:\n\s+- detect")
        self.assertRegex(out, r"bedroom_main\n\s+input_args: \S+\n\s+roles:\n\s+- record")
        self.assertRegex(out, r"continuous:\n\s+days: 0\.135")
        self.assertRegex(out, r"track:\n\s+- person\n\n")
        self.assertRegex(out, r"type: openvino\n\s+device: CPU")

    def test_render_refuses_empty_user(self):
        self.prepare(user="")
        with self.assertRaises(SystemExit):
            self.run_quiet(k3cam.render, self.root)
        self.assertFalse((self.root / k3cam.RENDERED).exists())

    def test_render_refuses_when_secret_would_leak(self):
        self.prepare(user="Sup3rS3cretCamPass")  # password typed as the user name
        with self.assertRaises(SystemExit):
            self.run_quiet(k3cam.render, self.root)
        self.assertFalse((self.root / k3cam.RENDERED).exists())

    def test_render_rejects_yaml_injection_in_user(self):
        self.prepare(user='x"\n  evil: 1')
        with self.assertRaises(SystemExit):
            self.run_quiet(k3cam.render, self.root)


class SetCameraTest(Workdir):
    def test_refuses_non_tty(self):
        stdin = mock.Mock(isatty=lambda: False)
        ask = mock.Mock(return_value="pw")
        with self.assertRaises(SystemExit):
            self.run_quiet(k3cam.set_camera, self.root, "192.168.178.11", "cam", stdin=stdin, ask=ask)
        ask.assert_not_called()
        self.assertFalse((self.root / "secrets/camera.env").exists())

    def test_tty_writes_0600_urlencoded_and_env(self):
        stdin = mock.Mock(isatty=lambda: True)
        pw = "p@ss:w/rd%x"
        out = self.run_quiet(k3cam.set_camera, self.root, "192.168.178.12", "camuser",
                             stdin=stdin, ask=mock.Mock(return_value=pw))
        cam = self.root / "secrets/camera.env"
        self.assertEqual(mode(cam), 0o600)
        env = k3cam.parse_env(cam)
        self.assertEqual(env["FRIGATE_CAM_USER"], "camuser")
        self.assertEqual(env["FRIGATE_CAM_PASS"], "p%40ss%3Aw%2Frd%25x")
        dotenv = k3cam.parse_env(self.root / ".env")
        self.assertEqual((dotenv["K3CAM_CAM_HOST"], dotenv["K3CAM_CAM_USER"]),
                         ("192.168.178.12", "camuser"))
        self.assertNotIn("p@ss", out)
        self.assertNotIn(env["FRIGATE_CAM_PASS"], out)

    def test_mismatch_writes_nothing(self):
        stdin = mock.Mock(isatty=lambda: True)
        with self.assertRaises(SystemExit):
            self.run_quiet(k3cam.set_camera, self.root, "192.168.178.11", "cam", stdin=stdin,
                           ask=mock.Mock(side_effect=["a", "b"]))
        self.assertFalse((self.root / "secrets/camera.env").exists())


class RemoteAndTestCmdTest(Workdir):
    def test_rsync_never_ships_state_and_never_deletes(self):
        cmd = k3cam.rsync_cmd(Path("/x"))
        for e in (".env", "secrets/", "frigate/frigate.rendered.yml", ".git"):
            self.assertIn(e, cmd)
        self.assertFalse(any(a.startswith("--delete") for a in cmd))

    def test_test_commands_cover_existing_suites_only(self):
        (self.root / "tests").mkdir()
        (self.root / "guard/tests").mkdir(parents=True)
        cmds = k3cam.test_commands(self.root)
        dirs = [c[5] for c in cmds]
        self.assertEqual(dirs, [str(self.root / "tests"), str(self.root / "guard/tests")])
        self.assertEqual(cmds[0][1:5], ["-m", "unittest", "discover", "-s"])


def published_ports(text):
    """Entries of every `ports:` list in compose.yaml (indentation-based, no yaml lib)."""
    ports, indent = [], None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        ind = len(line) - len(line.lstrip())
        if line.strip() == "ports:":
            indent = ind
            continue
        if indent is not None:
            if ind > indent:
                ports.append(line.strip().lstrip("- ").strip().strip("'\""))
                continue
            indent = None
    return ports


class ComposeContractTest(unittest.TestCase):
    def setUp(self):
        self.text = (REPO / "compose.yaml").read_text()

    def test_published_ports_exact(self):
        ports = published_ports(self.text)
        for p in ports:
            self.assertNotRegex(p, r"(^|:)(1984|8555)(/|$)", f"internal port published: {p}")
            if re.search(r"(^|:)5000(/|$)", p):
                self.assertTrue(p.startswith("127.0.0.1:"), f"unauthenticated 5000 exposed: {p}")
        self.assertEqual(sorted(ports),
                         sorted(["8971:8971", "127.0.0.1:5000:5000", "8554:8554", "1883:1883"]))

    def test_no_host_network_or_privileged(self):
        self.assertNotIn("network_mode", self.text)
        self.assertNotIn("privileged", self.text)

    def test_contract_basics(self):
        self.assertRegex(self.text, r"(?m)^name: k3cam$")
        self.assertIn("image: ghcr.io/blakeblackshear/frigate:0.17.0", self.text)
        self.assertIn('shm_size: "256mb"', self.text)
        self.assertIn("image: eclipse-mosquitto:2", self.text)
        self.assertIn("build: ./guard", self.text)
        self.assertRegex(self.text, r"sim:\n\s+internal: true")
        for f in ("camera.env", "go2rtc.env", "mqtt-frigate.env", "mqtt-guard.env"):
            self.assertIn(f"secrets/{f}", self.text)

    def test_mosquitto_conf(self):
        conf = (REPO / "mosquitto/mosquitto.conf").read_text()
        for line in ("allow_anonymous false", "persistence true",
                     "password_file /mosquitto/config/passwd", "listener 1883"):
            self.assertIn(line, conf.splitlines())


class RetentionTest(unittest.TestCase):
    def test_every_record_retention_covers_the_guard_export_window(self):
        sys.path.insert(0, str(REPO / "guard"))
        try:
            from k3cam_guard.core import EXPORT_MARGIN_S, POST_S, PRE_S
        finally:
            sys.path.remove(str(REPO / "guard"))
        text = (REPO / k3cam.TEMPLATE).read_text()
        record = re.search(r"^record:\n((?:[ \t]+.*\n|\n)+)", text, re.M).group(1)
        days = [float(d) for d in re.findall(r"^\s*days:\s*([0-9.]+)", record, re.M)]
        self.assertEqual(len(days), 4)  # continuous, motion, alerts, detections
        need = PRE_S + POST_S + EXPORT_MARGIN_S
        for d in days:
            self.assertGreaterEqual(d * 86400, need)


if __name__ == "__main__":
    unittest.main()
