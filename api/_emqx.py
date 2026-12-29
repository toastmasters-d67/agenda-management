"""The few EMQX 5 admin-API calls device registration needs.

EMQX keeps the MQTT accounts in its own built-in database
(password_based:built_in_database); this module creates, replaces and removes
them, and cuts off a device that is suspended or retired.

Settings: EMQX_API_URL (e.g. https://emqx.example.org:18084), EMQX_API_KEY and
EMQX_API_SECRET (EMQX dashboard → System → API Key).
"""
import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 5
_USERS = "/authentication/password_based%3Abuilt_in_database/users"


class EmqxError(Exception):
    """EMQX could not be reached, or refused the request."""


def configured() -> bool:
    return all(os.getenv(k) for k in ("EMQX_API_URL", "EMQX_API_KEY", "EMQX_API_SECRET"))


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _call(method: str, path: str, body=None, accept=()) -> tuple:
    """(status, parsed body). Any status that is neither 2xx nor in `accept` raises."""
    if not configured():
        raise EmqxError("EMQX_API_URL / EMQX_API_KEY / EMQX_API_SECRET not set")
    auth = base64.b64encode(f"{os.environ['EMQX_API_KEY']}:{os.environ['EMQX_API_SECRET']}".encode()).decode()
    req = urllib.request.Request(
        os.environ["EMQX_API_URL"].rstrip("/") + "/api/v5" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            status, raw = res.status, res.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
        if status not in accept:
            raise EmqxError(f"{method} {path}: HTTP {status}")
    except OSError as e:          # URLError, timeouts, refused connections
        raise EmqxError(f"{method} {path}: {e}")
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def set_user(username: str, password: str):
    """Create the MQTT account, or give an existing one this password."""
    status, _ = _call("POST", _USERS, {"user_id": username, "password": password,
                                       "is_superuser": False}, accept=(409,))
    if status == 409:
        _call("PUT", f"{_USERS}/{_q(username)}", {"password": password, "is_superuser": False})


def delete_user(username: str):
    _call("DELETE", f"{_USERS}/{_q(username)}", accept=(404,))


def ban(username: str, reason: str):
    """Refuse this account until unban(); its password is kept."""
    status, body = _call("POST", "/banned", {"as": "username", "who": username,
                                             "by": "club-management", "reason": reason}, accept=(400,))
    if status == 400 and (body or {}).get("code") != "ALREADY_EXISTS":
        raise EmqxError(f"POST /banned: {body}")


def unban(username: str):
    _call("DELETE", f"/banned/username/{_q(username)}", accept=(404,))


def kick(username: str):
    """Drop open connections: a ban or a new password only affects the next CONNECT."""
    _, body = _call("GET", f"/clients?username={_q(username)}&limit=100")
    for client in (body or {}).get("data", []):
        _call("DELETE", f"/clients/{_q(client['clientid'])}", accept=(404,))
