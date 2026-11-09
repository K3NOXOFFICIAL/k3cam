"""Structural checks on ha/automations/k3cam_*.json (HA cannot be run here)."""
import json
import os
import unittest

DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "automations")
DRY_GUARD = "{{ states('switch.k3cam_dry_run') == 'off' }}"


def load(name):
    with open(os.path.join(DIR, name + ".json")) as f:
        return json.load(f)


def walk(node):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def publishes(seq):
    return [a for a in seq if a.get("action") == "mqtt.publish" and a["data"]["topic"] == "k3cam/incident"]


class AutomationFiles(unittest.TestCase):
    def test_every_file_and_id_is_k3cam_prefixed(self):
        names = [n for n in os.listdir(DIR) if n.endswith(".json")]
        self.assertEqual(sorted(names), ["k3cam_export_done.json", "k3cam_person_alert.json"])
        for n in names:
            self.assertEqual(load(n[:-5])["id"], n[:-5])


class PersonAlert(unittest.TestCase):
    def setUp(self):
        self.a = load("k3cam_person_alert")

    def test_trigger_is_frigate_new_person_bedroom(self):
        (t,) = self.a["triggers"]
        self.assertEqual((t["trigger"], t["topic"], t["payload"]), ("mqtt", "frigate/events", "new|person|bedroom"))
        self.assertEqual(t["value_template"],
                         "{{ value_json.type }}|{{ value_json.after.label }}|{{ value_json.after.camera }}")

    def test_dry_run_is_never_a_condition(self):
        self.assertNotIn("dry_run", json.dumps(self.a["conditions"]))
        self.assertNotIn("dry_run", json.dumps(self.a["triggers"]))

    def test_dry_run_is_a_choose_inside_actions_guarded_by_exactly_off(self):
        chooses = [n for n in walk(self.a["actions"]) if isinstance(n, dict) and "choose" in n]
        self.assertEqual(len(chooses), 1)
        (option,) = chooses[0]["choose"]
        self.assertEqual(option["conditions"], [{"condition": "template", "value_template": DRY_GUARD}])
        # the only reference to the dry-run switch anywhere is that guard
        logic = [self.a["variables"], self.a["triggers"], self.a["conditions"], self.a["actions"]]
        refs = [n for n in walk(logic) if isinstance(n, str) and "k3cam_dry_run" in n and n != "k3cam_dry_run_person"]
        self.assertEqual(refs, [DRY_GUARD])

    def test_real_branch_notifies_lights_and_publishes(self):
        seq = self.a["actions"][1]["choose"][0]["sequence"]
        rep = seq[0]["repeat"]
        self.assertEqual(rep["for_each"], "{{ phones }}")
        self.assertEqual(rep["sequence"][0]["action"], "{{ repeat.item }}")
        self.assertEqual(rep["sequence"][0]["data"]["data"]["image"], "/api/camera_proxy/camera.k3cam_last_snapshot")
        self.assertEqual(seq[1]["action"], "light.turn_on")
        self.assertEqual(seq[1]["target"]["entity_id"], "{{ lights }}")
        self.assertEqual(len(publishes(seq)), 1)

    def test_default_branch_is_dry_run_notification_and_publish(self):
        default = self.a["actions"][1]["default"]
        self.assertEqual(default[0]["action"], "persistent_notification.create")
        self.assertEqual(default[0]["data"]["message"], "[DRY-RUN] person at bedroom")
        self.assertEqual(len(publishes(default)), 1)
        self.assertFalse(any(a.get("action", "").startswith(("notify.", "light.")) for a in walk(default)
                             if isinstance(a, dict) and isinstance(a.get("action"), str)))

    def test_incident_payload_fields_and_manual_trigger_defaults(self):
        inc = self.a["actions"][0]["variables"]["incident"]
        self.assertEqual(sorted(inc), ["camera", "event_id", "reason", "ts"])
        self.assertEqual(inc["reason"], "person")
        for k in ("camera", "event_id", "ts"):
            self.assertIn("trigger.payload_json | default({})", inc[k])
        self.assertIn("'bedroom'", inc["camera"])
        self.assertIn("'manual-'", inc["event_id"])
        for n in walk(self.a):
            if isinstance(n, str) and "trigger.payload_json" in n:
                self.assertIn("trigger.payload_json | default({})", n)
        for p in publishes(self.a["actions"][1]["choose"][0]["sequence"]) + publishes(self.a["actions"][1]["default"]):
            self.assertEqual(p["data"]["payload"], "{{ incident | to_json }}")

    def test_presence_condition_zone_home_below_1_for_5_min(self):
        c = self.a["conditions"]
        self.assertIn({"condition": "numeric_state", "entity_id": "zone.home", "below": 1}, c)
        self.assertIn({"condition": "template",
                       "value_template": "{{ now() - states.zone.home.last_changed >= timedelta(minutes=5) }}"}, c)
        # numeric_state conditions have no 'for' option in HA 2026.11 (schema rejects it)
        self.assertFalse(any("for" in x for x in c if x["condition"] == "numeric_state"))

    def test_alerts_enabled_and_cooldown_conditions(self):
        c = self.a["conditions"]
        self.assertIn({"condition": "state", "entity_id": "switch.k3cam_alerts_enabled", "state": "on"}, c)
        cool = [x for x in c if "last_triggered" in x.get("value_template", "")]
        self.assertEqual(len(cool), 1)
        self.assertIn("timedelta(minutes=5)", cool[0]["value_template"])

    def test_variables_lights_and_keno_phones_only(self):
        v = self.a["variables"]
        self.assertEqual(v["lights"], ["light.main_main", "light.main_desk_l", "light.main_desk_r",
                                       "light.main_bed_light"])
        self.assertTrue(v["phones"])
        for p in v["phones"]:
            self.assertTrue(p.startswith("notify.mobile_app_"))
            self.assertNotIn("hanna", p)
            self.assertNotIn("nils", p)


class ExportDone(unittest.TestCase):
    def test_saved_and_error_trigger_a_persistent_notification(self):
        a = load("k3cam_export_done")
        self.assertEqual(sorted(t["payload"] for t in a["triggers"]), ["error", "saved"])
        self.assertTrue(all(t["topic"] == "k3cam/export/status" for t in a["triggers"]))
        self.assertEqual([x["action"] for x in a["actions"]], ["persistent_notification.create"])
        for n in walk(a):
            if isinstance(n, str) and "trigger.payload_json" in n:
                self.assertIn("trigger.payload_json | default({})", n)


if __name__ == "__main__":
    unittest.main()
