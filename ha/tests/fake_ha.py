"""Minimal fake Home Assistant REST API on http.server for apply.py tests."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LIGHTS = ["light.main_main", "light.main_desk_l", "light.main_desk_r", "light.main_bed_light"]


class FakeHA:
    def __init__(self, token, backup="ok", mqtt_entry=False, k3cam_automations=(), foreign_mqtt=False,
                 fail_automation_post=False, missing=()):
        self.token = token
        self.backup = backup  # ok | http_error | silent_fail | slow
        self.backup_sleep, self.backup_lag = 0.6, 0
        self.fail_automation_post = fail_automation_post
        self.log = []  # (method, path, body)
        self.flows = {}
        self.broker_input = None
        self.entries = [{"entry_id": "tp1", "domain": "tplink", "title": "Tapo C100 C100"}]
        if mqtt_entry or foreign_mqtt:
            self.entries.append({"entry_id": "mqtt_foreign", "domain": "mqtt", "title": "core-mosquitto"})
        self.automations = {aid: {"id": aid} for aid in k3cam_automations}
        self.automations["other_automation"] = {"id": "other_automation"}
        self.states = {e: {"entity_id": e, "state": "on", "attributes": {}} for e in LIGHTS if e not in missing}
        self.states["zone.home"] = {"entity_id": "zone.home", "state": "1", "attributes": {}}
        self.states["sensor.backup_backup_manager_state"] = {"entity_id": "x", "state": "idle", "attributes": {}}
        self.states["sensor.backup_last_successful_automatic_backup"] = {
            "entity_id": "x", "state": "2026-11-09T02:49:58+00:00", "attributes": {}}
        self.notify = {"mobile_app_s25_ultra_von_keno", "mobile_app_iphone_12_von_keno", "mobile_app_s22u",
                       "mobile_app_iphone_von_hanna"} - set(missing)
        self._sync_automation_states()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def writes(self):
        return [(m, p) for m, p, _ in self.log if m != "GET"]

    def _sync_automation_states(self):
        for k in [k for k in self.states if k.startswith("automation.")]:
            del self.states[k]
        for aid in self.automations:
            self.states["automation." + aid] = {"entity_id": "automation." + aid, "state": "on",
                                                "attributes": {"id": aid}}

    def _route(self, method, path, body):
        if method == "GET" and path == "/api/services":
            return 200, [{"domain": "backup", "services": {"create_automatic": {}}},
                         {"domain": "notify", "services": {n: {} for n in self.notify}},
                         {"domain": "automation", "services": {"reload": {}, "trigger": {}}},
                         {"domain": "persistent_notification", "services": {"create": {}}}]
        if method == "GET" and path == "/api/states":
            return 200, list(self.states.values())
        if method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/"):]
            if eid == "sensor.backup_last_successful_automatic_backup" and self.backup_lag:
                self.backup_lag -= 1
                if not self.backup_lag:
                    self.states[eid]["state"] = "2026-11-09T12:00:00+00:00"
                    return 200, {"entity_id": eid, "state": "2026-11-09T02:49:58+00:00"}
            s = self.states.get(eid)
            return (200, s) if s else (404, {"message": "Entity not found."})
        if method == "GET" and path == "/api/config/config_entries/entry":
            return 200, self.entries
        if method == "POST" and path == "/api/services/backup/create_automatic":
            if self.backup == "http_error":
                return 500, {"message": "Backup failed: disk full"}
            if self.backup == "ok":
                self.states["sensor.backup_last_successful_automatic_backup"]["state"] = "2026-11-09T12:00:00+00:00"
            if self.backup == "slow":  # blocks longer than the grace, sensor lags one more read
                time.sleep(self.backup_sleep)
                self.backup_lag = 2
            return 200, []
        if method == "POST" and path == "/api/services/automation/reload":
            self._sync_automation_states()
            return 200, []
        if method == "POST" and path == "/api/config/config_entries/flow":
            self.flows["f1"] = "user"
            return 200, {"type": "menu", "flow_id": "f1", "step_id": "user", "menu_options": ["addon", "broker"]}
        if path.startswith("/api/config/config_entries/flow/"):
            fid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                self.flows.pop(fid, None)
                return 200, {}
            if body.get("next_step_id") == "broker":
                self.flows[fid] = "broker"
                return 200, {"type": "form", "flow_id": fid, "step_id": "broker", "errors": {}}
            if self.flows.get(fid) == "broker":
                self.broker_input = body
                self.entries.append({"entry_id": "mqtt_new", "domain": "mqtt", "title": body["broker"]})
                return 200, {"type": "create_entry", "flow_id": fid, "result": {"entry_id": "mqtt_new"}}
            return 400, {"message": "bad flow"}
        if path.startswith("/api/config/config_entries/entry/") and method == "DELETE":
            eid = path.rsplit("/", 1)[1]
            self.entries = [e for e in self.entries if e["entry_id"] != eid]
            return 200, {"require_restart": False}
        if path.startswith("/api/config/automation/config/"):
            aid = path.rsplit("/", 1)[1]
            if method == "POST":
                if self.fail_automation_post:
                    return 500, {"message": "boom"}
                self.automations[aid] = body
                return 200, {"result": "ok"}
            if method == "DELETE":
                self.automations.pop(aid, None)
                return 200, {"result": "ok"}
        return 404, {"message": "not found"}

    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                body = json.loads(raw) if raw else {}
                fake.log.append((self.command, self.path, body))
                if self.headers.get("Authorization") != "Bearer " + fake.token:
                    status, out = 401, {"message": "401: Unauthorized"}
                else:
                    status, out = fake._route(self.command, self.path, body)
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _do

        return H
