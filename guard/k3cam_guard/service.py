"""MQTT side of k3cam-guard. paho-mqtt (2.x) is imported only in make_client(), so the
stdlib test suite runs on hosts without it."""
import json
import logging
import os
import queue
import signal
import threading
import time

from . import core
from .frigate import ExportError, Frigate

log = logging.getLogger("k3cam_guard")


class ConfigError(Exception):
    pass


def load_config(env):
    """Settings from the environment. Credentials are required and never logged."""
    user, password = env.get("MQTT_USER", ""), env.get("MQTT_PASSWORD", "")
    if not user or not password:
        raise ConfigError("MQTT_USER and MQTT_PASSWORD must be set")

    def number(name, default, cast):
        raw = env.get(name, "")
        if raw == "":
            return default
        try:
            value = cast(raw)
        except ValueError:
            raise ConfigError(f"{name} is not a number") from None
        if not value > 0:
            raise ConfigError(f"{name} must be positive")
        return value

    data_dir = env.get("K3CAM_DATA_DIR") or "/data"
    return {
        "mqtt_host": env.get("MQTT_HOST") or "mosquitto",
        "mqtt_port": number("MQTT_PORT", 1883, int),
        "mqtt_user": user,
        "mqtt_password": password,
        "frigate_url": env.get("FRIGATE_URL") or "http://frigate:5000",
        "state_path": os.path.join(data_dir, "state.json"),
        "export_root": os.path.join(data_dir, "exports"),
        "max_exports": number("K3CAM_MAX_EXPORTS", 50, int),
        "max_bytes": int(number("K3CAM_MAX_EXPORT_GB", 20, float) * 10**9),
    }


