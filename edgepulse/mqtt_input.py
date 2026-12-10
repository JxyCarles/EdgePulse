"""Observe normalized heartbeat messages from a connected MQTT broker."""

from collections import deque
from dataclasses import dataclass, field
import json
import logging
import re
import sqlite3
import ssl
from threading import Lock
from time import monotonic

from . import storage
from .catalog import FLEET, SCENARIOS
from .diagnosis import THRESHOLD, diagnose, new_run, timestamp


logger = logging.getLogger(__name__)
KNOWN_MESSAGES = {scenario.code: scenario.message for scenario in SCENARIOS.values()}
CODE = re.compile(r"[A-Z][A-Z0-9_]{1,39}")
EVENT_ID = re.compile(r"[a-f0-9]{32}")


def validate_prefix(prefix):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+){0,7}", prefix) or len(prefix) > 100:
        raise ValueError("MQTT 主题前缀应由 1 至 8 段字母数字、下划线或连字符组成")
    return prefix


def parse_heartbeat(payload):
    if len(payload) > 512:
        raise ValueError("Heartbeat is too large")
    body = json.loads(payload)
    if not isinstance(body, dict) or set(body) not in ({"event_id", "code"}, {"event_id", "code", "detail"}):
        raise ValueError("Heartbeat requires event_id and code")
    event_id, code = body["event_id"], body["code"]
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise ValueError("Invalid heartbeat event_id")
    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise ValueError("Invalid heartbeat code")
    detail = body.get("detail", "")
    if not isinstance(detail, str) or len(detail) > 160 or (detail and not detail.isprintable()):
        raise ValueError("Invalid heartbeat detail")
    return event_id, code, detail.strip()


@dataclass
class HeartbeatWindow:
    recent_ids: deque = field(default_factory=lambda: deque(maxlen=64))
    errors: deque = field(default_factory=lambda: deque(maxlen=THRESHOLD))
    good: int = 0
    last_at: str | None = None
    last_receive: float | None = None
    last_code: str | None = None


class MQTTWatch:
    def __init__(self, path, prefix, *, origin="", clock=monotonic, stale_after=20):
        self.path = path
        self.prefix = validate_prefix(prefix)
        self.namespace = origin + "|" + self.prefix
        self.clock = clock
        self.stale_after = stale_after
        saved = storage.open_mqtt_alerts(path)
        self.active = {node: saved[self.key(node)] for node in FLEET if self.key(node) in saved}
        self.windows = {node: HeartbeatWindow() for node in FLEET}
        self.connection = "connecting"
        self.last_disconnect_at = None
        self.ignored = 0
        self.lock = Lock()

    def key(self, node):
        return self.namespace + "|" + node

    def network_state(self, state):
        with self.lock:
            if self.connection == "subscribed" and state != "subscribed":
                self.last_disconnect_at = timestamp()
            self.connection = state
            if state != "subscribed":
                for item in self.windows.values():
                    item.errors.clear()
                    item.good = 0

    def ingest(self, topic, payload, *, retained=False):
        match = re.fullmatch(re.escape(self.prefix) + r"/(gateway-0[1-5])/heartbeat", topic)
        if not match or retained:
            return
        try:
            event_id, code, detail = parse_heartbeat(payload)
        except (ValueError, UnicodeError, RecursionError):
            with self.lock:
                self.ignored += 1
            return
        with self.lock:
            item = self.windows[match[1]]
            if event_id in item.recent_ids:
                return
            now = self.clock()
            if item.last_receive is not None and now - item.last_receive >= self.stale_after:
                item.errors.clear()
                item.good = 0
            item.recent_ids.append(event_id)
            item.last_at, item.last_receive, item.last_code = timestamp(), now, code
            try:
                self.update_window(match[1], item, code, detail)
            except sqlite3.Error:
                logger.exception("Could not update MQTT incident for %s", match[1])

    def update_window(self, node, item, code, detail):
        if code == "OK":
            item.errors.clear()
            item.good = min(item.good + 1, THRESHOLD)
            if item.good == THRESHOLD and node in self.active:
                storage.resolve_mqtt_alert(self.path, self.key(node), item.last_at)
                del self.active[node]
            return
        item.good = 0
        message = detail or KNOWN_MESSAGES.get(code, "收到未收录心跳故障码")
        item.errors.append((code, message, item.last_at))
        if len(item.errors) == THRESHOLD and node not in self.active:
            run = new_run("mqtt_observation", "mqtt-" + node)
            run["source"] = "mqtt"
            run["mqtt_prefix"] = self.prefix
            run["triage_version"] = 2
            context = {
                "source": "mqtt", "captured_at": timestamp(), "freshness_seconds": self.stale_after,
                "subscription": self.connection, "last_disconnect_at": self.last_disconnect_at,
                "nodes": [{"id": key, "state": self.node_state(key, window), "last_at": window.last_at}
                          for key, window in self.windows.items()],
            }

            def review(samples):
                return storage.review_knowledge(self.path, samples, context, node), context

            case = diagnose(
                "mqtt_observation", run["node"], run=run,
                raw_samples=list(item.errors),
                review=review,
            )
            self.active[node] = storage.record_mqtt_alert(self.path, self.key(node), case)

    def snapshot(self):
        with self.lock:
            nodes = []
            for node, item in self.windows.items():
                state = self.node_state(node, item)
                nodes.append({"id": node, "state": state, "last_at": item.last_at,
                              "last_code": item.last_code, "run_id": self.active.get(node)})
            return {"enabled": True, "state": self.connection, "prefix": self.prefix,
                    "ignored": self.ignored, "stale_after_seconds": self.stale_after, "nodes": nodes}

    def node_state(self, node, item):
        if self.connection != "subscribed":
            return "unavailable"
        if item.last_receive is None:
            return "unsampled"
        if self.clock() - item.last_receive >= self.stale_after:
            return "stale"
        if node in self.active:
            return "alert"
        return "healthy" if item.last_code == "OK" else "degraded"


class MQTTSubscriber:
    def __init__(self, watch, host, port, *, tls=False, ca="", username="", password=""):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as error:
            raise RuntimeError("MQTT 订阅需要安装 requirements-mqtt.txt") from error
        self.watch, self.host, self.port = watch, host, port
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        if username:
            self.client.username_pw_set(username, password)
        if tls:
            self.client.tls_set_context(ssl.create_default_context(cafile=ca or None))
        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_disconnect = self.on_disconnect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=15)

    def start(self):
        self.client.connect_async(self.host, self.port, keepalive=15)
        self.client.loop_start()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()

    def on_connect(self, client, _userdata, _flags, reason, _properties):
        if reason.is_failure:
            self.watch.network_state("unavailable")
            return
        result, _ = client.subscribe(self.watch.prefix + "/+/heartbeat", qos=1)
        self.watch.network_state("connecting" if result == 0 else "unavailable")

    def on_subscribe(self, _client, _userdata, _mid, reasons, _properties):
        self.watch.network_state("subscribed" if reasons and not any(reason.is_failure for reason in reasons)
                                 else "unavailable")

    def on_disconnect(self, _client, _userdata, _flags, _reason, _properties):
        self.watch.network_state("unavailable")

    def on_connect_fail(self, _client, _userdata):
        self.watch.network_state("unavailable")

    def on_message(self, _client, _userdata, message):
        self.watch.ingest(message.topic, message.payload, retained=message.retain)
