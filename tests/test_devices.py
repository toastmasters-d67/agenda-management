"""MQTT badges end to end: the API, a broker with EMQX's rules, and a fake badge.

The broker is tests/mqtt_broker.py, the badge a real MQTT client that logs in
with the JWT the API gave it. Needs a throwaway database (see conftest.py).
"""
import hashlib
import hmac
import json
import os
import queue
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                                reason="TEST_DATABASE_URL not set")

KEY = "0123456789abcdef" * 4
COMPONENTS = {"mcu": {"model": "ESP32-C3", "board": "SuperMini", "siliconRevision": "v0.4", "flashSizeMB": 4},
              "battery": {"chemistry": "LiPo", "capacityMah": 500},
              "charger": {"model": "TP4056"},
              "display": {"controller": "ST7789V", "resolution": "320x240", "interface": "SPI"}}


def until(check, timeout=8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError("did not happen in time")


class FakeEmqxApi:
    """The answers EMQX 5's admin API gives to the calls api/_emqx.py makes."""

    def __init__(self):
        self.banned, self.clients, self.down = set(), {}, False

    def handle(self, method, path, query, body):
        if self.down:
            return 503, {}
        if path == "/api/v5/banned":
            if body["who"] in self.banned:
                return 400, {"code": "ALREADY_EXISTS"}
            self.banned.add(body["who"])
            return 200, {}
        if path.startswith("/api/v5/banned/username/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.banned:
                return 404, {}
            self.banned.remove(name)
            return 204, None
        if path == "/api/v5/clients":
            return 200, {"data": [{"clientid": c} for c, u in self.clients.items()
                                  if u == query["username"][0]]}
        if path.startswith("/api/v5/clients/") and method == "DELETE":
            return (204, None) if self.clients.pop(path.rsplit("/", 1)[1], None) else (404, {})
        return 500, {"unexpected": [method, path]}


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    from mqtt_broker import make_keys
    return make_keys(tmp_path_factory.mktemp("keys"))


@pytest.fixture()
def emqx_api(monkeypatch):
    fake = FakeEmqxApi()

    class Handler(BaseHTTPRequestHandler):
        def _go(self):
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            u = urlsplit(self.path)
            status, out = fake.handle(self.command, unquote(u.path), parse_qs(u.query),
                                      json.loads(raw) if raw else None)
            self.send_response(status)
            data = b"" if out is None else json.dumps(out).encode()
            if status != 204:
                self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = do_PUT = do_DELETE = _go

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    for k, v in {"EMQX_API_URL": f"http://127.0.0.1:{srv.server_port}", "EMQX_API_KEY": "k",
                 "EMQX_API_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    yield fake
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def env(emqx_api, keys, monkeypatch):
    import api._mqtt as mq
    import api.index as index
    from fastapi.testclient import TestClient
    from mqtt_broker import Broker
    broker = Broker(keys)
    for k, v in {"DEVICE_BOOTSTRAP_KEY": KEY, "DEVICE_JWT_PRIVATE_KEY_FILE": str(keys / "jwt.pem"),
                 "MQTT_BROKER_HOST": "mqtt.test", "MQTT_BROKER_PORT": "8883",
                 "MQTT_PLATFORM_HOST": "127.0.0.1", "MQTT_PLATFORM_PORT": str(broker.platform_port),
                 "MQTT_CA_FILE": str(keys / "ca.crt"), "MQTT_CERT_FILE": str(keys / "backend.crt"),
                 "MQTT_KEY_FILE": str(keys / "backend.key")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(mq, "ACK_TIMEOUT", 0.5)
    tag = uuid.uuid4().hex[:8]
    clubs = []
    with index.get_db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM machines")          # leftovers would be swept by the tick
        for n in ("a", "b"):
            cur.execute("INSERT INTO clubs (name, settings) VALUES (%s, '{}') RETURNING id", (f"Dev {n} {tag}",))
            clubs.append(cur.fetchone()[0])
        for name, role, club in (("adm", "club_admin", 0), ("other", "club_admin", 1), ("mem", "club_member", 0),
                                 ("mem2", "club_member", 0), ("mem3", "club_member", 0), ("sys", "system_admin", 0)):
            cur.execute("INSERT INTO users (username, password_hash, name_en, role, club_id, status)"
                        " VALUES (%s, 'x', %s, %s, %s, 'active')", (f"{name}_{tag}", name, role, clubs[club]))
            index._ensure_membership(cur, f"{name}_{tag}")
    client = TestClient(index.app)
    badges = []

    class Badge:
        """A name badge: registers over HTTPS, then talks MQTT."""

        def __init__(self, n=1):
            self.sn = f"NB-{tag}-{n}"
            self.secret = hmac.new(KEY.encode(), self.sn.encode(), hashlib.sha256).hexdigest()
            self.got, self.client = queue.Queue(), None
            badges.append(self)

        def register(self, **over):
            body = {"deviceSn": self.sn, "productId": "NB-001", "hardwareRevision": "V1.0",
                    "firmwareVersion": "1.0.0", "bootstrapSecret": self.secret, "components": COMPONENTS}
            r = e.req("POST", "/devices/register", **{**body, **over})
            if r.status_code == 202:
                self.reg = r.json()
            return r

        def login(self, **over):
            return e.req("POST", "/devices/login", **{"deviceSn": self.sn, "bootstrapSecret": self.secret, **over})

        def connect(self, password=None):
            import paho.mqtt.client as paho
            up = threading.Event()
            c = self.client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=self.reg["deviceId"],
                                          protocol=paho.MQTTv5, reconnect_on_failure=False)
            c.username_pw_set(self.sn, password or self.reg["mqtt"]["jwt"])
            c.tls_set(str(keys / "ca.crt"), tls_version=ssl.PROTOCOL_TLS_CLIENT)
            base = f"v1/products/name-badge/devices/{self.sn}"
            c.on_connect = lambda *a: a[3].is_failure or c.subscribe([(f"{base}/config/set", 1),
                                                                      (f"{base}/commands/request", 1)])
            c.on_message = lambda _c, _u, m: m.payload and self.got.put(json.loads(m.payload))
            c.on_subscribe = lambda *a: up.set()
            c.connect("127.0.0.1", broker.badge_port)
            c.loop_start()
            return up.wait(3)

        def off(self):
            if self.client:
                self.client.disconnect()
                self.client.loop_stop()

        def next(self, timeout=4):
            return self.got.get(timeout=timeout)

        def say(self, what, **msg):
            topic = f"device/{self.sn}/report" if what == "report" else \
                f"v1/products/name-badge/devices/{self.sn}/{what}"
            self.client.publish(topic, json.dumps(msg), qos=1).wait_for_publish(3)

        def ack(self, msg, status=None, **more):
            done = {"REGISTER": "REGISTERED", "PROFILE_UPDATE": "APPLIED"}[msg["operation"]]
            keep = {k: msg[k] for k in ("operation", "operationId", "assignmentId", "revision") if k in msg}
            self.say("config/ack", **{**keep, "status": status or done, **more})

        def row(self):
            return next(m for m in e.req("GET", "/machines", "sys").json() if m["serial"] == self.sn)

        def settle(self, **want):
            return until(lambda: (r := self.row()) and all(r[k] == v for k, v in want.items()) and r)

        def worn_by(self, member):
            """All the way to a badge in use: registered, bound, showing its wearer."""
            assert self.register().status_code == 202 and self.connect()
            self.ack(self.next())
            self.settle(registrationStatus="REGISTERED")
            e.bind(self, member)
            self.last = self.next()
            self.ack(self.last)
            self.settle(profileStatus="APPLIED")
            return self

    class Env:
        club, other_club, member = clubs[0], clubs[1], f"mem_{tag}"

        def __init__(self):
            self.broker, self.api, self.index, self.Badge, self.tag = broker, emqx_api, index, Badge, tag

        def req(self, method, path, who=None, token=None, **kw):
            token = token or (who and index.make_token(f"{who}_{tag}"))
            return client.request(method, f"/api{path}", json=kw or None,
                                  headers={"Authorization": f"Bearer {token}"} if token else {})

        def bind(self, badge, member):
            path = f"/machines/{badge.row()['id']}"
            assert self.req("PUT", path, "sys", club_id=clubs[0]).status_code == 200
            r = self.req("PUT", path, "adm", username=f"{member}_{tag}")
            assert r.status_code == 200 and r.json()["status"] == "active", r.text

        def sql(self, q, *args):
            with index.get_db() as conn, conn.cursor() as cur:
                cur.execute(q, args)

        def config(self, badge):
            """What the broker keeps for the badge."""
            raw = broker.retained.get(f"v1/products/name-badge/devices/{badge.sn}/config/set")
            return raw and json.loads(raw)

        def drop(self):
            broker.drop_platform()
            until(lambda: not index._mqtt_client.ready)

        def back(self):
            broker.come_back()
            assert index._mqtt_client.wait_ready(8)

    e = Env()
    index._mqtt_start()
    index._mqtt_client._tick = 0.1
    assert index._mqtt_client.wait_ready(5), "mutual TLS connection failed"
    yield e
    for b in badges:
        b.off()
    index._mqtt_stop()
    broker.close()
    with index.get_db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM machines WHERE serial LIKE %s", (f"%{tag}%",))
        cur.execute("DELETE FROM clubs WHERE id = ANY(%s)", (clubs,))
        cur.execute("DELETE FROM users WHERE username LIKE %s", (f"%\\_{tag}",))


# ---------------------------------------------------------------- registration and tokens
def test_first_registration(env):
    b = env.Badge()
    d = b.register().json()
    assert (d["deviceSn"], d["status"], d["registrationStatus"]) == (b.sn, "ACTIVE", "MESSAGE_SENT")
    uuid.UUID(d["deviceId"])
    m = d["mqtt"]
    assert (m["brokerHost"], m["brokerPort"]) == ("mqtt.test", 8883) and "password" not in m
    assert jwt.get_unverified_header(m["jwt"]) == {"alg": "RS256", "typ": "JWT"}
    c = jwt.decode(m["jwt"], options={"verify_signature": False})
    assert c == {"iss": "name-badge-backend", "aud": "emqx", "sub": b.sn, "deviceId": d["deviceId"],
                 "iat": c["iat"], "exp": c["iat"] + 86400} and m["expiresAt"] == c["exp"]
    # Nobody was subscribed (0x10), yet the message waits for the badge.
    assert env.config(b) == {"operation": "REGISTER", "operationId": d["operationId"]}
    assert b.row()["registrationStatus"] == "MESSAGE_SENT" and b.row()["lastSeenAt"] is None
    assert b.connect()
    msg = b.next()
    assert msg["operationId"] == d["operationId"]
    b.ack(msg)
    b.settle(registrationStatus="REGISTERED")
    until(lambda: env.config(b) is None)          # nobody wears it: nothing is kept
    row = b.row()
    assert row["lastSeenAt"] and row["profileStatus"] is None and row["productId"] == "NB-001"


def test_registering_again(env):
    b = env.Badge()
    one = b.register().json()
    two = b.register(firmwareVersion="1.1.0").json()
    assert (two["deviceId"], two["operationId"]) == (one["deviceId"], one["operationId"])    # still open
    b.connect()
    b.ack(b.next(), "FAILED", errorCode="NVS_WRITE_FAILED")
    assert b.settle(registrationStatus="FAILED")["registrationError"] == "NVS_WRITE_FAILED"
    three = b.register().json()
    assert three["deviceId"] == one["deviceId"] and three["operationId"] != one["operationId"]
    b.say("config/ack", operation="REGISTER", operationId=one["operationId"], status="REGISTERED")   # stale
    b.ack({"operation": "REGISTER", "operationId": three["operationId"]})
    b.settle(registrationStatus="REGISTERED")


def test_a_missing_answer_fails_the_registration_but_a_late_one_counts(env, monkeypatch):
    monkeypatch.setattr(env.index, "DEVICE_ACK_SECONDS", 0.2)
    b = env.Badge()
    d = b.register().json()
    assert b.settle(registrationStatus="FAILED")["registrationError"] == "ACK_TIMEOUT"
    b.connect()
    b.ack({"operation": "REGISTER", "operationId": d["operationId"]})
    b.settle(registrationStatus="REGISTERED")


def test_registration_needs_the_broker(env, monkeypatch):
    b = env.Badge()
    env.broker.answer = 0x87
    r = b.register()
    assert r.status_code == 502 and r.json()["error"] == {"code": "MQTT_REJECTED", "mqttReasonCode": "0x87"}
    assert "mqtt" not in r.json() and b.row()["registrationStatus"] == "FAILED"
    env.broker.answer = "silent"
    r = b.register()
    assert r.status_code == 504 and r.json()["error"]["code"] == "MQTT_PUBACK_TIMEOUT"
    env.drop()
    r = b.register()
    assert r.status_code == 503 and r.json()["error"] == {"code": "MQTT_UNAVAILABLE"}
    op = env.config(b)["operationId"]
    env.broker.answer = "normal"
    env.back()
    assert b.register().json()["operationId"] == op                # same attempt all along
    monkeypatch.setenv("DEVICE_JWT_PRIVATE_KEY_FILE", "nowhere")
    assert b.register().status_code == 503


def test_bad_requests_are_refused(env):
    b = env.Badge()
    assert b.register(bootstrapSecret="0" * 64).status_code == 401
    assert b.register(deviceSn="a/#").status_code == 400
    assert b.register(components={}).status_code == 422
    assert b.login().status_code == 404                            # not registered yet
    b.register()
    assert b.login(bootstrapSecret="0" * 64).status_code == 401
    assert env.req("POST", "/machines/register", serial=b.sn).status_code == 409


def test_login_and_verify(env):
    b = env.Badge()
    b.register()
    t = b.login().json()
    assert t["tokenType"] == "Bearer" and t["expiresAt"] == t["mqtt"]["expiresAt"]
    c = jwt.decode(t["accessToken"], options={"verify_signature": False})
    assert (c["aud"], c["scope"], c["sub"]) == ("log-server", "logs:upload", b.sn)
    v = env.req("POST", "/devices/verify", token=t["accessToken"])
    assert v.status_code == 200 and v.json() == {
        "valid": True, "deviceId": b.reg["deviceId"], "deviceSn": b.sn, "productId": "NB-001",
        "status": "ACTIVE", "scope": ["logs:upload"], "expiresAt": c["exp"]}
    # No token passes as another kind.
    for bad in (t["mqtt"]["jwt"], env.index.make_token(env.member), "nope"):
        r = env.req("POST", "/devices/verify", token=bad)
        assert r.status_code == 401 and r.json()["valid"] is False
    for path in ("/machines", "/machines/me/badge", "/badge/me"):
        assert env.req("GET", path, token=t["accessToken"]).status_code == 401
    assert not b.connect(password=t["accessToken"])                # the broker wants aud = emqx
    b.off()
    assert b.connect(password=t["mqtt"]["jwt"])


# ---------------------------------------------------------------- what a badge shows
def test_binding_pushes_the_profile(env):
    b = env.Badge().worn_by("mem")
    first = b.last
    assert first["operation"] == "PROFILE_UPDATE" and first["revision"] == 1
    assert first["profile"] == {"name": "mem", "organization": f"Dev a {env.tag}", "role": "TM"}
    b.off()                                                        # the next wearer comes while it is off
    env.bind(b, "mem2")
    kept = env.config(b)
    assert kept["profile"]["name"] == "mem2" and kept["revision"] == 2
    assert kept["assignmentId"] != first["assignmentId"]
    assert b.row()["profileStatus"] == "MESSAGE_SENT"
    b.connect()
    assert b.next() == kept
    b.ack(first)                                                   # about the one before: ignored
    b.ack(kept, revision=1)
    b.ack(kept, assignmentId=first["assignmentId"])
    time.sleep(0.2)
    assert b.row()["profileStatus"] == "MESSAGE_SENT"
    b.ack(kept)
    b.settle(profileStatus="APPLIED")
    b.ack(kept, "FAILED")                                          # decided is decided
    time.sleep(0.2)
    assert b.row()["profileStatus"] == "APPLIED"
    env.req("PUT", f"/machines/{b.row()['id']}", "adm", unbind=True)
    assert env.config(b) is None and b.row()["status"] == "pending" and b.row()["profileStatus"] is None


def test_profile_waits_for_an_open_registration(env):
    b = env.Badge()
    b.register()
    env.bind(b, "mem")
    assert env.config(b)["operation"] == "REGISTER" and b.row()["profileStatus"] == "PENDING"
    b.connect()
    b.ack(b.next())
    assert b.next()["operation"] == "PROFILE_UPDATE"
    # Registering anew (say, after a factory reset) brings the same revision back.
    b.ack(env.config(b))
    b.settle(profileStatus="APPLIED")
    b.register()
    b.ack(b.next())
    again = b.next()
    assert again["revision"] == 1 and again["profile"]["name"] == "mem"


def test_bound_while_the_broker_is_away(env):
    b = env.Badge()
    b.register()
    b.connect()
    b.ack(b.next())
    b.settle(registrationStatus="REGISTERED")
    env.drop()
    env.bind(b, "mem")                                             # saved all the same
    assert b.row()["profileStatus"] == "PENDING"
    env.index._sync_retry_at.clear()
    env.back()
    env.index._sync_retry_at.clear()
    b.settle(profileStatus="MESSAGE_SENT")
    assert env.config(b)["profile"]["name"] == "mem"


def test_members_edit_their_own_badge(env):
    put = lambda who="mem", **kw: env.req("PUT", "/badge/me", who, **kw)
    assert env.req("GET", "/badge/me", "mem").json() == {"badge": None}
    assert put(profile={"name": "x"}).status_code == 404
    b = env.Badge().worn_by("mem")
    assert env.req("GET", "/badge/me", "mem2").json() == {"badge": None}
    mine = env.req("GET", "/badge/me", "mem").json()["badge"]
    assert (mine["revision"], mine["profile"]["name"], mine["profileStatus"]) == (1, "mem", "APPLIED")

    new = {"name": " Quee Kao ", "jobTitle": "工程師", "organization": "", "logoUrl": "https://example.com/a.png"}
    r = put(revision=1, profile=new)
    assert r.status_code == 202 and r.json()["status"] == "MESSAGE_SENT" and r.json()["revision"] == 2
    msg = b.next()
    assert msg["profile"] == {"name": "Quee Kao", "jobTitle": "工程師", "logoUrl": "https://example.com/a.png"}
    assert (msg["operationId"], r.json()["deviceId"]) == (r.json()["operationId"], b.reg["deviceId"])
    assert put(revision=1, profile=new).json() == r.json()         # sent twice: one update
    assert put(revision=1, profile={"name": "stale"}).status_code == 409
    assert put(profile={"name": "stale"}).status_code == 409
    b.ack(msg, "FAILED", errorCode="NVS_WRITE_FAILED")
    b.settle(profileStatus="FAILED", profileError="NVS_WRITE_FAILED")
    retry = put(revision=2, profile=new).json()
    assert retry["revision"] == 2 and retry["operationId"] != r.json()["operationId"]
    b.ack(b.next())
    b.settle(profileStatus="APPLIED")
    for bad, code in (({"name": "  "}, 400), ({}, 422), ({"name": "x", "logoUrl": "javascript:1"}, 400)):
        assert put(revision=2, profile=bad).status_code == code
    # An admin can send it again; others cannot.
    path = f"/devices/{b.reg['deviceId']}/profile/resend"
    assert env.req("POST", path, "other").status_code == 404 and env.req("POST", path, "mem").status_code == 403
    assert env.req("POST", path, "adm").status_code == 202 and b.next()["revision"] == 2


def test_an_edit_survives_a_lost_puback(env):
    b = env.Badge().worn_by("mem")
    env.broker.answer = "silent"
    r = env.req("PUT", "/badge/me", "mem", revision=1, profile={"name": "new"})
    assert r.status_code == 504
    first = b.next()
    env.broker.answer = "normal"
    r = env.req("PUT", "/badge/me", "mem", revision=1, profile={"name": "new"})
    assert r.status_code == 202 and r.json()["revision"] == 2 and r.json()["operationId"] == first["operationId"]


def test_leaving_the_club_clears_the_badge(env):
    b = env.Badge().worn_by("mem")
    env.sql("DELETE FROM club_memberships WHERE username=%s", env.member)
    row = b.settle(username=None)
    assert row["status"] == "pending"
    until(lambda: env.config(b) is None)


# ---------------------------------------------------------------- telemetry
def test_reports(env):
    b = env.Badge().worn_by("mem")
    now = int(time.time())
    b.say("report", reportedAt=now, firmwareVersion="1.2.0", batteryPercent=82, charging=False, wifiRssiDbm=-61)
    row = b.settle(firmwareVersion="1.2.0")
    assert row["report"] == {"batteryPercent": 82, "charging": False, "wifiRssiDbm": -61}     # no uptime, no zero
    b.say("report", reportedAt=now - 60, firmwareVersion="1.0.0", batteryPercent=90)
    b.say("report", reportedAt=now + 9999, firmwareVersion="9", batteryPercent=1)
    b.say("report", firmwareVersion="9")
    b.say("report", reportedAt=now + 1, firmwareVersion="1.2.1", batteryPercent=True, wifiRssiDbm="x")
    assert b.settle(firmwareVersion="1.2.1")["report"] == {}
    assert b.row()["profileStatus"] == "APPLIED"
    env.index._on_mqtt_message(f"device/{b.sn}/report", b"not json")      # ignored, not fatal


# ---------------------------------------------------------------- suspend, reactivate, retire
def test_lifecycle(env):
    b = env.Badge().worn_by("mem")
    dev = b.reg["deviceId"]
    token = b.login().json()["accessToken"]
    env.api.clients[dev] = b.sn

    def act(action, who="adm", **kw):
        return env.req("POST", f"/devices/{dev}/{action}", who, **kw)

    assert act("suspend").status_code == 422                       # reason is required
    for who, code in (("other", 404), ("mem", 403)):
        assert act("suspend", who, reason="ADMIN_ACTION").status_code == code
    s = act("suspend", reason="DEVICE_LOST", description="忘在會場").json()
    assert (s["deviceId"], s["status"], s["reason"]) == (dev, "SUSPENDED", "DEVICE_LOST")
    assert isinstance(s["suspendedAt"], int) and env.api.banned == {b.sn} and not env.api.clients
    v = env.req("POST", "/devices/verify", token=token)
    assert v.status_code == 403 and v.json()["valid"] is False and v.json()["status"] == "SUSPENDED"
    assert b.login().status_code == 403 and b.register().status_code == 403
    assert act("suspend", reason="DEVICE_LOST").status_code == 409
    assert env.req("PUT", "/badge/me", "mem", revision=1, profile={"name": "x"}).status_code == 409
    assert (b.row()["statusReason"], b.row()["statusNote"]) == ("DEVICE_LOST", "忘在會場")

    r = act("reactivate", reason="DEVICE_RECOVERED").json()
    assert r["status"] == "ACTIVE" and isinstance(r["reactivatedAt"], int) and not env.api.banned
    assert env.req("POST", "/devices/verify", token=token).status_code == 200

    x = act("retire", reason="DAMAGED").json()
    assert x["status"] == "RETIRED" and x["credentialsRevoked"] is True and isinstance(x["retiredAt"], int)
    assert env.api.banned == {b.sn} and env.config(b) is None
    assert env.req("POST", "/devices/verify", token=token).status_code == 403
    assert b.login().status_code == 403 and b.register().status_code == 403
    assert act("reactivate", reason="ADMIN_ACTION").status_code == 409
    path = f"/machines/{b.row()['id']}"
    assert env.req("PUT", path, "sys", name="x").status_code == 409
    assert env.req("DELETE", path, "sys").status_code == 400
    assert env.req("GET", "/badge/me", "mem").json() == {"badge": None}


def test_nothing_is_recorded_when_emqx_cannot_cut_it_off(env, monkeypatch):
    b = env.Badge()
    dev = b.register().json()["deviceId"]
    env.api.down = True
    assert env.req("POST", f"/devices/{dev}/suspend", "sys", reason="DEVICE_LOST").status_code == 502
    monkeypatch.delenv("EMQX_API_KEY")
    assert env.req("POST", f"/devices/{dev}/suspend", "sys", reason="DEVICE_LOST").status_code == 503
    assert b.row()["status"] == "pending"


def test_clubs_and_the_older_status_switch(env):
    b = env.Badge().worn_by("mem")
    path = f"/machines/{b.row()['id']}"
    assert env.req("PUT", path, "adm", club_id=env.other_club).status_code == 403
    assert env.req("PUT", path, "adm", status="disabled").json()["status"] == "disabled" and env.api.banned
    assert env.req("PUT", path, "adm", status="active").json()["status"] == "active" and not env.api.banned
    assert env.req("PUT", path, "sys", club_id=env.other_club).json()["status"] == "pending"
    assert b.row()["username"] is None and env.config(b) is None


def test_pairing_code_badges_still_work(env):
    sn = f"OLD-{env.tag}"
    reg = env.req("POST", "/machines/register", serial=sn).json()
    assert env.req("POST", "/machines/pair", "adm", code=reg["pairing_code"], username=env.member).status_code == 200
    tok = env.req("POST", "/machines/token", machine_id=reg["machine_id"],
                  poll_secret=reg["poll_secret"]).json()["access_token"]
    assert env.req("GET", "/machines/me/badge", token=tok).json()["member"]["nameEn"] == "mem"
    assert env.req("GET", "/badge/me", "mem").json() == {"badge": None}
    assert env.req("POST", f"/devices/{reg['machine_id']}/retire", "adm", reason="DAMAGED").status_code == 200
    assert env.req("GET", "/machines/me/badge", token=tok).status_code == 401
    assert env.req("POST", "/machines/register", serial=sn).status_code == 403


# ---------------------------------------------------------------- activities and the draw
@pytest.fixture()
def act(env):
    """An ACTIVE activity: group G with subgroup S; mem in G, mem2 in S, mem3 in no group. Nobody checked in."""
    class Act:
        def __init__(self):
            self.id = env.req("POST", "/activities", "adm", name="聯合例會").json()["activityId"]
            self.path = f"/activities/{self.id}"
            self.g = env.req("POST", f"{self.path}/groups", "adm", name="G").json()["groupId"]
            self.s = env.req("POST", f"{self.path}/groups", "adm", name="S", parentId=self.g).json()["groupId"]
            for name, group in (("mem", self.g), ("mem2", self.s), ("mem3", None)):
                r = env.req("POST", f"{self.path}/participants", "adm", usernames=[f"{name}_{env.tag}"], groupId=group)
                assert r.json() == {"added": 1}
            env.req("PUT", self.path, "adm", status="ACTIVE")
            self.pid = {p["username"].split("_")[0]: p["participantId"] for p in self.get()["participants"]}

        def get(self):
            return env.req("GET", self.path, "adm").json()

        def problems(self):
            return {p["username"].split("_")[0]: p["problem"] for p in self.get()["participants"]}

        def check_in(self, *names, on=True):
            r = env.req("PUT", f"{self.path}/participants", "adm", participantIds=[self.pid[n] for n in names],
                        checkedIn=on)
            assert r.status_code == 200

        def draw(self, rid=None, group=None, who="adm", **params):
            return env.req("POST", "/command", who, requestId=rid or uuid.uuid4().hex, activityId=self.id,
                           groupId=group, commandType="HIGHLIGHT_BADGE",
                           parameters={"durationMs": 10000, "intervalMs": 250, **params})

        def last(self, status):
            return until(lambda: (c := self.get()["commands"][0])["status"] == status and c)
    return Act()


def test_who_can_be_drawn(env, act):
    assert act.problems() == dict.fromkeys(("mem", "mem2", "mem3"), "NOT_CHECKED_IN")
    assert act.draw().status_code == 409
    act.check_in("mem", "mem2")
    assert act.problems()["mem"] == "NO_BADGE"
    b = env.Badge()
    b.register()
    env.bind(b, "mem")
    assert act.problems()["mem"] == "NOT_REGISTERED"
    b.connect()
    b.ack(b.next())
    until(lambda: act.problems()["mem"] == "PROFILE_NOT_SHOWN")
    assert act.draw().status_code == 409
    b.ack(b.next())
    until(lambda: act.problems()["mem"] is None)
    env.sql("UPDATE machines SET last_seen_at = NOW() - INTERVAL '1 hour' WHERE serial=%s", b.sn)
    assert act.problems()["mem"] == "OFFLINE" and act.draw().status_code == 409
    b.say("report", reportedAt=int(time.time()), firmwareVersion="1")
    until(lambda: act.problems()["mem"] is None)
    # An empty group never becomes the whole activity; a group includes its subgroups.
    assert act.draw(group=act.s).status_code == 409
    assert act.draw(group=act.g).status_code == 202
    assert act.draw(group="G-999999").status_code == 404
    env.req("PUT", act.path, "adm", status="FINISHED")
    assert act.draw().status_code == 409


def test_highlight_command(env, act):
    b = env.Badge().worn_by("mem")
    act.check_in("mem")
    r = act.draw("R1")
    assert r.status_code == 202
    d = r.json()
    assert (d["participantId"], d["deviceId"], d["status"]) == (act.pid["mem"], b.reg["deviceId"], "MESSAGE_SENT")
    msg = b.next()
    assert msg == {"commandId": d["commandId"], "commandType": "HIGHLIGHT_BADGE", "expiresAt": msg["expiresAt"],
                   "assignmentId": b.last["assignmentId"], "parameters": {"durationMs": 10000, "intervalMs": 250}}
    assert 0 < msg["expiresAt"] - time.time() <= 30
    assert not any("commands/request" in t for t in env.broker.retained)
    b.say("commands/result", commandId=d["commandId"], status="ACCEPTED")
    act.last("ACCEPTED")
    b.say("commands/result", commandId=d["commandId"], status="SUCCEEDED", executedAt=int(time.time()))
    act.last("SUCCEEDED")
    b.say("commands/result", commandId=d["commandId"], status="FAILED")
    time.sleep(0.2)
    assert act.get()["commands"][0]["status"] == "SUCCEEDED"
    # The same request again: the same pick, and nothing is sent.
    sent = len(env.broker.log)
    assert act.draw("R1").json() == {**d, "status": "SUCCEEDED"} and len(env.broker.log) == sent
    assert act.draw("R1", durationMs=2000).status_code == 409
    for who, code in (("other", 404), ("mem", 403)):
        assert act.draw(who=who).status_code == code
    assert act.draw(intervalMs=1).status_code == 422


def test_command_to_a_badge_that_just_left(env, act):
    b = env.Badge().worn_by("mem")
    act.check_in("mem")
    b.off()
    until(lambda: len(env.broker.clients) == 1)
    r = act.draw("R1")
    assert r.status_code == 409 and r.json()["error"] == {"code": "MQTT_NO_SUBSCRIBERS", "mqttReasonCode": "0x10"}
    cmd = act.get()["commands"][0]
    assert cmd["status"] == "PENDING"
    b.connect()
    again = act.draw("R1")
    assert again.status_code == 202 and again.json()["commandId"] == cmd["commandId"]
    env.sql("UPDATE badge_commands SET deadline_at = NOW() WHERE command_id=%s", cmd["commandId"])
    act.last("TIMED_OUT")
    b.say("commands/result", commandId=cmd["commandId"], status="SUCCEEDED")
    time.sleep(0.2)
    assert act.get()["commands"][0]["status"] == "TIMED_OUT"


def test_expired_and_cancelled_commands(env, act):
    b = env.Badge().worn_by("mem")
    act.check_in("mem")
    env.drop()
    assert act.draw("R1").status_code == 503
    env.sql("UPDATE badge_commands SET expires_at = NOW()")
    env.back()
    assert act.draw("R1").status_code == 409                       # never run late
    act.draw("R2")
    env.bind(b, "mem2")                                            # rebound: the open command is off
    assert act.last("FAILED")["errorCode"] == "ASSIGNMENT_CHANGED"


def test_cross_club_activity(env):
    """A conference: any club's members, managed by system admins only."""
    b = env.Badge().worn_by("mem")
    aid = env.req("POST", "/activities", "sys", name="年會").json()["activityId"]
    path = f"/activities/{aid}"
    names = [f"{n}_{env.tag}" for n in ("mem", "other")]
    assert env.req("POST", f"{path}/participants", "sys", usernames=names).json() == {"added": 2}
    env.sql("DELETE FROM club_memberships WHERE username=%s", f"mem3_{env.tag}")
    r = env.req("POST", f"{path}/participants", "sys", usernames=[f"mem3_{env.tag}"])
    assert r.status_code == 400 and "任何分會" in r.json()["detail"]
    got = env.req("GET", path, "sys").json()
    assert got["clubId"] is None
    assert [p["clubNames"] for p in got["participants"]] == [f"Dev a {env.tag}", f"Dev b {env.tag}"]
    for who in ("adm", "other"):                                   # a participant's club admin does not manage it
        assert env.req("GET", path, who).status_code == 404 and env.req("DELETE", path, who).status_code == 404
        assert aid not in [a["activityId"] for a in env.req("GET", "/activities", who).json()]
    mine = env.req("POST", "/activities", "adm", name="例會", club_id=None).json()["activityId"]
    assert env.req("GET", f"/activities/{mine}", "adm").json()["clubId"] == env.club
    row = next(a for a in env.req("GET", "/activities", "sys").json() if a["activityId"] == aid)
    assert row["clubName"] is None and row["participants"] == 2
    assert aid not in [a["activityId"] for a in env.req("GET", f"/activities?club_id={env.club}", "sys").json()]

    env.req("PUT", path, "sys", status="ACTIVE")
    env.req("PUT", f"{path}/participants", "sys", participantIds=[p["participantId"] for p in got["participants"]],
            checkedIn=True)
    draw = dict(requestId="R1", activityId=aid, commandType="HIGHLIGHT_BADGE",
                parameters={"durationMs": 10000, "intervalMs": 250})
    assert env.req("POST", "/command", "adm", **draw).status_code == 404
    assert env.req("POST", "/command", "sys", **draw).status_code == 202
    assert b.next()["commandType"] == "HIGHLIGHT_BADGE"
    assert env.req("DELETE", path, "sys").status_code == 200


def test_activity_management(env, act):
    assert env.req("GET", act.path, "other").status_code == 404 and env.req("GET", act.path, "mem").status_code == 403
    row = env.req("GET", "/activities", "adm").json()[0]
    assert (row["activityId"], row["status"], row["participants"], row["checkedIn"]) == (act.id, "ACTIVE", 3, 0)
    r = env.req("POST", f"{act.path}/participants", "adm", usernames=[f"other_{env.tag}"])
    assert r.status_code == 400 and "other" in r.json()["detail"]
    act.check_in("mem", "mem3")
    act.check_in("mem3", on=False)
    env.req("PUT", f"{act.path}/participants", "adm", participantIds=[act.pid["mem"]], groupId=None)
    people = {p["username"].split("_")[0]: p for p in act.get()["participants"]}
    assert people["mem"]["groupId"] is None and people["mem"]["checkedInAt"] and not people["mem3"]["checkedInAt"]
    env.req("PUT", f"{act.path}/groups/{act.g}", "adm", name="第一組")
    assert act.get()["groups"][0]["name"] == "第一組"
    env.req("DELETE", f"{act.path}/groups/{act.g}", "adm")
    got = act.get()
    assert got["groups"] == [] and len(got["participants"]) == 3
    env.req("DELETE", f"{act.path}/participants/{act.pid['mem']}", "adm")
    env.req("PUT", act.path, "adm", status="FINISHED")
    assert env.req("POST", f"{act.path}/groups", "adm", name="x").status_code == 409
    assert env.req("DELETE", act.path, "adm").status_code == 200 and env.req("GET", act.path, "adm").status_code == 404
