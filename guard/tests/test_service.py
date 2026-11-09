import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from k3cam_guard import core  # noqa: E402
from k3cam_guard.frigate import ExportError  # noqa: E402
from k3cam_guard.service import ConfigError, Guard, load_config, main  # noqa: E402

NOW = 1_762_700_000.0


class Info:
    def wait_for_publish(self, timeout=None):
        pass


class FakeClient:
    def __init__(self):
        self.published = []      # (topic, payload, qos, retain)
        self.subscribed = []
        self.disconnected = False
        self.fail = False

    def publish(self, topic, payload, qos=0, retain=False):
        if self.fail:
            raise RuntimeError("broker gone")
        self.published.append((topic, payload, qos, retain))
        return Info()

    def subscribe(self, topics):
        self.subscribed.extend(topics)

    def disconnect(self):
        self.disconnected = True


class FakeFrigate:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result, self.error = result, error

    def export_to(self, camera, start, end, root, dir_name, name=None):
        self.calls.append((camera, start, end, root, dir_name, name))
        if self.error:
            raise self.error
        dest = os.path.join(root, dir_name)
        os.makedirs(dest)
        path = os.path.join(dest, "clip.mp4")
        with open(path, "wb") as f:
            f.write(self.result or b"clip")
        return path


class Reason:
    def __init__(self, failure=False):
        self.is_failure = failure


class Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload


class FakeStop:
    def __init__(self):
        self.waits = []

    def wait(self, delay):
        self.waits.append(delay)
        return False

    def is_set(self):
        return False

    def set(self):
        pass


def incident(event_id="ev1", ts=NOW - 700):
    return json.dumps({"camera": "bedroom", "event_id": event_id, "ts": ts, "reason": "person"}).encode()


class GuardTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.root = os.path.join(self.tmp.name, "exports")
        self.client = FakeClient()
        self.frigate = FakeFrigate()
        self.guard = self.make_guard()

    def make_guard(self, max_exports=50, max_bytes=20 * 10**9):
        return Guard(self.client, self.frigate, self.state_path, self.root, max_exports, max_bytes, clock=lambda: NOW)

    def send(self, topic, payload):
        self.guard.on_message(self.client, None, Msg(topic, payload))

    def topics(self):
        return [p[0] for p in self.client.published]

    def statuses(self):
        return [(json.loads(p), r) for t, p, _, r in self.client.published if t == core.STATUS_TOPIC]


class ConnectTest(GuardTestBase):
    def test_connect_subscribes_and_announces(self):
        self.guard.on_connect(self.client, None, {}, Reason(), None)
        self.assertEqual(sorted(t for t, _ in self.client.subscribed), sorted([
            "k3cam/incident", "homeassistant/status", "k3cam/switch/dry_run/set", "k3cam/switch/alerts_enabled/set"]))
        pubs = self.client.published
        self.assertEqual(pubs[0], ("k3cam/guard/availability", "online", 1, True))
        discovery = [p for p in pubs if p[0].startswith("homeassistant/")]
        self.assertEqual(len(discovery), 5)
        self.assertTrue(all(retain for _, _, _, retain in discovery))
        self.assertIn(("k3cam/switch/dry_run/state", "ON", 1, True), pubs)
        self.assertIn(("k3cam/switch/alerts_enabled/state", "ON", 1, True), pubs)

    def test_refused_connect_does_nothing(self):
        self.guard.on_connect(self.client, None, {}, Reason(failure=True), None)
        self.assertEqual((self.client.subscribed, self.client.published), ([], []))

    def test_persisted_state_is_announced(self):
        core.save_state(self.state_path, {"dry_run": "OFF", "alerts_enabled": "ON"})
        self.make_guard().on_connect(self.client, None, {}, Reason(), None)
        self.assertIn(("k3cam/switch/dry_run/state", "OFF", 1, True), self.client.published)

    def test_ha_online_republishes_discovery_and_states(self):
        self.send("homeassistant/status", b"online")
        self.assertEqual(len([t for t in self.topics() if t.endswith("/config")]), 5)
        self.assertIn("k3cam/switch/dry_run/state", self.topics())
        self.client.published.clear()
        self.send("homeassistant/status", b"offline")
        self.assertEqual(self.client.published, [])

    def test_callbacks_swallow_errors(self):
        self.client.fail = True
        self.guard.on_connect(self.client, None, {}, Reason(), None)
        self.send("homeassistant/status", b"online")
        self.send("k3cam/switch/dry_run/set", b"OFF")


class SwitchTest(GuardTestBase):
    def test_off_is_persisted_and_published_retained(self):
        self.send("k3cam/switch/dry_run/set", b"OFF")
        self.assertEqual(self.client.published, [("k3cam/switch/dry_run/state", "OFF", 1, True)])
        self.assertEqual(core.load_state(self.state_path), {"dry_run": "OFF", "alerts_enabled": "ON"})
        self.assertEqual(self.make_guard().state["dry_run"], "OFF")
        self.send("k3cam/switch/dry_run/set", b"ON")
        self.assertEqual(core.load_state(self.state_path)["dry_run"], "ON")

    def test_garbage_is_ignored(self):
        for payload in (b"off", b"on", b"1", b"true", b"ONN", b"", b"\xff", b'{"state":"OFF"}'):
            self.send("k3cam/switch/dry_run/set", payload)
        self.assertEqual(self.client.published, [])
        self.assertFalse(os.path.exists(self.state_path))
        self.assertEqual(self.guard.state["dry_run"], "ON")

    def test_unpersistable_change_keeps_old_value(self):
        self.guard.state_path = os.path.join(self.tmp.name, "missing-dir", "state.json")
        self.send("k3cam/switch/dry_run/set", b"OFF")
        self.assertEqual(self.guard.state["dry_run"], "ON")
        self.assertEqual(self.client.published, [("k3cam/switch/dry_run/state", "ON", 1, True)])


