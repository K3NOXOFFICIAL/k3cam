"""apply.py against a fake HA (http.server), run as a subprocess like the real CLI."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest

from fake_ha import FakeHA

APPLY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "apply.py")
TOKEN = "TOKEN-SENTINEL-0123456789abcdefghijklmnop"
PASSWORD = "MQTTPW-SENTINEL-0123456789abcdefghijk"
BACKUP = ("POST", "/api/services/backup/create_automatic")


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = None

    def tearDown(self):
        if self.fake:
            self.fake.close()
        self.tmp.cleanup()

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def start(self, **kw):
        self.fake = FakeHA(TOKEN, **kw)
        return self.fake

    def run_apply(self, *args, url=None, token=TOKEN, applied=None):
        with open(self.path("ha.env"), "w") as f:
            f.write(f"HA_URL={url or self.fake.url}\nHA_TOKEN={token}\n")
        with open(self.path("mqtt-ha.env"), "w") as f:
            f.write(f"MQTT_USER=ha\nMQTT_PASSWORD={PASSWORD}\n")
        if applied is not None:
            with open(self.path("applied.json"), "w") as f:
                json.dump(applied, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(K3CAM_HA_ENV=self.path("ha.env"), K3CAM_APPLIED_FILE=self.path("applied.json"),
                   K3CAM_MQTT_CRED_CMD=f"cat {self.path('mqtt-ha.env')}",
                   K3CAM_BACKUP_POLL="0.01", K3CAM_BACKUP_GRACE="0.3")
        res = subprocess.run([sys.executable, APPLY, *args], capture_output=True, text=True, env=env, timeout=60)
        self.assertNotIn(TOKEN, res.stdout + res.stderr)
        self.assertNotIn(PASSWORD, res.stdout + res.stderr)
        return res

    def applied(self):
        with open(self.path("applied.json")) as f:
            return json.load(f)

    def test_apply_backup_is_first_write_then_mqtt_then_automations(self):
        fake = self.start()
        res = self.run_apply("--broker", "192.168.178.20:1883")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        w = fake.writes()
        self.assertEqual(w[0], BACKUP)
        self.assertEqual(w[1], ("POST", "/api/config/config_entries/flow"))
        self.assertIn(("POST", "/api/config/automation/config/k3cam_person_alert"), w)
        self.assertIn(("POST", "/api/config/automation/config/k3cam_export_done"), w)
        self.assertEqual(w[-1], ("POST", "/api/services/automation/reload"))
        self.assertEqual(fake.broker_input["broker"], "192.168.178.20")
        self.assertEqual(fake.broker_input["port"], 1883)
        self.assertEqual(fake.broker_input["username"], "ha")
        self.assertEqual(fake.broker_input["password"], PASSWORD)
        self.assertEqual(self.applied()["mqtt_entry_id"], "mqtt_new")

    def test_failed_backup_aborts_with_no_other_write(self):
        for mode in ("http_error", "silent_fail"):
            with self.subTest(mode=mode):
                fake = self.start(backup=mode)
                res = self.run_apply("--broker", "192.168.178.20:1883")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("ABORT", res.stdout)
                self.assertEqual(fake.writes(), [BACKUP])
                self.assertFalse(os.path.exists(self.path("applied.json")))
                fake.close()
                self.fake = None

    def test_backup_longer_than_grace_with_lagging_sensor_succeeds(self):
        fake = self.start(backup="slow", mqtt_entry=True)
        res = self.run_apply()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("backup: done", res.stdout)
        self.assertEqual(fake.writes()[0], BACKUP)
        self.assertIn(("POST", "/api/config/automation/config/k3cam_person_alert"), fake.writes())

    def test_busy_backup_manager_aborts_before_any_write(self):
        fake = self.start()
        fake.states["sensor.backup_backup_manager_state"]["state"] = "create_backup"
        res = self.run_apply("--broker", "192.168.178.20:1883")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(fake.writes(), [])

    def test_no_backup_flag_skips_backup(self):
        fake = self.start(mqtt_entry=True)
        res = self.run_apply("--no-backup")
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertNotIn(BACKUP, fake.writes())

    def test_dry_makes_zero_writes(self):
        fake = self.start()
        res = self.run_apply("--dry", "--broker", "192.168.178.20:1883")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(fake.writes(), [])
        self.assertIn("backup.create_automatic found", res.stdout)
        self.assertIn("dry run: no changes made", res.stdout)
        self.assertFalse(os.path.exists(self.path("applied.json")))

    def test_dry_remove_makes_zero_writes(self):
        fake = self.start(k3cam_automations=["k3cam_person_alert"])
        res = self.run_apply("--dry", "--remove", applied={"mqtt_entry_id": "mqtt_foreign"})
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertEqual(fake.writes(), [])

    def test_missing_lights_and_phones_are_skipped_and_listed(self):
        fake = self.start(mqtt_entry=True, missing=["light.main_desk_r", "mobile_app_s22u"])
        res = self.run_apply("--no-backup")
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn("skipped, not found in HA: light.main_desk_r, notify.mobile_app_s22u", res.stdout)
        v = fake.automations["k3cam_person_alert"]["variables"]
        self.assertNotIn("light.main_desk_r", v["lights"])
        self.assertNotIn("notify.mobile_app_s22u", v["phones"])
        self.assertIn("notify.mobile_app_s25_ultra_von_keno", v["phones"])

    def test_existing_mqtt_entry_is_left_alone(self):
        fake = self.start(foreign_mqtt=True)
        res = self.run_apply()
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertNotIn(("POST", "/api/config/config_entries/flow"), fake.writes())
        self.assertFalse(os.path.exists(self.path("applied.json")))

    def test_remove_deletes_only_k3cam_and_only_our_mqtt_entry(self):
        fake = self.start(k3cam_automations=["k3cam_person_alert", "k3cam_export_done"])
        fake.entries.append({"entry_id": "mqtt_ours", "domain": "mqtt", "title": "192.168.178.20"})
        res = self.run_apply("--remove", applied={"mqtt_entry_id": "mqtt_ours"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        w = fake.writes()
        self.assertEqual(w[0], BACKUP)
        deletes = sorted(p for m, p in w if m == "DELETE")
        self.assertEqual(deletes, ["/api/config/automation/config/k3cam_export_done",
                                   "/api/config/automation/config/k3cam_person_alert",
                                   "/api/config/config_entries/entry/mqtt_ours"])
        self.assertIn("other_automation", fake.automations)
        self.assertNotIn("mqtt_entry_id", self.applied())

    def test_remove_never_deletes_an_mqtt_entry_it_did_not_create(self):
        for applied in (None, {}, {"mqtt_entry_id": "gone"}):
            with self.subTest(applied=applied):
                fake = self.start(foreign_mqtt=True, k3cam_automations=["k3cam_person_alert"])
                res = self.run_apply("--remove", applied=applied)
                self.assertEqual(res.returncode, 0, res.stdout)
                self.assertNotIn("/api/config/config_entries/entry/mqtt_foreign", [p for _, p in fake.writes()])
                self.assertEqual([p for m, p in fake.writes() if m == "DELETE"],
                                 ["/api/config/automation/config/k3cam_person_alert"])
                fake.close()
                self.fake = None
                if os.path.exists(self.path("applied.json")):
                    os.remove(self.path("applied.json"))

    def test_token_never_printed_on_error_paths(self):
        # wrong token -> 401
        self.start()
        self.fake.token = "other"
        res = self.run_apply("--dry")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("401", res.stdout)
        self.fake.close()
        # automation POST fails with 500 after the backup
        self.start(mqtt_entry=True, fail_automation_post=True)
        res = self.run_apply()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("500", res.stdout)
        self.fake.close()
        self.fake = None
        # connection refused
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        res = self.run_apply("--dry", url=f"http://127.0.0.1:{port}")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR", res.stdout)


if __name__ == "__main__":
    unittest.main()
