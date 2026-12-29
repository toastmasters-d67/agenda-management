"""/api/devices/*: MQTT badges, against a throwaway database and a stand-in for EMQX's admin API."""
import hashlib
import hmac
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                                reason="TEST_DATABASE_URL not set")

KEY = "0123456789abcdef" * 4
USERS = "/api/v5/authentication/password_based:built_in_database/users"


class FakeEmqx:
    """The answers EMQX 5 gives to the calls api/_emqx.py makes."""

    def __init__(self):
        self.users, self.banned, self.clients, self.down = {}, set(), {}, False

    def handle(self, method, path, query, body):
        if self.down:
            return 503, {}
        if path == USERS and method == "POST":
            if body["user_id"] in self.users:
                return 409, {"code": "ALREADY_EXISTS"}
            self.users[body["user_id"]] = body
            return 201, {}
        if path.startswith(USERS + "/"):
            name = path[len(USERS) + 1:]
            if name not in self.users:
                return 404, {}
            if method == "DELETE":
                del self.users[name]
                return 204, None
            self.users[name] = {"user_id": name, **body}
            return 200, {}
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


@pytest.fixture()
def emqx(monkeypatch):
    fake = FakeEmqx()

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
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k, v in {"EMQX_API_URL": f"http://127.0.0.1:{srv.server_port}", "EMQX_API_KEY": "k",
                 "EMQX_API_SECRET": "s", "MQTT_BROKER_HOST": "mqtt.test",
                 "DEVICE_BOOTSTRAP_KEY": KEY}.items():
        monkeypatch.setenv(k, v)
    yield fake
    srv.shutdown()
    srv.server_close()


@pytest.fixture()
def env(emqx):
    import api.index as index
    from fastapi.testclient import TestClient
    tag = uuid.uuid4().hex[:8]
    clubs = []
    with index.get_db() as conn, conn.cursor() as cur:
        for n in ("a", "b"):
            cur.execute("INSERT INTO clubs (name, settings) VALUES (%s, '{}') RETURNING id", (f"Dev {n} {tag}",))
            clubs.append(cur.fetchone()[0])
        for name, role, club in (("adm", "club_admin", 0), ("other", "club_admin", 1), ("mem", "club_member", 0),
                                 ("sys", "system_admin", 0)):
            cur.execute("INSERT INTO users (username, password_hash, name_en, role, club_id, status)"
                        " VALUES (%s, 'x', %s, %s, %s, 'active')", (f"{name}_{tag}", name, role, clubs[club]))
            index._ensure_membership(cur, f"{name}_{tag}")
    client = TestClient(index.app)

    class Env:
        sn = f"SN-{tag}"
        club, other_club, member = clubs[0], clubs[1], f"mem_{tag}"
        emqx_ = emqx

        def req(self, method, path, who=None, token=None, **kw):
            token = token or (who and index.make_token(f"{who}_{tag}"))
            return client.request(method, f"/api{path}", json=kw or None,
                                  headers={"Authorization": f"Bearer {token}"} if token else {})

        def register(self, **over):
            body = {"deviceSn": self.sn, "productId": "NB-ESP32C3", "hardwareRevision": "V1.0",
                    "firmwareVersion": "1.0.0",
                    "bootstrapSecret": hmac.new(KEY.encode(), self.sn.encode(), hashlib.sha256).hexdigest()}
            return self.req("POST", "/devices/register", **{**body, **over})

        def login(self, mqtt):
            return self.req("POST", "/devices/login", deviceSn=self.sn, mqttUsername=mqtt["username"],
                            mqttPassword=mqtt["password"])

        def row(self):
            return next(m for m in self.req("GET", "/machines", "sys").json() if m["serial"] == self.sn)

    yield Env()
    with index.get_db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM machines WHERE serial = %s", (Env.sn,))
        cur.execute("DELETE FROM users WHERE username LIKE %s", (f"%\\_{tag}",))
        cur.execute("DELETE FROM clubs WHERE id = ANY(%s)", (clubs,))


def test_register_login_verify(env):
    r = env.register()
    assert r.status_code == 200, r.text
    d = r.json()
    m = d["mqtt"]
    assert (d["deviceSn"], d["status"]) == (env.sn, "ACTIVE") and isinstance(d["deviceId"], str)
    assert (m["brokerHost"], m["brokerPort"]) == ("mqtt.test", 8883)
    assert env.emqx_.users[m["username"]] == {"user_id": m["username"], "password": m["password"],
                                              "is_superuser": False}
    t = env.login(m).json()
    assert (t["tokenType"], t["expiresIn"]) == ("Bearer", 3600)
    v = env.req("POST", "/devices/verify", token=t["accessToken"])
    assert v.status_code == 200
    v = v.json()
    assert v["valid"] and v["deviceId"] == d["deviceId"] and v["scope"] == ["logs:upload"]
    assert v["productId"] == "NB-ESP32C3" and v["expiresAt"].endswith("Z")


def test_bad_credentials_are_refused(env):
    assert env.register(bootstrapSecret="0" * 64).status_code == 401
    assert env.register(deviceSn="a/#").status_code == 400
    m = env.register().json()["mqtt"]
    assert env.login({**m, "password": "nope"}).status_code == 401
    bad = env.req("POST", "/devices/verify", token="nope")
    assert bad.status_code == 401 and bad.json()["valid"] is False
    # Neither kind of token passes as the other.
    assert env.req("POST", "/devices/verify", "sys").status_code == 401
    assert env.req("GET", "/machines", token=env.login(m).json()["accessToken"]).status_code == 401


