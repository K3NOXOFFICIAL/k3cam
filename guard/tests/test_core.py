import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from k3cam_guard import core  # noqa: E402


class NoPahoTest(unittest.TestCase):
    def test_core_imports_without_paho(self):
        self.assertNotIn("paho", sys.modules)


class IncidentTest(unittest.TestCase):
    def test_valid(self):
        inc = core.parse_incident(b'{"camera":"bedroom","event_id":"1731.5-ab","ts":1731150000.5,"reason":"person"}')
        self.assertEqual(inc, {"camera": "bedroom", "event_id": "1731.5-ab", "ts": 1731150000.5, "reason": "person"})

    def test_invalid(self):
        bad = [b"nope", b"[]", b"\xff",
               b'{"camera":"bedroom","ts":1}',
               b'{"camera":"bedroom","event_id":"../x","ts":1}',
               b'{"camera":"a/b","event_id":"e","ts":1}',
               b'{"camera":"bedroom","event_id":"e","ts":true}',
               b'{"camera":"bedroom","event_id":"e","ts":"1"}',
               b'{"camera":"bedroom","event_id":"e","ts":-5}']
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(core.InvalidIncident):
                core.parse_incident(payload)


class DedupTest(unittest.TestCase):
    def test_same_event_once(self):
        d = core.Dedup()
        self.assertTrue(d.first_time("ev1"))
        self.assertFalse(d.first_time("ev1"))
        self.assertTrue(d.first_time("ev2"))
        self.assertFalse(d.first_time("ev1"))

    def test_bounded(self):
        d = core.Dedup(maxlen=3)
        for k in "abcde":
            d.first_time(k)
        self.assertEqual(len(d), 3)
        self.assertTrue(d.first_time("a"))   # evicted, so new again
        self.assertFalse(d.first_time("e"))


class WindowTest(unittest.TestCase):
    def test_window(self):
        start, end = core.export_window(1731150000.9)
        self.assertEqual(start, 1731150000 - 180 * 60)
        self.assertEqual(end, 1731150000 + 10 * 60)
        self.assertEqual(end - start, 11400)

    def test_delay(self):
        self.assertEqual(core.export_delay(1000.0, 1000.0), 600 + core.EXPORT_MARGIN_S)
        self.assertEqual(core.export_delay(1000.0, 1000.0 + 700 + core.EXPORT_MARGIN_S), 0.0)

    def test_dir_name(self):
        self.assertEqual(core.incident_dir_name(0.5, "ev1"), "1970-01-01_000000_ev1")


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_missing_defaults_on(self):
        self.assertEqual(core.load_state(self.path), {"dry_run": "ON", "alerts_enabled": "ON"})

    def test_corrupt_defaults_on(self):
        for text in ["{not json", "[1,2]", '"OFF"', "", '{"dry_run":"off","alerts_enabled":0}', "{}"]:
            with self.subTest(text=text):
                self.write(text)
                self.assertEqual(core.load_state(self.path), {"dry_run": "ON", "alerts_enabled": "ON"})

    def test_partial_keeps_valid_key(self):
        self.write('{"dry_run":"OFF","alerts_enabled":"maybe"}')
        self.assertEqual(core.load_state(self.path), {"dry_run": "OFF", "alerts_enabled": "ON"})

    def test_roundtrip_atomic(self):
        core.save_state(self.path, {"dry_run": "OFF", "alerts_enabled": "ON"})
        self.assertEqual(core.load_state(self.path), {"dry_run": "OFF", "alerts_enabled": "ON"})
        self.assertEqual(os.listdir(self.tmp.name), ["state.json"])

    def test_switch_command(self):
        self.assertEqual(core.parse_switch_command(b"ON"), "ON")
        self.assertEqual(core.parse_switch_command(b" OFF\n"), "OFF")
        for bad in (b"off", b"0", b"", b"\xff"):
            self.assertIsNone(core.parse_switch_command(bad))
        self.assertEqual(core.switch_from_set_topic("k3cam/switch/dry_run/set"), "dry_run")
        self.assertIsNone(core.switch_from_set_topic("k3cam/switch/dry_run/state"))


class DiscoveryTest(unittest.TestCase):
    def test_entities(self):
        msgs = dict(core.discovery_messages())
        expected = {
            "homeassistant/switch/k3cam/dry_run/config": "switch.k3cam_dry_run",
            "homeassistant/switch/k3cam/alerts_enabled/config": "switch.k3cam_alerts_enabled",
            "homeassistant/sensor/k3cam/bedroom_person_count/config": "sensor.k3cam_bedroom_person_count",
            "homeassistant/camera/k3cam/last_snapshot/config": "camera.k3cam_last_snapshot",
            "homeassistant/sensor/k3cam/last_export/config": "sensor.k3cam_last_export",
        }
        self.assertEqual(set(msgs), set(expected))
        for topic, entity_id in expected.items():
            self.assertEqual(msgs[topic]["default_entity_id"], entity_id)
            self.assertNotIn("object_id", msgs[topic])
            json.dumps(msgs[topic])
        for name in ("dry_run", "alerts_enabled"):
            cfg = msgs[f"homeassistant/switch/k3cam/{name}/config"]
            self.assertEqual(cfg["command_topic"], f"k3cam/switch/{name}/set")
            self.assertEqual(cfg["state_topic"], f"k3cam/switch/{name}/state")
            self.assertEqual(cfg["availability_topic"], "k3cam/guard/availability")
        self.assertEqual(msgs["homeassistant/sensor/k3cam/bedroom_person_count/config"]["state_topic"], "frigate/bedroom/person")
        self.assertEqual(msgs["homeassistant/camera/k3cam/last_snapshot/config"]["topic"], "frigate/bedroom/person/snapshot")
        self.assertEqual(msgs["homeassistant/sensor/k3cam/last_export/config"]["state_topic"], "k3cam/export/status")
        self.assertEqual(len({m["unique_id"] for m in msgs.values()}), 5)


class RetentionTest(unittest.TestCase):
    E = [("2026-11-01_000000_a", 5), ("2026-11-03_000000_c", 5), ("2026-11-02_000000_b", 5), ("2026-11-04_000000_d", 5)]

    def test_count_prunes_oldest_first(self):
        self.assertEqual(core.plan_prune(self.E, 2, 10**9), ["2026-11-01_000000_a", "2026-11-02_000000_b"])

    def test_size_cap(self):
        self.assertEqual(core.plan_prune(self.E, 100, 12), ["2026-11-01_000000_a", "2026-11-02_000000_b"])
        self.assertEqual(core.plan_prune(self.E, 100, 20), [])

    def test_newest_always_kept(self):
        self.assertEqual(core.plan_prune([("2026-11-01_000000_a", 50)], 5, 10), [])

    def test_scan_and_apply(self):
        with tempfile.TemporaryDirectory() as root:
            for name, size in self.E:
                os.mkdir(os.path.join(root, name))
                with open(os.path.join(root, name, "clip.mp4"), "wb") as f:
                    f.write(b"x" * size)
            os.mkdir(os.path.join(root, "not-an-incident"))
            entries = core.scan_incidents(root)
            self.assertEqual(sorted(entries), sorted(self.E))
            deleted = core.apply_prune(root, core.plan_prune(entries, 3, 10**9))
            self.assertEqual(deleted, [os.path.join(root, "2026-11-01_000000_a")])
            self.assertEqual(sorted(os.listdir(root)), ["2026-11-02_000000_b", "2026-11-03_000000_c",
                                                        "2026-11-04_000000_d", "not-an-incident"])


if __name__ == "__main__":
    unittest.main()