class IncidentTest(GuardTestBase):
    def test_incident_is_queued_once_and_not_exported_on_network_thread(self):
        self.send("k3cam/incident", incident("ev1", ts=NOW))
        self.send("k3cam/incident", incident("ev1", ts=NOW))
        self.send("k3cam/incident", b"garbage")
        self.send("k3cam/incident", incident("../x"))
        self.assertEqual(self.guard.jobs.qsize(), 1)
        self.assertEqual(self.frigate.calls, [])

    def test_waits_for_window_end_before_export(self):
        self.guard.stop = FakeStop()
        self.guard.process(core.parse_incident(incident("ev1", ts=NOW)))
        self.assertEqual(self.guard.stop.waits, [660.0])
        self.guard.process(core.parse_incident(incident("ev2", ts=NOW - 700)))
        self.assertEqual(self.guard.stop.waits, [660.0, 0.0])

    def test_stop_during_delay_skips_export(self):
        self.guard.stop.set()
        self.guard.process(core.parse_incident(incident("ev1", ts=NOW)))
        self.assertEqual(self.frigate.calls, [])

    def test_saved_status_not_retained(self):
        ts = NOW - 700
        self.guard.process(core.parse_incident(incident("ev1", ts=ts)))
        name = core.incident_dir_name(ts, "ev1")
        start, end = core.export_window(ts)
        self.assertEqual(self.frigate.calls, [("bedroom", start, end, self.root, name, "k3cam ev1")])
        self.assertEqual(self.statuses(), [({"state": "saved", "path": os.path.join(self.root, name, "clip.mp4"),
                                             "ts": NOW, "event_id": "ev1"}, False)])

    def test_error_status(self):
        self.frigate.error = ExportError("no recordings in range")
        self.guard.process(core.parse_incident(incident()))
        (status, retain), = self.statuses()
        self.assertEqual((status["state"], status["path"], status["error"], retain),
                         ("error", None, "no recordings in range", False))

    def test_unexpected_crash_is_an_error_status(self):
        self.frigate.error = KeyError("boom")
        with self.assertLogs("k3cam_guard", "ERROR"):
            self.guard.process(core.parse_incident(incident()))
        self.assertEqual(self.statuses()[0][0]["state"], "error")

    def test_prune_runs_after_save_and_saved_is_last(self):
        self.guard = self.make_guard(max_exports=2)
        old = ["2025-01-01_000000_a", "2025-01-02_000000_b"]
        for name in old:
            os.makedirs(os.path.join(self.root, name))
        self.guard.process(core.parse_incident(incident("ev1")))
        states = [s["state"] for s, _ in self.statuses()]
        self.assertEqual(states, ["pruned", "saved"])
        self.assertEqual(self.statuses()[0][0]["path"], os.path.join(self.root, old[0]))
        self.assertEqual(sorted(os.listdir(self.root)), [old[1], core.incident_dir_name(NOW - 700, "ev1")])

    def test_worker_thread_processes_queue_and_stops(self):
        thread = threading.Thread(target=self.guard.worker)
        thread.start()
        self.send("k3cam/incident", incident("ev1"))
        deadline = time.monotonic() + 5
        while not self.statuses() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.guard.stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.statuses()[0][0]["state"], "saved")


class ShutdownTest(GuardTestBase):
    def test_shutdown_publishes_offline_and_disconnects(self):
        self.guard.shutdown()
        self.assertTrue(self.guard.stop.is_set())
        self.assertEqual(self.client.published, [("k3cam/guard/availability", "offline", 1, True)])
        self.assertTrue(self.client.disconnected)

    def test_shutdown_survives_dead_broker(self):
        self.client.fail = True
        self.guard.shutdown()
        self.assertTrue(self.client.disconnected)


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = load_config({"MQTT_USER": "guard", "MQTT_PASSWORD": "pw"})
        self.assertEqual((cfg["mqtt_host"], cfg["mqtt_port"], cfg["frigate_url"]),
                         ("mosquitto", 1883, "http://frigate:5000"))
        self.assertEqual((cfg["state_path"], cfg["export_root"]), ("/data/state.json", "/data/exports"))
        self.assertEqual((cfg["max_exports"], cfg["max_bytes"]), (50, 20 * 10**9))

    def test_overrides(self):
        cfg = load_config({"MQTT_USER": "u", "MQTT_PASSWORD": "p", "K3CAM_MAX_EXPORTS": "3", "K3CAM_MAX_EXPORT_GB": "0.5"})
        self.assertEqual((cfg["max_exports"], cfg["max_bytes"]), (3, 500_000_000))
        for bad in ({"K3CAM_MAX_EXPORTS": "x"}, {"K3CAM_MAX_EXPORTS": "0"}, {"K3CAM_MAX_EXPORT_GB": "nan"}):
            with self.assertRaises(ConfigError):
                load_config(dict({"MQTT_USER": "u", "MQTT_PASSWORD": "p"}, **bad))

    def test_missing_credentials_exit_nonzero_without_leaking(self):
        for env in ({}, {"MQTT_USER": "guard"}, {"MQTT_PASSWORD": "s3cr3t-pw"}, {"MQTT_USER": "", "MQTT_PASSWORD": "s3cr3t-pw"}):
            with self.assertLogs("k3cam_guard", logging.ERROR) as logs:
                self.assertEqual(main(env), 2)
            self.assertNotIn("s3cr3t-pw", "\n".join(logs.output))
        self.assertNotIn("paho", sys.modules)


if __name__ == "__main__":
    unittest.main()