def test_registering_again_replaces_the_credentials(env):
    first = env.register().json()
    old = env.login(first["mqtt"]).json()["accessToken"]
    env.emqx_.clients["c1"] = first["mqtt"]["username"]
    second = env.register(firmwareVersion="1.1.0").json()
    assert second["deviceId"] == first["deviceId"]
    assert env.emqx_.users[second["mqtt"]["username"]]["password"] == second["mqtt"]["password"]
    assert not env.emqx_.clients
    assert env.login(first["mqtt"]).status_code == 401
    assert env.req("POST", "/devices/verify", token=old).status_code == 401
    assert env.row()["firmwareVersion"] == "1.1.0"


def test_open_pairing_endpoint_cannot_take_over_a_device(env):
    env.register()
    assert env.req("POST", "/machines/register", serial=env.sn).status_code == 409


def test_suspend_reactivate_retire(env):
    d = env.register().json()
    dev, m = d["deviceId"], d["mqtt"]
    token = env.login(m).json()["accessToken"]
    env.emqx_.clients["any-id"] = m["username"]

    def act(action, who="sys", **kw):
        return env.req("POST", f"/devices/{dev}/{action}", who, **kw)

    assert act("suspend").status_code == 422                        # reason is required
    s = act("suspend", reason="DEVICE_LOST", description="忘在會場").json()
    assert s["status"] == "SUSPENDED" and s["suspendedAt"].endswith("Z") and s["reason"] == "DEVICE_LOST"
    assert m["username"] in env.emqx_.banned and not env.emqx_.clients
    v = env.req("POST", "/devices/verify", token=token)
    assert v.status_code == 403 and v.json()["valid"] is False and v.json()["status"] == "SUSPENDED"
    assert env.login(m).status_code == 403 and env.register().status_code == 403
    assert act("suspend", reason="DEVICE_LOST").status_code == 409
    assert (env.row()["statusReason"], env.row()["statusNote"]) == ("DEVICE_LOST", "忘在會場")

    r = act("reactivate", reason="DEVICE_RECOVERED").json()
    assert r["status"] == "ACTIVE" and "reactivatedAt" in r and not env.emqx_.banned
    assert env.req("POST", "/devices/verify", token=token).status_code == 200    # same credentials

    x = act("retire", reason="DAMAGED").json()
    assert x["status"] == "RETIRED" and x["credentialsRevoked"] is True and "retiredAt" in x
    assert not env.emqx_.users
    assert env.req("POST", "/devices/verify", token=token).status_code == 401
    assert env.login(m).status_code == 401 and env.register().status_code == 403
    assert act("reactivate", reason="ADMIN_ACTION").status_code == 409
    assert env.req("PUT", f"/machines/{dev}", "sys", name="x").status_code == 409
    assert env.req("DELETE", f"/machines/{dev}", "sys").status_code == 400


def test_nothing_is_recorded_when_emqx_is_down(env):
    env.emqx_.down = True
    assert env.register().status_code == 502
    env.emqx_.down = False
    dev = env.register().json()["deviceId"]
    env.emqx_.down = True
    r = env.req("POST", f"/devices/{dev}/suspend", "sys", reason="DEVICE_LOST")
    assert r.status_code == 502 and env.row()["status"] == "pending"


def test_assign_to_a_club_bind_and_show(env):
    d = env.register().json()
    path = f"/machines/{d['deviceId']}"
    token = env.login(d["mqtt"]).json()["accessToken"]
    assert env.req("GET", "/machines/me/badge", token=token).status_code == 404      # nobody bound yet
    assert env.req("PUT", path, "adm", club_id=env.club).status_code == 404          # not theirs yet
    assert env.req("PUT", path, "sys", club_id=env.club).status_code == 200
    assert env.req("PUT", path, "adm", club_id=env.other_club).status_code == 403
    assert env.req("PUT", path, "adm", username=env.member).json()["status"] == "active"
    assert env.req("GET", "/machines/me/badge", token=token).json()["member"]["nameEn"] == "mem"
    # Only admins of its own club.
    for who, code in (("other", 404), ("mem", 403)):
        assert env.req("POST", f"/devices/{d['deviceId']}/suspend", who, reason="ADMIN_ACTION").status_code == code
    # The older status switch (also the MCP tool's) goes the same way.
    assert env.req("PUT", path, "adm", status="disabled").json()["status"] == "disabled"
    assert env.emqx_.banned
    assert env.req("GET", "/machines/me/badge", token=token).status_code == 403
    assert env.req("PUT", path, "adm", status="active").json()["status"] == "active"
    assert not env.emqx_.banned
    # Another club: the binding goes.
    assert env.req("PUT", path, "sys", club_id=env.other_club).json()["status"] == "pending"
    assert env.row()["username"] is None


def test_pairing_code_badges_still_work_and_can_be_retired(env):
    reg = env.req("POST", "/machines/register", serial=env.sn).json()
    assert env.req("POST", "/machines/pair", "adm", code=reg["pairing_code"], username=env.member).status_code == 200
    tok = env.req("POST", "/machines/token", machine_id=reg["machine_id"],
                  poll_secret=reg["poll_secret"]).json()["access_token"]
    assert env.req("GET", "/machines/me/badge", token=tok).status_code == 200
    assert env.req("POST", f"/devices/{reg['machine_id']}/retire", "adm", reason="DAMAGED").status_code == 200
    assert env.req("GET", "/machines/me/badge", token=tok).status_code == 401
    assert env.req("POST", "/machines/register", serial=env.sn).status_code == 403