class Guard:
    """Callbacks run on paho's network thread and only do quick work; exports run in worker()."""

    def __init__(self, client, frigate, state_path, export_root, max_exports, max_bytes, clock=time.time):
        self.client = client
        self.frigate = frigate
        self.state_path = state_path
        self.export_root = export_root
        self.max_exports = max_exports
        self.max_bytes = max_bytes
        self.clock = clock
        self.state = core.load_state(state_path)
        self.dedup = core.Dedup()
        self.jobs = queue.Queue()
        self.stop = threading.Event()

    def publish(self, topic, payload, retain=False):
        if not isinstance(payload, (str, bytes)):
            payload = json.dumps(payload)
        return self.client.publish(topic, payload, qos=1, retain=retain)

    def announce(self):
        """Retained discovery and switch states (on connect and when HA comes online)."""
        for topic, config in core.discovery_messages():
            self.publish(topic, config, retain=True)
        for name in core.SWITCHES:
            self.publish(core.switch_state_topic(name), self.state[name], retain=True)

    # --- paho callbacks (CallbackAPIVersion.VERSION2) ---------------------------------

    def on_connect(self, client, userdata, flags, reason_code, properties):
        try:
            if reason_code.is_failure:
                log.error("MQTT connect refused: %s", reason_code)
                return
            topics = [core.INCIDENT_TOPIC, core.HA_STATUS_TOPIC] + [core.switch_set_topic(n) for n in core.SWITCHES]
            client.subscribe([(t, 1) for t in topics])
            self.publish(core.AVAILABILITY_TOPIC, "online", retain=True)
            self.announce()
            log.info("MQTT connected")
        except Exception:
            log.exception("on_connect failed")

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        try:
            log.warning("MQTT disconnected: %s", reason_code)
        except Exception:
            pass

    def on_message(self, client, userdata, msg):
        try:
            self.handle(msg.topic, msg.payload)
        except Exception:
            log.exception("handling %s failed", msg.topic)

    # --- message handling ---------------------------------------------------------------

    def handle(self, topic, payload):
        if topic == core.INCIDENT_TOPIC:
            self.on_incident(payload)
        elif topic == core.HA_STATUS_TOPIC:
            if payload == b"online":
                self.announce()
        else:
            name = core.switch_from_set_topic(topic)
            if name:
                self.on_switch(name, payload)

    def on_switch(self, name, payload):
        value = core.parse_switch_command(payload)
        if value is None:
            log.warning("ignored invalid %s command", name)
            return
        new = dict(self.state, **{name: value})
        try:
            core.save_state(self.state_path, new)
        except OSError as e:
            # Not persisted -> keep the old value, so a restart cannot silently flip it back.
            log.error("could not persist %s=%s (%s), keeping %s", name, value, e, self.state[name])
        else:
            self.state = new
            log.info("%s -> %s", name, value)
        self.publish(core.switch_state_topic(name), self.state[name], retain=True)

    def on_incident(self, payload):
        try:
            incident = core.parse_incident(payload)
        except core.InvalidIncident as e:
            log.warning("ignored invalid incident: %s", e)
            return
        if not self.dedup.first_time(incident["event_id"]):
            log.info("duplicate incident %s ignored", incident["event_id"])
            return
        log.info("incident %s queued", incident["event_id"])
        self.jobs.put(incident)

    # --- worker thread --------------------------------------------------------------------

    def worker(self):
        while not self.stop.is_set():
            try:
                incident = self.jobs.get(timeout=1)
            except queue.Empty:
                continue
            self.process(incident)

    def process(self, incident):
        delay = core.export_delay(incident["ts"], self.clock())
        if delay:
            log.info("export of %s in %.0f s", incident["event_id"], delay)
        if self.stop.wait(delay):
            return
        start, end = core.export_window(incident["ts"])
        dir_name = core.incident_dir_name(incident["ts"], incident["event_id"])
        try:
            path = self.frigate.export_to(incident["camera"], start, end, self.export_root, dir_name,
                                          name="k3cam " + incident["event_id"])
        except Exception as e:
            if not isinstance(e, ExportError):
                log.exception("export of %s crashed", incident["event_id"])
            log.error("export of %s failed: %s", incident["event_id"], e)
            self.status("error", None, event_id=incident["event_id"], error=str(e))
            return
        log.info("saved %s", path)
        self.prune()
        self.status("saved", path, event_id=incident["event_id"])   # last, so the sensor ends on "saved"

    def prune(self):
        try:
            names = core.plan_prune(core.scan_incidents(self.export_root), self.max_exports, self.max_bytes)
            for path in core.apply_prune(self.export_root, names):
                log.info("pruned %s", path)
                self.status("pruned", path)
        except OSError:
            log.exception("prune failed")

    def status(self, state, path, **extra):
        self.publish(core.STATUS_TOPIC, dict({"state": state, "path": path, "ts": self.clock()}, **extra))

    def shutdown(self):
        """Publish offline and disconnect; runs in its own thread, never in a signal handler
        (paho's locks are not re-entrant and the handler interrupts the network thread)."""
        self.stop.set()
        try:
            self.publish(core.AVAILABILITY_TOPIC, "offline", retain=True).wait_for_publish(timeout=5)
        except Exception as e:
            log.warning("could not publish offline: %s", e)
        try:
            self.client.disconnect()
        except Exception as e:
            log.warning("disconnect failed: %s", e)


def make_client(cfg):
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="k3cam-guard")
    client.username_pw_set(cfg["mqtt_user"], cfg["mqtt_password"])
    client.will_set(core.AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    return client


def main(env=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(os.environ if env is None else env)
    except ConfigError as e:
        log.error("%s", e)
        return 2
    os.makedirs(os.path.dirname(cfg["state_path"]), exist_ok=True)
    client = make_client(cfg)
    guard = Guard(client, Frigate(cfg["frigate_url"]), cfg["state_path"], cfg["export_root"],
                  cfg["max_exports"], cfg["max_bytes"])
    client.on_connect = guard.on_connect
    client.on_disconnect = guard.on_disconnect
    client.on_message = guard.on_message

    def on_signal(signum, frame):
        log.info("signal %d, shutting down", signum)
        threading.Thread(target=guard.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    threading.Thread(target=guard.worker, name="exports", daemon=True).start()
    log.info("k3cam-guard starting, broker %s:%d, frigate %s", cfg["mqtt_host"], cfg["mqtt_port"], cfg["frigate_url"])
    while not guard.stop.is_set():
        try:
            client.connect_async(cfg["mqtt_host"], cfg["mqtt_port"], keepalive=60)
            client.loop_forever(retry_first_connection=True)
        except Exception:
            log.exception("MQTT loop failed, retrying")
        guard.stop.wait(5)
    log.info("stopped")
    return 0
