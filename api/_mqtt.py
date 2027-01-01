"""The platform's one connection to the MQTT broker (EMQX), for name badges.

MQTT 5 over mutual TLS on EMQX's private listener, kept open for as long as the
API runs (api/index.py starts it). Only transport lives here; what the messages
mean is in index.py.

Settings: MQTT_PLATFORM_HOST, MQTT_PLATFORM_PORT (8884), MQTT_CA_FILE,
MQTT_CERT_FILE, MQTT_KEY_FILE. Without MQTT_CA_FILE only a broker on this very
machine is accepted, unencrypted — that is for tests.
"""
import json
import os
import queue
import threading
import time

ACK_TIMEOUT = 5          # seconds to wait for the broker's PUBACK
NO_SUBSCRIBERS = 0x10    # PUBACK: accepted, but nobody is subscribed right now
CLIENT_ID = "club-management-platform"
# The broker keeps badge replies for us this long while we are away (a deploy).
SESSION_EXPIRY = 3600


class Unavailable(Exception):
    """Not connected: nothing was sent."""


class AckTimeout(Exception):
    """Sent, but the broker did not confirm in time: it may or may not have it."""


def configured() -> bool:
    return bool(os.getenv("MQTT_PLATFORM_HOST"))


class Platform:
    def __init__(self, subscriptions, on_message, on_tick, tick=5.0):
        """
        on_message(topic, payload bytes) and on_tick() run one at a time on a
        thread of our own, never on the network thread: they use the database,
        and publish() waits for that network thread.
        """
        import paho.mqtt.client as mqtt
        from paho.mqtt.packettypes import PacketTypes
        from paho.mqtt.properties import Properties
        self._ok = mqtt.MQTT_ERR_SUCCESS
        self._subscriptions = [(t, mqtt.SubscribeOptions(qos=1)) for t in subscriptions]
        self._on_message, self._on_tick, self._tick = on_message, on_tick, tick
        self._inbox = queue.Queue()
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._cond = threading.Condition()
        self._acks, self._abandoned = {}, set()

        host = os.environ["MQTT_PLATFORM_HOST"]
        port = int(os.getenv("MQTT_PLATFORM_PORT") or 8884)
        c = self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=CLIENT_ID,
                                       protocol=mqtt.MQTTv5)
        ca = os.getenv("MQTT_CA_FILE")
        if ca:
            c.tls_set(ca_certs=ca, certfile=os.getenv("MQTT_CERT_FILE") or None,
                      keyfile=os.getenv("MQTT_KEY_FILE") or None)
        elif host not in ("127.0.0.1", "localhost"):
            raise ValueError("MQTT_CA_FILE is not set")
        c.reconnect_delay_set(1, 30)
        c.on_connect, c.on_disconnect = self._connected, self._disconnected
        c.on_subscribe, c.on_publish = self._subscribed, self._published
        c.on_message = lambda _c, _u, m: self._inbox.put((m.topic, m.payload))
        props = Properties(PacketTypes.CONNECT)
        props.SessionExpiryInterval = SESSION_EXPIRY
        c.connect_async(host, port, keepalive=30, clean_start=False, properties=props)
        self._worker = threading.Thread(target=self._work, name="mqtt-inbox", daemon=True)

    def start(self):
        self._worker.start()
        self._client.loop_start()

    def stop(self):
        self._stopping.set()
        self._ready.clear()
        self._client.disconnect()
        self._client.loop_stop()
        self._worker.join(ACK_TIMEOUT + 2)

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def wait_ready(self, timeout: float) -> bool:
        return self._ready.wait(timeout)

    # ---- network thread
    def _connected(self, client, _u, _flags, reason, _props):
        if reason.is_failure:
            print(f"[mqtt] broker refused the connection: {reason}")
        else:
            client.subscribe(self._subscriptions)

    def _subscribed(self, _c, _u, _mid, reasons, _props):
        # Ready only now, not at CONNACK: a badge's answer can no longer be
        # missed, and paho has first resent whatever was unconfirmed when the
        # last connection dropped, so an old retained message cannot land on
        # top of a new one.
        refused = [str(r) for r in reasons if r.is_failure]
        if refused:
            print(f"[mqtt] broker refused the subscriptions: {refused}")
        else:
            print("[mqtt] connected")
            self._ready.set()

    def _disconnected(self, _c, _u, _flags, reason, _props):
        self._ready.clear()
        if not self._stopping.is_set():
            print(f"[mqtt] disconnected: {reason}")

    def _published(self, _c, _u, mid, reason, _props):
        with self._cond:
            if mid in self._abandoned:
                self._abandoned.discard(mid)
            else:
                self._acks[mid] = reason.value
                self._cond.notify_all()

    # ---- callers
    def publish(self, topic: str, message=None, retain: bool = False) -> int:
        """Publish at QoS 1 and return the broker's reason code. None as message clears a retained one."""
        if not self.ready:
            raise Unavailable()
        payload = b"" if message is None else json.dumps(message, ensure_ascii=False).encode()
        # Not under our lock: paho calls _published while holding its own.
        info = self._client.publish(topic, payload, qos=1, retain=retain)
        deadline = time.monotonic() + ACK_TIMEOUT
        with self._cond:
            while info.mid not in self._acks:
                left = deadline - time.monotonic()
                if left <= 0:
                    self._abandoned.add(info.mid)
                    raise AckTimeout()
                self._cond.wait(left)
            return self._acks.pop(info.mid)

    # ---- our thread
    def _work(self):
        next_tick = 0.0
        while not self._stopping.is_set():
            try:
                topic, payload = self._inbox.get(timeout=min(0.5, self._tick))
            except queue.Empty:
                topic = None
            try:
                if topic is not None:
                    self._on_message(topic, payload)
                if time.monotonic() >= next_tick:
                    next_tick = time.monotonic() + self._tick
                    self._on_tick()
            except Exception as e:          # one bad message must not end the thread
                print(f"[mqtt] {topic or 'tick'}: {type(e).__name__}: {e}")
