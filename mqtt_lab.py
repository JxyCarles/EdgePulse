"""Publish a short heartbeat sequence to the local MQTT lab broker."""

import argparse
import json
from threading import Event
from time import sleep
from uuid import uuid4

from edgepulse.catalog import FLEET, SCENARIOS
from edgepulse.mqtt_input import CODE, validate_prefix


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", choices=FLEET, default="gateway-01")
    parser.add_argument("--code", default=SCENARIOS["mqtt_timeout"].code)
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--port", type=int, default=18883)
    parser.add_argument("--prefix", default="edgepulse/lab")
    args = parser.parse_args()
    if not 1 <= args.count <= 10 or not 1 <= args.port <= 65535 or not CODE.fullmatch(args.code):
        parser.error("Use a valid port, a normalized fault code and 1–10 heartbeats")
    try:
        prefix = validate_prefix(args.prefix)
        import paho.mqtt.client as mqtt
    except (ValueError, ImportError) as error:
        parser.error(f"{error} · MQTT requires requirements-mqtt.txt")
    connected = Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)

    def on_connect(_client, _userdata, _flags, reason, _properties):
        if not reason.is_failure:
            connected.set()

    client.on_connect = on_connect
    topic = f"{prefix}/{args.node}/heartbeat"
    client.connect("127.0.0.1", args.port, keepalive=15)
    client.loop_start()
    try:
        if not connected.wait(4):
            raise TimeoutError("The local MQTT broker did not accept the lab publisher")
        for _ in range(args.count):
            payload = json.dumps({"event_id": uuid4().hex, "code": args.code})
            receipt = client.publish(topic, payload, qos=1, retain=False)
            receipt.wait_for_publish(timeout=4)
            if not receipt.is_published():
                raise TimeoutError("MQTT publish was not acknowledged")
            sleep(0.15)
    finally:
        client.disconnect()
        client.loop_stop()
    print(f"Published {args.count} {args.code} messages on {topic}")


if __name__ == "__main__":
    main()
