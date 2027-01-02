import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
import bcrypt
import jwt
import psycopg2
import psycopg2.errors
import psycopg2.extras
import psycopg2.pool
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional

load_dotenv()

# psycopg2 不支援 channel_binding 參數，移除後再連線
_raw_url = os.getenv("DATABASE_URL", "")
DATABASE_URL = re.sub(r"[&?]channel_binding=[^&]*", "", _raw_url)
JWT_SECRET = os.getenv("JWT_SECRET", "please-change-this-secret")
INVITE_CODE = os.getenv("INVITE_CODE", "")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 24

R2_ACCOUNT_ID        = os.getenv("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID     = os.getenv("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET_NAME       = os.getenv("R2_BUCKET_NAME", "")
R2_PUBLIC_URL        = os.getenv("R2_PUBLIC_URL", "").rstrip("/")


def _r2():
    import boto3
    if not all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME]):
        raise HTTPException(status_code=503, detail="R2 未設定，請聯絡管理員")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
    )


# --- file storage: Cloudflare R2 or Azure Blob --------------------------------
# One code base, two deployments: Vercel (master) keeps R2; the Azure VM (main)
# sets AZURE_STORAGE_ACCOUNT + AZURE_STORAGE_CONTAINER and stores in Blob,
# reached with the VM's managed identity (no account key). Blob has no public
# read, so files are served by GET /api/files/<key> below, and browser / render
# uploads go to PUT /api/files/upload/<key> with a short-lived signature —
# the stand-in for R2's presigned PUT URLs, so clients don't change.
# Everything in this file goes through the _store_* helpers, never _r2() directly.
AZURE_STORAGE_ACCOUNT   = os.getenv("AZURE_STORAGE_ACCOUNT", "")
AZURE_STORAGE_CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "")
# Public base of blob files; defaults to this deployment's own /api/files.
FILES_PUBLIC_URL        = os.getenv("FILES_PUBLIC_URL", "").rstrip("/")
_FILE_UPLOAD_MAX = 50 * 1024 * 1024     # matches nginx client_max_body_size
_blob_cc = None


class StoreMissing(Exception):
    """The key isn't in storage."""


def _blob_mode() -> bool:
    return bool(AZURE_STORAGE_ACCOUNT and AZURE_STORAGE_CONTAINER)


def _files_base() -> str:
    """Public URL prefix of stored files ('' when storage isn't configured)."""
    if not _blob_mode():
        return R2_PUBLIC_URL
    if FILES_PUBLIC_URL:
        return FILES_PUBLIC_URL
    base = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
    return f"{base}/api/files" if base else ""


def _store_url(key: str) -> str:
    return f"{_files_base()}/{key}"


def _store_key(url) -> Optional[str]:
    """
    The storage key behind one of our file URLs, else None. On Blob, links
    still pointing at R2 (R2_PUBLIC_URL) resolve too: the move copied every
    object under the same key.
    """
    if not isinstance(url, str):
        return None
    for base in dict.fromkeys(b for b in (_files_base(), R2_PUBLIC_URL if _blob_mode() else "") if b):
        if url.startswith(base + "/"):
            key = url[len(base) + 1:].split("?", 1)[0]
            return key or None
    return None


def _blob():
    global _blob_cc
    if _blob_cc is None:
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient
        # On the VM: its managed identity (AZURE_CLIENT_ID picks a user-assigned
        # one). Locally: `az login`.
        cred = DefaultAzureCredential(exclude_interactive_browser_credential=True)
        svc = BlobServiceClient(f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net", credential=cred)
        _blob_cc = svc.get_container_client(AZURE_STORAGE_CONTAINER)
    return _blob_cc


def _store_put(key: str, body: bytes, content_type: str):
    if _blob_mode():
        from azure.storage.blob import ContentSettings
        _blob().upload_blob(key, body, overwrite=True,
                            content_settings=ContentSettings(content_type=content_type))
    else:
        _r2().put_object(Bucket=R2_BUCKET_NAME, Key=key, Body=body, ContentType=content_type)


def _store_get(key: str, limit: Optional[int] = None) -> tuple:
    """(bytes, content type); raises StoreMissing when the key isn't there."""
    if _blob_mode():
        from azure.core.exceptions import ResourceNotFoundError
        try:
            dl = _blob().download_blob(key, offset=0, length=limit) if limit else _blob().download_blob(key)
            return dl.readall(), (dl.properties.content_settings.content_type or "")
        except ResourceNotFoundError:
            raise StoreMissing(key)
    client = _r2()
    try:
        obj = client.get_object(Bucket=R2_BUCKET_NAME, Key=key)
    except client.exceptions.NoSuchKey:
        raise StoreMissing(key)
    body = obj["Body"]
    return (body.read(limit) if limit else body.read()), obj.get("ContentType", "")


def _store_delete(key: str):
    if _blob_mode():
        from azure.core.exceptions import ResourceNotFoundError
        try:
            _blob().delete_blob(key)
        except ResourceNotFoundError:
            pass
    else:
        _r2().delete_object(Bucket=R2_BUCKET_NAME, Key=key)


def _store_list(prefix: str) -> list:
    """Keys under `prefix`."""
    if _blob_mode():
        return [b.name for b in _blob().list_blobs(name_starts_with=prefix)]
    listed = _r2().list_objects_v2(Bucket=R2_BUCKET_NAME, Prefix=prefix).get("Contents") or []
    return [o["Key"] for o in listed]


def _upload_sig(key: str, content_type: str, exp: int) -> str:
    import hashlib
    msg = f"file-upload|{key}|{content_type}|{exp}".encode()
    return hmac.new(JWT_SECRET.encode(), msg, hashlib.sha256).hexdigest()


def _store_presign_put(key: str, content_type: str, expires: int) -> str:
    """A URL a client can PUT this one file to, for `expires` seconds."""
    if not _blob_mode():
        return _r2().generate_presigned_url(
            "put_object", Params={"Bucket": R2_BUCKET_NAME, "Key": key, "ContentType": content_type},
            ExpiresIn=expires)
    from urllib.parse import quote, urlencode
    base = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="PUBLIC_BASE_URL 未設定，無法上傳檔案")
    exp = int(time.time()) + expires
    q = urlencode({"ct": content_type, "exp": exp, "sig": _upload_sig(key, content_type, exp)})
    return f"{base}/api/files/upload/{quote(key)}?{q}"


# Keys this app writes all start with media/; older R2 keys may hold any text.
_FILE_KEY_RE = re.compile(r"^media/[^\x00-\x1f\\]+$")


def _check_file_key(key: str):
    if not _FILE_KEY_RE.match(key or "") or ".." in key or "//" in key:
        raise HTTPException(status_code=404, detail="找不到檔案")

@asynccontextmanager
async def _lifespan(_app):
    # The MQTT connection to the name badges, where one is configured. Whatever
    # goes wrong with it must not keep the rest of the API from starting.
    try:
        await run_in_threadpool(_mqtt_start)
    except Exception as e:
        print(f"[mqtt] not started: {type(e).__name__}: {e}")
    _mail_start()
    yield
    _mail_stop.set()
    await run_in_threadpool(_mqtt_stop)


app = FastAPI(lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Threaded: on a long-running uvicorn, sync endpoints run concurrently in
# FastAPI's threadpool, and SimpleConnectionPool is not thread-safe.
_pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None
_DB_POOL_MAX = int(os.getenv("DB_POOL_MAX", "10"))


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is None or _pool.closed:
        _pool = psycopg2.pool.ThreadedConnectionPool(1, _DB_POOL_MAX, DATABASE_URL)
    return _pool


@contextmanager
def get_db():
    conn = _get_pool().getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _get_pool().putconn(conn)


security = HTTPBearer()


# ------------------------------------------------------------------ models
class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    username: str
    password: str
    name_en: str
    name_zh: str
    club_id: Optional[int] = None


class AgendaSaveRequest(BaseModel):
    data: Dict[str, Any]
    club_id: Optional[int] = None


class ClubRequest(BaseModel):
    name: str
    name_zh: Optional[str] = None
    name_en: Optional[str] = None
    charter_no: Optional[str] = None
    founded_date: Optional[str] = None
    fee: Optional[str] = None
    logo_url: Optional[str] = None
    fb_qr_url: Optional[str] = None
    line_qr_url: Optional[str] = None
    template_key: Optional[str] = None
    settings: Optional[Dict[str, Any]] = None


class UserCreateRequest(BaseModel):
    username: str
    password: str
    name_en: str
    name_zh: str
    role: str = "club_member"
    club_id: Optional[int] = None
    level: str = "TM"


class UserUpdateRequest(BaseModel):
    role: Optional[str] = None
    club_id: Optional[int] = None
    level: Optional[str] = None
    name_en: Optional[str] = None
    name_zh: Optional[str] = None
    email: Optional[str] = None   # "" clears it


class BulkMemberItem(BaseModel):
    name_zh: str
    name_en: str
    level: str = "TM"


class BulkMemberRequest(BaseModel):
    members: List[BulkMemberItem]
    club_id: Optional[int] = None
    default_password: str = "Toastmasters1"


class ChangePasswordRequest(BaseModel):
    old_password: str = ""      # not needed when the account has no password yet
    new_password: str


class ResetPasswordRequest(BaseModel):
    new_password: str


class PresignRequest(BaseModel):
    filename: str
    content_type: str
    meeting_date: Optional[str] = None
    meeting_no: Optional[str] = None
    club_id: Optional[int] = None


# ------------------------------------------------------------------ helpers
def _check_password(password: str, password_hash: str) -> bool:
    """
    An empty hash means the account has no password (created through Microsoft
    sign-up) — nothing matches it. bcrypt would raise on it rather than say no.
    """
    if not password_hash:
        return False
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def make_token(username: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": username, "iat": now, "exp": now + timedelta(hours=JWT_EXPIRE_HOURS)}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> str:
    return _decode_login(token)[0]


def _decode_login(token: str) -> tuple:
    """(username, when it was issued)"""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload["sub"], payload.get("iat", payload["exp"] - JWT_EXPIRE_HOURS * 3600)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已過期，請重新登入")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="無效的 Token")


def parse_jsonb(val) -> dict:
    if isinstance(val, str):
        return json.loads(val)
    return val or {}


# ------------------------------------------------------------------ club memberships
# A member can belong to several clubs, with a role in each (club_memberships).
# A request acts in ONE of them — the "current club", picked with the club
# switcher (web: the `active_club` cookie, forwarded by /svc as X-Active-Club;
# MCP: switch_club) — and `user["club_id"]` / `user["role"]` are that club and
# the role there. So every permission check written against "the user's club
# and role" keeps working unchanged, and simply applies to the current club.
#
# `users.club_id` / `users.role` hold the PRIMARY club and the role there: the
# club a session starts in. _ensure_membership() and _sync_primary() keep the
# two tables in step; nothing else writes club_memberships.

ACTIVE_CLUB_HEADER = "x-active-club"


def _memberships(cur, username: str) -> dict:
    """{club_id: role} for every club the user belongs to, in club-id order."""
    cur.execute("SELECT club_id, role FROM club_memberships WHERE username=%s ORDER BY club_id",
                (username,))
    return dict(cur.fetchall())


def _acting_as(role: str, primary: Optional[int], ms: dict, wanted) -> tuple:
    """
    (role, club_id) a request acts as. A system_admin is a system_admin
    everywhere; anyone else gets the wanted club only if they belong to it —
    the header is a preference, never a grant — else their primary club.
    """
    if role == "system_admin":
        return role, primary
    try:
        wanted = int(wanted) if wanted not in (None, "") else None
    except (TypeError, ValueError):
        wanted = None
    for cid in (wanted, primary):
        if cid in ms:
            return ms[cid], cid
    if ms:
        cid = next(iter(ms))
        return ms[cid], cid
    return role, primary


def _ensure_membership(cur, username: str):
    """
    Mirror users.club_id / users.role into club_memberships. Called after
    anything that sets them (registration, creation, approval, a system
    admin's edit), so the primary club is always also a membership.
    """
    cur.execute("SELECT role, club_id FROM users WHERE username=%s", (username,))
    row = cur.fetchone()
    if not row or row[1] is None:
        return
    role, cid = row
    if role == "system_admin":
        # Their power is global; the row only places them on the club roster.
        cur.execute("INSERT INTO club_memberships (username, club_id, role)"
                    " VALUES (%s, %s, 'club_admin') ON CONFLICT DO NOTHING", (username, cid))
    else:
        cur.execute("INSERT INTO club_memberships (username, club_id, role) VALUES (%s, %s, %s)"
                    " ON CONFLICT (username, club_id) DO UPDATE SET role = EXCLUDED.role",
                    (username, cid, role if role in ("club_admin", "club_member") else "club_member"))


def _sync_primary(cur, username: str):
    """
    After memberships change: keep users.club_id on a club they still belong
    to (else their first one, else none), and users.role on their role there.
    """
    cur.execute("SELECT role, club_id FROM users WHERE username=%s", (username,))
    row = cur.fetchone()
    if not row:
        return
    role, primary = row
    ms = _memberships(cur, username)
    if primary not in ms:
        primary = next(iter(ms), None)
    if role != "system_admin":
        role = ms.get(primary, "club_member")
    cur.execute("UPDATE users SET club_id=%s, role=%s WHERE username=%s", (primary, role, username))


# ------------------------------------------------------------------ permission dependencies
def get_current_user(request: Request,
                     credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    """Decode the token; resolve the club this request acts in, and the role there."""
    username, issued = _decode_login(credentials.credentials)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT username, role, club_id, must_change_pw, status, sessions_from FROM users WHERE username = %s",
                (username,),
            )
            row = cur.fetchone()
            ms = _memberships(cur, username) if row else {}
    if not row:
        raise HTTPException(status_code=401, detail="使用者不存在")
    if row[5] and issued < row[5].timestamp():
        raise HTTPException(status_code=401, detail="密碼已重設，請重新登入")
    if row[4] == "pending":
        raise HTTPException(status_code=403, detail="帳號尚待審核，請聯絡管理員")
    role, club_id = _acting_as(row[1], row[2], ms, request.headers.get(ACTIVE_CLUB_HEADER))
    return {"username": row[0], "role": role, "club_id": club_id, "must_change_pw": row[3],
            "memberships": ms}


def require_system_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "system_admin":
        raise HTTPException(status_code=403, detail="需要系統管理員權限")
    return user


def require_club_admin_or_above(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] not in ("system_admin", "club_admin"):
        raise HTTPException(status_code=403, detail="需要分會管理員以上權限")
    return user


# ------------------------------------------------------------------ auth
@app.post("/api/auth/login")
def login(req: LoginRequest):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT password_hash, role, club_id, must_change_pw, status FROM users WHERE username = %s",
                (req.username,),
            )
            row = cur.fetchone()
    if not row or not _check_password(req.password, row[0]):
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    if row[4] == "pending":
        raise HTTPException(status_code=403, detail="帳號尚待審核，請等待管理員批准後再登入")
    return {
        "token":          make_token(req.username),
        "username":       req.username,
        "role":           row[1],
        "club_id":        row[2],
        "must_change_pw": row[3],
    }


@app.post("/api/auth/register")
def register(req: RegisterRequest):
    if len(req.username) < 3:
        raise HTTPException(status_code=400, detail="帳號至少需要 3 個字元")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="密碼至少需要 6 個字元")
    if not req.name_en.strip():
        raise HTTPException(status_code=400, detail="請輸入英文姓名")
    if not req.name_zh.strip():
        raise HTTPException(status_code=400, detail="請輸入中文姓名")
    # The club is optional: it routes the request to that club's admins, and a
    # club-less request goes to system admins (who assign club + role on
    # approval). A fresh deployment has no clubs yet, so it cannot be required.
    password_hash = bcrypt.hashpw(req.password.encode(), bcrypt.gensalt()).decode()
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                _check_register_club(cur, req.club_id)
                cur.execute(
                    "INSERT INTO users (username, password_hash, name_en, name_zh, role, club_id, status)"
                    " VALUES (%s, %s, %s, %s, 'club_member', %s, 'pending')",
                    (req.username, password_hash,
                     req.name_en.strip(), req.name_zh.strip(),
                     req.club_id),
                )
                _ensure_membership(cur, req.username)
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="帳號已存在")
    return {
        "ok":      True,
        "pending": True,
        "message": _pending_message(req.club_id),
    }


def _check_register_club(cur, club_id: Optional[int]) -> None:
    if club_id is None:
        return
    cur.execute("SELECT 1 FROM clubs WHERE id=%s", (club_id,))
    if not cur.fetchone():
        raise HTTPException(status_code=400, detail="找不到這個分會，請重新選擇")


def _pending_message(club_id: Optional[int]) -> str:
    approver = "分會管理員" if club_id else "系統管理員"
    return f"帳號已提交審核，請等待{approver}批准後再登入"


@app.get("/api/auth/verify")
def verify(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash <> '' FROM users WHERE username=%s",
                        (user["username"],))
            has_password = cur.fetchone()[0]
            cur.execute("SELECT id, name FROM clubs WHERE id = ANY(%s)",
                        (list(user["memberships"]),))
            names = dict(cur.fetchall())
    return {
        "username":       user["username"],
        # role / club_id are for the CURRENT club (see _acting_as).
        "role":           user["role"],
        "club_id":        user["club_id"],
        "must_change_pw": user["must_change_pw"],
        "has_password":   has_password,
        # Every club the user belongs to, for the club switcher.
        "memberships":    [{"clubId": cid, "clubName": names.get(cid, ""), "role": r}
                           for cid, r in user["memberships"].items()],
    }


@app.put("/api/auth/change-password")
def change_password(req: ChangePasswordRequest, user: dict = Depends(get_current_user)):
    """Allow any logged-in user to change their own password."""
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密碼至少需要 6 個字元")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT password_hash FROM users WHERE username = %s",
                (user["username"],),
            )
            row = cur.fetchone()
    # An account created through Microsoft has no password to confirm; this is
    # how it gets its first one (it is already authenticated by the token).
    if not row or (row[0] and not _check_password(req.old_password, row[0])):
        raise HTTPException(status_code=400, detail="目前密碼錯誤")
    new_hash = bcrypt.hashpw(req.new_password.encode(), bcrypt.gensalt()).decode()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET password_hash=%s, must_change_pw=false WHERE username=%s",
                (new_hash, user["username"]),
            )
    return {"ok": True}


# ------------------------------------------------------------------ links by email: reset a password, confirm a sign-up
# Both end on /reset-password, where whoever reads that mailbox chooses the
# password. For a sign-up that is the point: someone who signs up with another
# person's address never learns the password, so a careless click on the link
# cannot hand them a working account.
#
# Sent from MAIL_SYSTEM_SENDER through the same Entra app as the clubs' email.
ACCOUNT_LINK_TTL = {"reset": timedelta(hours=1), "verify": timedelta(hours=24)}
ACCOUNT_MAILS_PER_ADDRESS = 5      # an hour
ACCOUNT_MAILS_TOTAL = 200          # an hour, for each purpose
_SIGNUP_USERNAME = re.compile(r"[\w.@-]{3,50}")


def _signup_domain() -> str:
    """Mailboxes here can confirm a sign-up themselves ('' turns that off)."""
    return os.getenv("SIGNUP_EMAIL_DOMAIN", "toastmasters.org.tw").strip().lower().lstrip("@")


def _account_sender() -> str:
    """The mailbox account emails come from, or '' when this server cannot send them."""
    sender = os.getenv("MAIL_SYSTEM_SENDER", "").strip().lower()
    return sender if _mail_client and _mail_base() and _EMAIL_RE.match(sender) and not os.getenv("VERCEL") else ""


def _account_token(cur, username: str, purpose: str, email: str) -> Optional[str]:
    """A new link token, or None when enough has been sent for now."""
    # One at a time, or simultaneous requests would all pass the count.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('account_tokens'))")
    cur.execute("DELETE FROM account_tokens WHERE created_at < NOW() - INTERVAL '2 days'")
    cur.execute("SELECT COUNT(*) FILTER (WHERE email=%s), COUNT(*),"
                " COUNT(*) FILTER (WHERE email=%s AND created_at > NOW() - INTERVAL '1 minute')"
                " FROM account_tokens WHERE purpose=%s AND created_at > NOW() - INTERVAL '1 hour'",
                (email, email, purpose))
    mine, everyone, just_now = cur.fetchone()
    if just_now or mine >= ACCOUNT_MAILS_PER_ADDRESS or everyone >= ACCOUNT_MAILS_TOTAL:
        return None
    token = secrets.token_urlsafe(32)
    cur.execute("INSERT INTO account_tokens (token_hash, username, purpose, email, expires_at)"
                " VALUES (%s,%s,%s,%s,%s)",
                (_account_hash(token), username, purpose, email,
                 datetime.now(timezone.utc) + ACCOUNT_LINK_TTL[purpose]))
    return token


def _account_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _send_account_mail(username: str, purpose: str, email: str, token: str) -> None:
    """Raises MailError. A link that never left does not count towards the limits."""
    if purpose == "reset":
        subject, label = "重設密碼", "設定新密碼"
        lines = ["我們收到重設密碼的申請。請按下面的按鈕設定新密碼，連結一小時內有效，只能用一次。"]
        ignore = "如果不是你申請的，不用理會這封信，密碼不會變更。"
    else:
        subject, label = "確認註冊分會管理平台", "確認信箱並設定密碼"
        lines = ["有人用這個信箱申請分會管理平台的帳號。請按下面的按鈕確認並設定密碼，完成後就能登入。連結 24 小時內有效，只能用一次。"]
        ignore = "如果不是你申請的，不用理會這封信，帳號不會啟用。"
    # Chosen by whoever signed up, and this goes to a mailbox they may not own.
    if _SIGNUP_USERNAME.fullmatch(username) and "." not in username and "@" not in username:
        lines.append(f"帳號：{username}")
    html_body, text = _mail.account_mail(subject, lines, label, f"{_mail_base()}/reset-password?token={token}", ignore)
    try:
        _mail_client.send(_account_sender(), _mail.build_mime(
            _account_sender(), "分會管理平台", email, "", subject, html_body, text))
    except _mail.MailError as e:
        print(f"[account mail] {purpose}: {e.kind}: {e.message}")
        if e.kind != "unknown":
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM account_tokens WHERE token_hash=%s", (_account_hash(token),))
        raise


@app.get("/api/auth/email/config")
def account_email_config():
    """What the login page can offer. Both need this server to be able to send."""
    on = bool(_account_sender())
    return {"reset": on, "signupDomain": _signup_domain() if on else ""}


class ForgotPasswordRequest(BaseModel):
    account: str          # username or email


@app.post("/api/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest, background: BackgroundTasks):
    """Always the same answer, at the same speed: it must not tell who has an account."""
    if not _account_sender():
        raise HTTPException(status_code=503, detail="目前無法寄信，請聯絡分會管理員重設密碼")
    background.add_task(_forgot_password, req.account.strip()[:254])
    return {"ok": True}


def _forgot_password(account: str) -> None:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT username, lower(email) FROM users WHERE status='active' AND email IS NOT NULL"
                        " AND (username=%s OR lower(email)=%s) ORDER BY username=%s DESC LIMIT 1",
                        (account, account.lower(), account))
            row = cur.fetchone()
            token = _account_token(cur, row[0], "reset", row[1]) if row else None
    if token:
        try:
            _send_account_mail(row[0], "reset", row[1], token)
        except _mail.MailError:
            pass          # logged


class EmailRegisterRequest(BaseModel):
    username: str
    name_en: str
    name_zh: str
    club_id: int
    email: str


@app.post("/api/auth/register/email")
def register_by_email(req: EmailRegisterRequest):
    """
    Sign up with a mailbox of our own domain: confirming it takes the place of
    an admin's approval. Until then it is an ordinary pending account, which an
    admin can still approve or reject. Sending it again mails a new link.
    """
    domain = _signup_domain()
    if not _account_sender() or not domain:
        raise HTTPException(status_code=503, detail="目前無法寄驗證信，請改用管理員審核")
    username, name_en, name_zh = req.username.strip(), req.name_en.strip(), req.name_zh.strip()
    if not _SIGNUP_USERNAME.fullmatch(username):
        raise HTTPException(status_code=400, detail="帳號要 3 到 50 個字，只能用文字、數字和 . _ - @")
    if not name_en or not name_zh:
        raise HTTPException(status_code=400, detail="請輸入中英文姓名")
    email = _normalize_email(req.email) or ""
    local, _, host = email.rpartition("@")
    # a+1@ and a+2@ are one mailbox: each would be another account.
    if host != domain or not re.fullmatch(r"[a-z0-9._'-]+", local):
        raise HTTPException(status_code=400, detail=f"請輸入 @{domain} 的信箱")
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                _check_register_club(cur, req.club_id)
                cur.execute("SELECT 1 FROM users WHERE lower(email)=%s", (email,))
                if cur.fetchone():
                    raise HTTPException(status_code=400, detail="這個信箱已經有帳號，請直接登入或使用忘記密碼")
                cur.execute("UPDATE users SET name_en=%s, name_zh=%s, club_id=%s WHERE username=%s"
                            " AND status='pending' AND password_hash='' AND ms_sub IS NULL AND verify_email=%s",
                            (name_en[:100], name_zh[:100], req.club_id, username, email))
                if cur.rowcount:
                    cur.execute("DELETE FROM club_memberships WHERE username=%s", (username,))
                else:
                    cur.execute("INSERT INTO users (username, password_hash, name_en, name_zh, role, club_id,"
                                " status, verify_email) VALUES (%s,'',%s,%s,'club_member',%s,'pending',%s)",
                                (username, name_en[:100], name_zh[:100], req.club_id, email))
                _ensure_membership(cur, username)
                token = _account_token(cur, username, "verify", email)
                if not token:
                    raise HTTPException(status_code=429, detail="驗證信寄得太頻繁，請過幾分鐘再試")
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="帳號已存在")
    try:
        _send_account_mail(username, "verify", email, token)
    except _mail.MailError as e:
        if e.kind != "unknown":
            raise HTTPException(status_code=502, detail="驗證信沒有寄出，請稍後再試一次")
    return {"ok": True, "email": email}


class EmailLinkRequest(BaseModel):
    token: str


class EmailLinkPasswordRequest(EmailLinkRequest):
    new_password: str


def _account_link(cur, token: str) -> dict:
    """What a link is for, while it is still good."""
    cur.execute(
        "SELECT t.username, t.purpose, t.email, u.name_zh, c.name FROM account_tokens t"
        " JOIN users u ON u.username = t.username LEFT JOIN clubs c ON c.id = u.club_id"
        " WHERE t.token_hash=%s AND t.expires_at > NOW() AND CASE t.purpose"
        # The address on file may have changed since the link was sent.
        "   WHEN 'reset' THEN u.status='active' AND lower(u.email)=t.email"
        "   ELSE u.password_hash='' AND u.verify_email=t.email END FOR UPDATE OF t, u",
        (_account_hash(token),))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=400, detail="連結已失效或已經用過，請重新申請")
    return dict(zip(("username", "purpose", "email", "nameZh", "clubName"), row))


@app.post("/api/auth/email-link")
def account_link_info(req: EmailLinkRequest):
    """Looks only: mail scanners open links, and that must not use them up."""
    with get_db() as conn:
        with conn.cursor() as cur:
            return _account_link(cur, req.token)


@app.post("/api/auth/email-link/complete")
def account_link_complete(req: EmailLinkPasswordRequest):
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密碼至少需要 6 個字元")
    if len(req.new_password.encode()) > 72:
        raise HTTPException(status_code=400, detail="密碼太長")
    new_hash = bcrypt.hashpw(req.new_password.encode(), bcrypt.gensalt()).decode()
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                link = _account_link(cur, req.token)
                username = link["username"]
                cur.execute("UPDATE users SET password_hash=%s, must_change_pw=false,"
                            " sessions_from=date_trunc('second', NOW()) WHERE username=%s", (new_hash, username))
                if link["purpose"] == "verify":
                    cur.execute("UPDATE users SET status='active', email=%s, verify_email=NULL WHERE username=%s",
                                (link["email"], username))
                cur.execute("DELETE FROM account_tokens WHERE username=%s", (username,))
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=409, detail="這個信箱已經有另一個帳號，請用那個帳號登入")
    return {"ok": True, "username": username, "purpose": link["purpose"]}


# ------------------------------------------------------------------ sign in with Microsoft
# OpenID Connect against the multi-tenant `common` endpoint, so any Microsoft
# account works — work/school or personal. The browser side (state, PKCE
# verifier, nonce, the cookie that holds them) lives in the Next.js routes
# under app/svc/auth/microsoft/; this half exchanges the code with the client
# secret, validates the id_token, and decides which account it is.
#
# How an id_token becomes an account, in order:
#   1. users.ms_sub matches        → that account. The only rule after the first time.
#   2. a VERIFIED email matches an
#      account not yet bound       → bind it (ms_sub), then as 1.
#   3. nothing matches             → a sign-up ticket: the user picks a club and
#                                    a pending account is created for approval.
#
# "Verified" is the whole security argument for 2. With `common`, anyone can
# create their own tenant and put any address on a user in it, and the email
# claim will carry it — the "nOAuth" account-takeover pattern. So an address is
# trusted only when Microsoft vouches for it: a personal Microsoft account
# (whose email Microsoft itself verified), or a work account whose tenant has
# proven it owns the address's domain (the `xms_edov` claim, which has to be
# enabled as an optional claim on the app registration). Anything else can
# still sign in, but only into an account it was explicitly linked to from
# the settings page while signed in with a password.

MS_CLIENT_ID     = os.getenv("MS_CLIENT_ID", "")
MS_CLIENT_SECRET = os.getenv("MS_CLIENT_SECRET", "")
MS_AUTHORITY     = "https://login.microsoftonline.com/common"
MS_SCOPE         = "openid profile email"
MS_SIGNUP_TTL    = timedelta(minutes=30)
# The tenant every personal Microsoft account (outlook.com, hotmail.com…) signs
# in through. Its email claims are verified by Microsoft.
MS_CONSUMER_TID  = "9188040d-6c67-4c5b-b112-36a304b66dad"

_ms_jwks_client = None


def _ms_enabled() -> bool:
    return bool(MS_CLIENT_ID and MS_CLIENT_SECRET)


def _ms_signing_key(id_token: str):
    global _ms_jwks_client
    if _ms_jwks_client is None:
        _ms_jwks_client = jwt.PyJWKClient(f"{MS_AUTHORITY}/discovery/v2.0/keys",
                                          cache_keys=True)
    return _ms_jwks_client.get_signing_key_from_jwt(id_token).key


def _ms_verify_id_token(id_token: str, nonce: str) -> dict:
    try:
        claims = jwt.decode(id_token, _ms_signing_key(id_token), algorithms=["RS256"],
                            audience=MS_CLIENT_ID, options={"require": ["exp", "iat", "sub"]})
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=400, detail="Microsoft 回傳的身分驗證無效")
    # `common` signs for every tenant, so the issuer cannot be a fixed string;
    # it must name the very tenant the token says it is from.
    tid = claims.get("tid") or ""
    if claims.get("iss") != f"https://login.microsoftonline.com/{tid}/v2.0":
        raise HTTPException(status_code=400, detail="Microsoft 身分驗證的簽發者不符")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise HTTPException(status_code=400, detail="登入流程已失效，請重新登入")
    return claims


def _ms_exchange_code(code: str, code_verifier: str, redirect_uri: str, nonce: str) -> dict:
    """Code → validated id_token claims."""
    import urllib.error
    import urllib.parse
    import urllib.request
    data = urllib.parse.urlencode({
        "client_id": MS_CLIENT_ID, "client_secret": MS_CLIENT_SECRET,
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect_uri, "code_verifier": code_verifier, "scope": MS_SCOPE,
    }).encode()
    req = urllib.request.Request(f"{MS_AUTHORITY}/oauth2/v2.0/token", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            body = json.loads(res.read())
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read()).get("error_description", "")
        except Exception:
            desc = ""
        # Keep the AADSTS code and sentence; drop the trace / correlation ids.
        desc = desc.splitlines()[0].split(" Trace ID")[0] if desc else ""
        raise HTTPException(status_code=400,
                            detail="Microsoft 登入失敗" + (f"：{desc}" if desc else ""))
    except Exception:
        raise HTTPException(status_code=502, detail="無法連線到 Microsoft")
    if not body.get("id_token"):
        raise HTTPException(status_code=400, detail="Microsoft 沒有回傳身分資訊")
    return _ms_verify_id_token(body["id_token"], nonce)


def _ms_email_verified(claims: dict) -> Optional[str]:
    """The claim's email if Microsoft vouches for it, else None. See the note above."""
    email = (claims.get("email") or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return None
    if claims.get("tid") == MS_CONSUMER_TID:
        return email
    if claims.get("xms_edov") in (True, 1, "1", "true", "True"):
        return email
    return None


def _login_payload(username: str) -> dict:
    """The same body POST /api/auth/login returns."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT role, club_id, must_change_pw FROM users WHERE username=%s",
                        (username,))
            row = cur.fetchone()
    return {"result": "login", "token": make_token(username), "username": username,
            "role": row[0], "club_id": row[1], "must_change_pw": row[2]}


@app.get("/api/auth/microsoft/config")
def ms_config():
    """Whether the login page should offer the Microsoft button."""
    return {"enabled": _ms_enabled()}


@app.get("/api/auth/microsoft/authorize-url")
def ms_authorize_url(redirect_uri: str = Query(...), state: str = Query(...),
                     nonce: str = Query(...), code_challenge: str = Query(...)):
    """
    Built here so the client id lives in one place (this server's env). The
    Next.js route generated state / nonce / verifier and keeps them in a cookie.
    Microsoft itself checks redirect_uri against the app registration.
    """
    import urllib.parse
    if not _ms_enabled():
        raise HTTPException(status_code=503, detail="伺服器尚未設定 Microsoft 登入")
    q = urllib.parse.urlencode({
        "client_id": MS_CLIENT_ID, "response_type": "code", "response_mode": "query",
        "redirect_uri": redirect_uri, "scope": MS_SCOPE, "state": state, "nonce": nonce,
        "code_challenge": code_challenge, "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    return {"url": f"{MS_AUTHORITY}/oauth2/v2.0/authorize?{q}"}


class MsCallbackRequest(BaseModel):
    code:          str
    code_verifier: str
    nonce:         str
    redirect_uri:  str
    mode:          str = "login"     # "login" | "link"


@app.post("/api/auth/microsoft/callback")
def ms_callback(req: MsCallbackRequest, request: Request):
    """
    Returns one of:
      {"result": "login", "token", ...}  — signed in (same shape as /api/auth/login)
      {"result": "pending"}              — account exists but awaits approval
      {"result": "signup", "ticket", "name", "email"}  — no account yet
      {"result": "linked"}               — mode=link: bound to the signed-in user
    """
    if not _ms_enabled():
        raise HTTPException(status_code=503, detail="伺服器尚未設定 Microsoft 登入")
    claims = _ms_exchange_code(req.code, req.code_verifier, req.redirect_uri, req.nonce)
    sub = claims["sub"]
    email = _ms_email_verified(claims)

    if req.mode == "link":
        # Explicit linking from the settings page, by someone already signed in
        # — the path for a Microsoft account whose email cannot be verified, or
        # that differs from the one on file.
        auth = request.headers.get("authorization") or ""
        if not auth.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="請先登入再連結 Microsoft 帳號")
        username = decode_token(auth[7:].strip())
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT username FROM users WHERE ms_sub=%s", (sub,))
                owner = cur.fetchone()
                if owner and owner[0] != username:
                    raise HTTPException(status_code=409,
                                        detail="這個 Microsoft 帳號已經連結到另一個使用者")
                cur.execute("UPDATE users SET ms_sub=%s WHERE username=%s", (sub, username))
                # Fill in a missing email from a verified claim, if no one has it.
                if email:
                    cur.execute(
                        "UPDATE users SET email=%s WHERE username=%s AND email IS NULL"
                        " AND NOT EXISTS (SELECT 1 FROM users WHERE lower(email)=%s)",
                        (email, username, email))
        return {"result": "linked"}

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT username, status FROM users WHERE ms_sub=%s", (sub,))
            row = cur.fetchone()
            if row is None and email:
                cur.execute("SELECT username, status, ms_sub FROM users WHERE lower(email)=%s",
                            (email,))
                hit = cur.fetchone()
                if hit and hit[2]:
                    raise HTTPException(
                        status_code=409,
                        detail="這個 Email 的帳號已經連結了另一個 Microsoft 帳號，請改用那個帳號登入")
                if hit:
                    cur.execute("UPDATE users SET ms_sub=%s WHERE username=%s", (sub, hit[0]))
                    row = hit[:2]
            elif row is None:
                # An unverified address that is on file is not proof of anything,
                # but it is a strong hint the person has an account: say so,
                # rather than walking them into a duplicate sign-up.
                claimed = (claims.get("email") or "").strip().lower()
                if claimed:
                    cur.execute("SELECT 1 FROM users WHERE lower(email)=%s", (claimed,))
                    if cur.fetchone():
                        raise HTTPException(
                            status_code=409,
                            detail="無法確認這個 Microsoft 帳號的 Email。若你已有帳號，"
                                   "請先用帳號密碼登入，再到「設定」連結 Microsoft 帳號")

    if row is not None:
        if row[1] == "pending":
            return {"result": "pending"}
        return _login_payload(row[0])

    now = datetime.now(timezone.utc)
    ticket = jwt.encode({"typ": "ms_signup", "sub": sub, "email": email or "",
                         "name": claims.get("name") or "", "iat": now,
                         "exp": now + MS_SIGNUP_TTL}, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return {"result": "signup", "ticket": ticket,
            "name": claims.get("name") or "", "email": email or ""}


class MsRegisterRequest(BaseModel):
    ticket:  str
    name_en: str
    name_zh: str
    club_id: Optional[int] = None


@app.post("/api/auth/microsoft/register")
def ms_register(req: MsRegisterRequest):
    """
    Finish a Microsoft sign-up: a pending account, no password, bound to the
    Microsoft identity in the ticket. Approval works exactly like the
    password self-registration.
    """
    try:
        t = jwt.decode(req.ticket, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=400, detail="註冊連結已失效，請重新用 Microsoft 登入")
    if t.get("typ") != "ms_signup":
        raise HTTPException(status_code=400, detail="註冊連結無效")
    name_en, name_zh = req.name_en.strip(), req.name_zh.strip()
    if not name_en:
        raise HTTPException(status_code=400, detail="請輸入英文姓名")
    if not name_zh:
        raise HTTPException(status_code=400, detail="請輸入中文姓名")
    # Club is optional, as in register(): a club-less request is reviewed by
    # system admins, who assign the club and role on approval.
    email = t.get("email") or None

    # Username from the email's local part, or the English name; made unique
    # the same way the bulk import does.
    base = re.sub(r"[^a-z0-9]", "", (email or "").split("@")[0].lower()) \
        or re.sub(r"[^a-z0-9]", "", name_en.lower())
    base = (base if len(base) >= 3 else (base + "member"))[:20]
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                _check_register_club(cur, req.club_id)
                cur.execute("SELECT 1 FROM users WHERE ms_sub=%s", (t["sub"],))
                if cur.fetchone():
                    raise HTTPException(status_code=400,
                                        detail="這個 Microsoft 帳號已經申請過了，請等待審核")
                username, i = base, 2
                cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
                while cur.fetchone():
                    username = f"{base}{i}"
                    i += 1
                    cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
                cur.execute(
                    "INSERT INTO users (username, password_hash, name_en, name_zh, role,"
                    " club_id, status, email, ms_sub)"
                    " VALUES (%s, '', %s, %s, 'club_member', %s, 'pending', %s, %s)",
                    (username, name_en, name_zh, req.club_id, email, t["sub"]))
                _ensure_membership(cur, username)
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="這個 Email 已有帳號，請先用帳號密碼登入後在「設定」連結")
    return {"ok": True, "pending": True, "username": username,
            "message": _pending_message(req.club_id)}


# ------------------------------------------------------------------ my profile
class MyRoleItem(BaseModel):
    club_id: int
    role:    str


class ProfileUpdateRequest(BaseModel):
    name_en: str
    name_zh: str
    level:   Optional[str] = None
    email:   Optional[str] = None               # "" clears it; managers only
    roles:   Optional[List[MyRoleItem]] = None  # own role in own clubs


def _manages_something(cur, username: str) -> bool:
    """A system admin, or a club admin in at least one club."""
    cur.execute("SELECT role = 'system_admin' OR EXISTS (SELECT 1 FROM club_memberships m"
                " WHERE m.username = u.username AND m.role = 'club_admin')"
                " FROM users u WHERE u.username=%s", (username,))
    row = cur.fetchone()
    return bool(row and row[0])


@app.get("/api/me")
def get_my_profile(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.username, u.name_zh, u.name_en, u.email, u.level,"
                " u.ms_sub IS NOT NULL, u.password_hash <> ''"
                " FROM users u WHERE u.username=%s",
                (user["username"],))
            r = cur.fetchone()
            cur.execute("SELECT m.club_id, c.name, m.role FROM club_memberships m"
                        " JOIN clubs c ON c.id = m.club_id WHERE m.username=%s"
                        " ORDER BY lower(c.name)", (user["username"],))
            ms = [{"clubId": x[0], "clubName": x[1], "role": x[2]} for x in cur.fetchall()]
            cur.execute("SELECT name FROM clubs WHERE id=%s", (user["club_id"],))
            club_name = (cur.fetchone() or [""])[0]
            can_email = _manages_something(cur, user["username"])
    # role / club are the CURRENT club's; `memberships` lists all of them.
    return {"username": r[0], "nameZh": r[1] or "", "nameEn": r[2] or "",
            "email": r[3] or "", "level": r[4] or "", "role": user["role"],
            "clubId": user["club_id"], "clubName": club_name or "",
            "memberships": ms, "canEditEmail": can_email,
            "microsoftLinked": r[5], "hasPassword": r[6],
            "microsoftEnabled": _ms_enabled()}


@app.put("/api/me")
def update_my_profile(req: ProfileUpdateRequest, user: dict = Depends(get_current_user)):
    """
    Your own profile. Anyone: name, education level, and stepping down in a
    club you belong to (club_admin -> club_member only; promotion, and the
    system-admin role, are granted by admins). Email only for managers (a
    system admin, or a club admin somewhere): it is what a first Microsoft
    sign-in matches on, so a member who could set any address could take
    over someone else's sign-in. Which clubs you belong to stays with admins.
    """
    name_en, name_zh = req.name_en.strip(), req.name_zh.strip()
    if not name_en or not name_zh:
        raise HTTPException(status_code=400, detail="請提供中英文姓名")
    for item in req.roles or []:
        if item.role not in ("club_admin", "club_member"):
            raise HTTPException(status_code=400, detail="角色只能是「一般會員」或「分會管理員」")
    me = user["username"]
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE users SET name_en=%s, name_zh=%s WHERE username=%s",
                            (name_en[:100], name_zh[:100], me))
                if req.level is not None:
                    cur.execute("UPDATE users SET level=%s WHERE username=%s",
                                ((req.level.strip() or "TM")[:20], me))
                if req.email is not None:
                    if not _manages_something(cur, me):
                        raise HTTPException(status_code=403,
                                            detail="Email 需由管理員修改，請聯絡分會管理員")
                    cur.execute("UPDATE users SET email=%s WHERE username=%s",
                                (_normalize_email(req.email), me))
                if req.roles:
                    mine = _memberships(cur, me)
                    for item in req.roles:
                        if item.club_id not in mine:
                            raise HTTPException(status_code=403, detail="只能修改自己所屬分會的角色")
                        if item.role == "club_admin" and mine[item.club_id] != "club_admin":
                            raise HTTPException(status_code=403,
                                                detail="不能把自己升為分會管理員，請聯絡分會管理員")
                        cur.execute("UPDATE club_memberships SET role=%s"
                                    " WHERE username=%s AND club_id=%s",
                                    (item.role, me, item.club_id))
                    _sync_primary(cur, me)
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="此 Email 已被其他帳號使用")
    return {"ok": True}


@app.delete("/api/me/microsoft")
def unlink_my_microsoft(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash <> '' FROM users WHERE username=%s",
                        (user["username"],))
            if not cur.fetchone()[0]:
                # Unlinking would leave no way to sign in at all.
                raise HTTPException(status_code=400,
                                    detail="你的帳號還沒有密碼，請先設定密碼再解除連結")
            cur.execute("UPDATE users SET ms_sub=NULL WHERE username=%s", (user["username"],))
    return {"ok": True}


# ------------------------------------------------------------------ agenda
@app.get("/api/agendas")
def list_agendas(
    date:      str = None,
    date_from: str = None,
    date_to:   str = None,
    page:      int = 1,
    limit:     int = 10,
    club_id:   Optional[int] = Query(default=None),
    full:      int = 0,
    order:     str = None,
    user:      dict = Depends(get_current_user),
):
    """List agendas.

    `full=1`   → each item also carries its whole `data` JSONB, so a caller that
                 needs several agendas at once (e.g. the role-planning matrix)
                 does not have to issue one GET per agenda.
    `order=date` → sort by meeting_date instead of updated_at, for callers that
                 present a chronological window of meetings.
    `order=date_asc` → same, but oldest-first — for callers that need "the next
                 meeting after X" via date_from + limit=1.
    `date_from` / `date_to` → inclusive meeting_date range. Agendas with no
                 meeting_date are excluded once either bound is given, since they
                 cannot be placed on a timeline.
    """
    import math
    offset = (page - 1) * limit
    with get_db() as conn:
        with conn.cursor() as cur:
            where  = "WHERE 1=1"
            params: list = []
            if date:
                where += " AND meeting_date = %s"
                params.append(date)
            if date_from:
                where += " AND meeting_date >= %s"
                params.append(date_from)
            if date_to:
                where += " AND meeting_date <= %s"
                params.append(date_to)
            if user["role"] != "system_admin":
                # Non-system_admin only sees their own club's agendas
                where += " AND club_id = %s"
                params.append(user["club_id"])
            elif club_id is not None:
                # system_admin with club filter
                where += " AND club_id = %s"
                params.append(club_id)
            cur.execute(f"SELECT COUNT(*) FROM agendas {where}", params)
            total = cur.fetchone()[0]
            order_by = (
                "meeting_date DESC NULLS LAST, id DESC" if order == "date"
                else "meeting_date ASC NULLS LAST, id ASC" if order == "date_asc"
                else "updated_at DESC"
            )
            cur.execute(
                f"SELECT a.id, a.data, a.updated_at, a.club_id, c.name"
                f" FROM agendas a LEFT JOIN clubs c ON c.id = a.club_id {where}"
                f" ORDER BY {order_by} LIMIT %s OFFSET %s",
                params + [limit, offset],
            )
            rows = cur.fetchall()
    items = []
    for r in rows:
        d = parse_jsonb(r[1])
        item = {
            "id":           r[0],
            "meetingDate":  d.get("meetingDate", ""),
            "meetingNo":    d.get("meetingNo", ""),
            "meetingTheme": d.get("meetingTheme", ""),
            "updatedAt":    r[2].isoformat() if r[2] else "",
            "clubId":       r[3],
            "clubName":     r[4],
        }
        if full:
            item["data"] = d
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page":  page,
        "pages": math.ceil(total / limit) if total else 1,
    }


@app.post("/api/agendas")
def create_agenda(req: AgendaSaveRequest, user: dict = Depends(require_club_admin_or_above)):
    meeting_date = req.data.get("meetingDate") or None
    # club_admin: forced to their own club; system_admin: uses provided club_id
    club_id = user["club_id"] if user["role"] == "club_admin" else req.club_id
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agendas (username, data, meeting_date, club_id)"
                " VALUES (%s, %s::jsonb, %s, %s) RETURNING id",
                (user["username"], json.dumps(req.data), meeting_date, club_id),
            )
            new_id = cur.fetchone()[0]
    return {"id": new_id}


@app.put("/api/agendas/{agenda_id}")
def update_agenda(
    agenda_id: int,
    req: AgendaSaveRequest,
    user: dict = Depends(require_club_admin_or_above),
):
    meeting_date = req.data.get("meetingDate") or None
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "system_admin":
                cur.execute(
                    "UPDATE agendas SET data=%s::jsonb, meeting_date=%s, updated_at=NOW()"
                    " WHERE id=%s",
                    (json.dumps(req.data), meeting_date, agenda_id),
                )
            else:
                cur.execute(
                    "UPDATE agendas SET data=%s::jsonb, meeting_date=%s, updated_at=NOW()"
                    " WHERE id=%s AND club_id=%s",
                    (json.dumps(req.data), meeting_date, agenda_id, user["club_id"]),
                )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此議程或無權限修改")
    return {"ok": True}


@app.get("/api/agendas/{agenda_id}")
def get_agenda(agenda_id: int, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT data, club_id FROM agendas WHERE id = %s", (agenda_id,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="找不到此議程")
    if user["role"] != "system_admin" and row[1] != user["club_id"]:
        raise HTTPException(status_code=403, detail="無權限存取此議程")
    result = parse_jsonb(row[0])
    result["_clubId"] = row[1]   # consumed by the editor to restore the club picker
    return result


@app.delete("/api/agendas/{agenda_id}")
def delete_agenda(agenda_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "system_admin":
                cur.execute("DELETE FROM agendas WHERE id=%s", (agenda_id,))
            else:
                cur.execute(
                    "DELETE FROM agendas WHERE id=%s AND club_id=%s",
                    (agenda_id, user["club_id"]),
                )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此議程或無權限刪除")
    return {"ok": True}


# ------------------------------------------------------------------ clubs

# Branding/template columns returned to the frontend and used for agenda rendering.
_CLUB_COLS = (
    "id, name, name_zh, name_en, charter_no, founded_date, fee,"
    " logo_url, fb_qr_url, line_qr_url, template_key, settings"
)


def _club_row_to_dict(r):
    return {
        "id": r[0],
        "name": r[1],
        "name_zh": r[2],
        "name_en": r[3],
        "charter_no": r[4],
        "founded_date": r[5],
        "fee": r[6],
        "logo_url": r[7],
        "fb_qr_url": r[8],
        "line_qr_url": r[9],
        "template_key": r[10] or "standard",
        "settings": r[11] or {},
    }


@app.get("/api/clubs")
def list_clubs():
    """Public endpoint — club info is not sensitive; register form uses id/name,
    agenda generator uses the branding/template fields."""
    with get_db() as conn:
        with conn.cursor() as cur:
            # Alphabetical: every club picker in the app is filled from this
            # list, in this order.
            cur.execute(f"SELECT {_CLUB_COLS} FROM clubs ORDER BY lower(name), id")
            rows = cur.fetchall()
    return [_club_row_to_dict(r) for r in rows]


@app.post("/api/clubs")
def create_club(req: ClubRequest, user: dict = Depends(require_system_admin)):
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="分會名稱不得為空")
    settings_json = json.dumps(req.settings) if req.settings is not None else "{}"
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO clubs"
                    " (name, name_zh, name_en, charter_no, founded_date, fee,"
                    "  logo_url, fb_qr_url, line_qr_url, template_key, settings)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING id",
                    (
                        req.name.strip(), req.name_zh, req.name_en, req.charter_no,
                        req.founded_date, req.fee,
                        req.logo_url, req.fb_qr_url, req.line_qr_url,
                        req.template_key or "standard", settings_json,
                    ),
                )
                new_id = cur.fetchone()[0]
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="分會名稱已存在")
    return {"id": new_id}


@app.put("/api/clubs/{club_id}")
def update_club(club_id: int, req: ClubRequest, user: dict = Depends(require_club_admin_or_above)):
    # A club admin edits their own club only; creating and deleting clubs
    # stay with system admins.
    _social_scope(user, club_id)
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="分會名稱不得為空")
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT settings, name, name_zh, name_en FROM clubs WHERE id=%s FOR UPDATE", (club_id,))
                was = cur.fetchone() or [None] * 4
                before = parse_jsonb(was[0])
                # A club's emails carry its name, so it cannot take another's.
                had = {(n or "").strip().lower() for n in was[1:]}
                new = {(n or "").strip().lower() for n in (req.name, req.name_zh, req.name_en)} - had - {""}
                cur.execute("SELECT 1 FROM clubs WHERE id<>%s AND (lower(trim(name)) = ANY(%s)"
                            " OR lower(trim(name_zh)) = ANY(%s) OR lower(trim(name_en)) = ANY(%s)) LIMIT 1",
                            (club_id, list(new), list(new), list(new)))
                if cur.fetchone():
                    raise HTTPException(status_code=400, detail="分會名稱已存在")
                # This is a full replace from a page that may have been open a
                # while; the agenda templates have their own endpoint below, so
                # whatever this request carries for them is ignored.
                settings = {k: v for k, v in (req.settings or {}).items()
                            if k not in AGENDA_TEMPLATE_SETTINGS}
                settings.update({k: before[k] for k in AGENDA_TEMPLATE_SETTINGS if k in before})
                settings_json = json.dumps(settings)
                cur.execute(
                    "UPDATE clubs SET"
                    " name=%s, name_zh=%s, name_en=%s, charter_no=%s, founded_date=%s, fee=%s,"
                    " logo_url=%s, fb_qr_url=%s, line_qr_url=%s,"
                    " template_key=COALESCE(%s, template_key), settings=%s::jsonb"
                    " WHERE id=%s",
                    (
                        req.name.strip(), req.name_zh, req.name_en, req.charter_no,
                        req.founded_date, req.fee,
                        req.logo_url, req.fb_qr_url, req.line_qr_url,
                        req.template_key or None, settings_json, club_id,
                    ),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="找不到此分會")
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="分會名稱已存在")
    return {"ok": True}


# The club's agenda templates (lib/clubTemplates.js). The default one is the
# club's template_key plus its uploaded Word files — Chinese and English
# meetings each have their own; `agenda_templates` lists the extra named ones,
# with one Word file each. A meeting whose template has a Word file gets PDF /
# JPG in that layout too (see /api/word-render); removing it puts them back on
# the web layout.
WORD_TEMPLATE_KEYS = ("word_template_url", "word_template_url_en")
AGENDA_TEMPLATE_SETTINGS = (*WORD_TEMPLATE_KEYS, "agenda_templates", "agenda_template_name")
_AGENDA_TEMPLATES_MAX = 20


def _delete_club_file(club_id: int, url: Optional[str]):
    """Delete one of this club's R2 files. Anything else — another club's, or
    not in our bucket — is left alone. Best effort: the setting is already gone."""
    key = _store_key(url)
    if not key or not key.startswith(f"media/clubs/{club_id}/"):
        return
    try:
        _store_delete(key)
    except Exception:
        pass


def _extra_agenda_templates(settings: Optional[dict]) -> list:
    return [t for t in (settings or {}).get("agenda_templates") or []
            if isinstance(t, dict) and t.get("id")]


def _agenda_template_key(data: dict, club_key: Optional[str], settings: Optional[dict]) -> str:
    """The web layout an agenda uses: its own template's, else the club default's
    (clubForTemplate in lib/clubTemplates.js)."""
    tid = (data or {}).get("templateId")
    for t in _extra_agenda_templates(settings):
        if tid and t["id"] == tid:
            return t.get("template_key") or "standard"
    return club_key or "standard"


def _drop_replaced_word_templates(club_id: int, before: dict, after: dict):
    """Delete the Word files `before` used and `after` no longer does."""
    def files(settings):
        urls = [(settings or {}).get(k) for k in WORD_TEMPLATE_KEYS]
        urls += [t.get("word_template_url") for t in _extra_agenda_templates(settings)]
        return [u for u in urls if u]
    kept = set(files(after))
    for old in dict.fromkeys(files(before)):
        if old not in kept:
            _delete_club_file(club_id, old)


class AgendaTemplateItem(BaseModel):
    id: Optional[str] = None                     # extra templates; absent = a new one
    name: str
    template_key: str = "standard"
    word_template_url: Optional[str] = None
    word_template_url_en: Optional[str] = None   # the default template only


class AgendaTemplatesRequest(BaseModel):
    default: AgendaTemplateItem
    templates: List[AgendaTemplateItem] = []


@app.put("/api/clubs/{club_id}/agenda-templates")
def save_agenda_templates(club_id: int, req: AgendaTemplatesRequest,
                          user: dict = Depends(require_club_admin_or_above)):
    """
    Replace a club's agenda templates: the default one and the extra named
    ones. Files are uploaded first (POST /api/upload/presign); the ones no
    longer used are deleted. An extra template keeps its id, because agendas
    refer to it; agendas on a removed one fall back to the default.
    """
    _social_scope(user, club_id)   # a club admin: their own club only
    if len(req.templates) > _AGENDA_TEMPLATES_MAX:
        raise HTTPException(status_code=400, detail=f"版型最多 {_AGENDA_TEMPLATES_MAX} 個")
    names = set()
    for t in [req.default, *req.templates]:
        t.name = t.name.strip()
        if not t.name:
            raise HTTPException(status_code=400, detail="版型名稱不得為空")
        if len(t.name) > 40:
            raise HTTPException(status_code=400, detail="版型名稱最多 40 個字")
        if t.name in names:
            raise HTTPException(status_code=400, detail=f"版型名稱「{t.name}」重複了")
        names.add(t.name)
        if t.template_key not in _TEMPLATE_KEYS:
            raise HTTPException(status_code=400, detail="網頁版型只能是 " + "、".join(_TEMPLATE_KEYS))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT settings FROM clubs WHERE id=%s FOR UPDATE", (club_id,))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="找不到此分會")
            before = parse_jsonb(row[0])
            current = {before.get(k) for k in WORD_TEMPLATE_KEYS}
            current |= {t.get("word_template_url") for t in _extra_agenda_templates(before)}

            def word(url):
                # Already in use here, or a file uploaded under this club — not
                # an address of the caller's choosing.
                if not url or url in current:
                    return url or None
                key = _store_key(url) or ""
                if not key.startswith(f"media/clubs/{club_id}/") or not key.lower().endswith(".docx"):
                    raise HTTPException(status_code=400, detail="Word 範本必須是上傳到本分會的 .docx 檔")
                return url

            extras, seen = [], set()
            for t in req.templates:
                tid = t.id or ""
                if not re.fullmatch(r"t[a-z0-9]{3,20}", tid) or tid in seen:
                    tid = "t" + uuid.uuid4().hex[:10]
                seen.add(tid)
                extras.append({"id": tid, "name": t.name, "template_key": t.template_key,
                               "word_template_url": word(t.word_template_url)})
            managed = {
                "agenda_template_name": req.default.name,
                "word_template_url": word(req.default.word_template_url),
                "word_template_url_en": word(req.default.word_template_url_en),
                "agenda_templates": extras,
            }
            cur.execute("UPDATE clubs SET template_key=%s,"
                        " settings=COALESCE(settings,'{}'::jsonb) || %s::jsonb WHERE id=%s",
                        (req.default.template_key, json.dumps(managed), club_id))
    _drop_replaced_word_templates(club_id, before, managed)
    return {"ok": True, "templates": extras}


@app.delete("/api/clubs/{club_id}")
def delete_club(club_id: int, user: dict = Depends(require_system_admin)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clubs WHERE id=%s", (club_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此分會")
    return {"ok": True}


# ------------------------------------------------------------------ users
@app.post("/api/users")
def create_user(req: UserCreateRequest, user: dict = Depends(require_club_admin_or_above)):
    """club_admin or system_admin can create users directly (no invite code required)."""
    if len(req.username) < 3:
        raise HTTPException(status_code=400, detail="帳號至少需要 3 個字元")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="密碼至少需要 6 個字元")
    if not req.name_en.strip():
        raise HTTPException(status_code=400, detail="請輸入英文姓名")
    if not req.name_zh.strip():
        raise HTTPException(status_code=400, detail="請輸入中文姓名")
    if user["role"] == "club_admin":
        # club_admin: forced to their own club, role fixed to club_member
        role    = "club_member"
        club_id = user["club_id"]
    else:
        valid_roles = ("system_admin", "club_admin", "club_member")
        if req.role not in valid_roles:
            raise HTTPException(status_code=400, detail="無效的角色")
        role    = req.role
        club_id = req.club_id
    password_hash = bcrypt.hashpw(req.password.encode(), bcrypt.gensalt()).decode()
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, password_hash, name_en, name_zh, role, club_id, level, must_change_pw)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, true)",
                    (req.username.strip(), password_hash,
                     req.name_en.strip(), req.name_zh.strip(),
                     role, club_id,
                     req.level.strip() or "TM"),
                )
                _ensure_membership(cur, req.username.strip())
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="帳號已存在")
    return {"ok": True}


@app.post("/api/users/bulk")
def create_users_bulk(req: BulkMemberRequest, user: dict = Depends(require_club_admin_or_above)):
    """Bulk-create club_member accounts; usernames are auto-generated from name_en."""
    club_id = user["club_id"] if user["role"] == "club_admin" else req.club_id
    if not club_id:
        raise HTTPException(status_code=400, detail="請先選擇分會")
    default_pw = (req.default_password or "Toastmasters1").strip()
    if len(default_pw) < 6:
        raise HTTPException(status_code=400, detail="預設密碼至少需要 6 個字元")
    password_hash = bcrypt.hashpw(default_pw.encode(), bcrypt.gensalt()).decode()

    results = []
    with get_db() as conn:
        with conn.cursor() as cur:
            for m in req.members:
                name_zh = m.name_zh.strip()
                name_en = m.name_en.strip()
                level   = m.level.strip() or "TM"
                if not name_zh or not name_en:
                    results.append({"nameZh": name_zh or name_en or "?", "ok": False, "error": "姓名不完整"})
                    continue
                # Auto-generate unique username from name_en
                base = re.sub(r"[^a-z0-9]", "", name_en.lower())
                if len(base) < 3:
                    base = base + re.sub(r"[^a-z]", "", name_zh.lower())
                base = (base or "member")[:20]
                username = base
                cur.execute("SELECT 1 FROM users WHERE username = %s", (username,))
                i = 2
                while cur.fetchone():
                    username = f"{base}{i}"
                    cur.execute("SELECT 1 FROM users WHERE username = %s", (username,))
                    i += 1
                cur.execute(
                    "INSERT INTO users (username, password_hash, name_en, name_zh, role, club_id, level, must_change_pw)"
                    " VALUES (%s, %s, %s, %s, 'club_member', %s, %s, true)",
                    (username, password_hash, name_en, name_zh, club_id, level),
                )
                _ensure_membership(cur, username)
                results.append({"nameZh": name_zh, "nameEn": name_en, "username": username, "ok": True})
    return {"results": results, "defaultPassword": default_pw}


@app.get("/api/users")
def list_users(
    club_id: Optional[int] = Query(default=None),
    user: dict = Depends(get_current_user),
):
    """
    One row per person.

    A club view — a club admin's or member's current club, or a system admin's
    ?club_id= — lists that club's members, with `role` being the role IN THAT
    CLUB. A system admin's unfiltered view lists everyone with their primary
    club and role. Either way each row carries all of the person's
    memberships, so a multi-club member's other clubs are visible.
    """
    scope = club_id if user["role"] == "system_admin" else user["club_id"]
    if scope is None and user["role"] != "system_admin":
        return []
    cols = ("u.username, u.name_en, u.name_zh, u.role, u.club_id, u.level,"
            " u.created_at, u.status, u.email, u.ms_sub IS NOT NULL, u.verify_email")
    with get_db() as conn:
        with conn.cursor() as cur:
            if scope is not None:
                cur.execute(f"SELECT {cols}, m.role FROM club_memberships m"
                            " JOIN users u ON u.username = m.username"
                            " WHERE m.club_id = %s ORDER BY u.status, u.created_at", (scope,))
            else:
                cur.execute(f"SELECT {cols}, NULL FROM users u ORDER BY u.status, u.created_at")
            rows = cur.fetchall()
            cur.execute("SELECT m.username, m.club_id, c.name, m.role FROM club_memberships m"
                        " JOIN clubs c ON c.id = m.club_id"
                        " WHERE m.username = ANY(%s) ORDER BY lower(c.name)",
                        ([r[0] for r in rows],))
            by_user: dict = {}
            names: dict = {}
            for un, cid, cname, mrole in cur.fetchall():
                by_user.setdefault(un, []).append({"clubId": cid, "clubName": cname, "role": mrole})
                names[cid] = cname
            if scope is not None and scope not in names:
                cur.execute("SELECT name FROM clubs WHERE id=%s", (scope,))
                names[scope] = (cur.fetchone() or [""])[0]

    def row_out(r):
        cid = scope if scope is not None else r[4]
        return {
            "username":  r[0],
            "nameEn":    r[1],
            "nameZh":    r[2],
            # A system admin is one everywhere; anyone else: their role here.
            "role":      "system_admin" if r[3] == "system_admin" else (r[11] or r[3]),
            "clubId":    cid,
            "clubName":  names.get(cid, "") if cid is not None else "",
            "level":     r[5],
            "createdAt": r[6].isoformat() if r[6] else "",
            "status":    r[7],
            "email":     r[8] or "",
            "microsoftLinked": r[9],
            # Signed up by email and has not opened the link yet.
            "verifyEmail": (r[10] or "") if r[7] == "pending" else "",
            "memberships": by_user.get(r[0], []),
        }
    return [row_out(r) for r in rows]


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_email(raw: Optional[str]) -> Optional[str]:
    """'' → None (cleared); otherwise trimmed and lowercased, or 400."""
    email = (raw or "").strip().lower()
    if not email:
        return None
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Email 格式不正確")
    return email


@app.put("/api/users/{username}")
def update_user(username: str, req: UserUpdateRequest, user: dict = Depends(get_current_user)):
    if user["role"] == "club_member":
        raise HTTPException(status_code=403, detail="權限不足")

    try:
        return _update_user(username, req, user)
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="此 Email 已被其他帳號使用")


def _update_user(username: str, req: UserUpdateRequest, user: dict):
    # Email is admin-set on purpose (members cannot edit their own): it is what
    # a first Microsoft sign-in matches on, so letting anyone claim any address
    # would let them squat on someone else's sign-in.
    if user["role"] == "club_admin":
        # club_admin: members of their current club — themselves included —
        # name / level / email, and their role IN THIS CLUB (club_member ⇄
        # club_admin). Never a system admin's role, never another club's.
        name_en = (req.name_en or "").strip()
        name_zh = (req.name_zh or "").strip()
        level   = (req.level   or "TM").strip()
        if not name_en or not name_zh:
            raise HTTPException(status_code=400, detail="請提供中英文姓名")
        if req.role is not None and req.role not in ("club_admin", "club_member"):
            raise HTTPException(status_code=400, detail="分會管理員只能設定「一般會員」或「分會管理員」")
        set_email = req.email is not None
        email = _normalize_email(req.email) if set_email else None
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT u.role FROM club_memberships m JOIN users u USING (username)"
                            " WHERE m.username=%s AND m.club_id=%s", (username, user["club_id"]))
                target = cur.fetchone()
                if target is None:
                    raise HTTPException(status_code=404, detail="找不到此用戶或無權限修改")
                if set_email and username != user["username"] and _manages_something(cur, username):
                    # Password resets go to this address: changing another
                    # admin's would be a way into their account.
                    cur.execute("SELECT lower(email) FROM users WHERE username=%s", (username,))
                    if cur.fetchone()[0] != email:
                        raise HTTPException(status_code=403, detail="其他管理員的 Email 要由本人或系統管理員修改")
                cur.execute(
                    "UPDATE users SET name_en=%s, name_zh=%s, level=%s,"
                    " email=CASE WHEN %s THEN %s ELSE email END WHERE username=%s",
                    (name_en, name_zh, level, set_email, email, username),
                )
                if req.role is not None:
                    if target[0] == "system_admin":
                        raise HTTPException(status_code=400, detail="系統管理員的角色不能在這裡修改")
                    cur.execute("UPDATE club_memberships SET role=%s WHERE username=%s AND club_id=%s",
                                (req.role, username, user["club_id"]))
                    _sync_primary(cur, username)
        return {"ok": True}

    # system_admin: partial update — only update fields that were explicitly provided
    if username == "admin" and req.role is not None and req.role != "system_admin":
        raise HTTPException(status_code=400, detail="admin 帳號的角色不可變更")
    valid_roles = ("system_admin", "club_admin", "club_member")
    if req.role is not None and req.role not in valid_roles:
        raise HTTPException(status_code=400, detail=f"無效的角色，請使用：{', '.join(valid_roles)}")

    # Detect which fields were explicitly provided (handles club_id=null for unassign)
    try:
        in_fields = req.model_fields_set          # Pydantic v2
    except AttributeError:
        in_fields = req.__fields_set__             # Pydantic v1

    set_clauses: list = []
    values:      list = []
    if req.role is not None:
        set_clauses.append("role = %s");    values.append(req.role)
    if "club_id" in in_fields:              # allow explicit null to unassign club
        set_clauses.append("club_id = %s"); values.append(req.club_id)
    if req.level is not None:
        set_clauses.append("level = %s");   values.append(req.level.strip() or "TM")
    if req.name_en is not None:
        set_clauses.append("name_en = %s"); values.append(req.name_en.strip())
    if req.name_zh is not None:
        set_clauses.append("name_zh = %s"); values.append(req.name_zh.strip())
    if req.email is not None:
        set_clauses.append("email = %s");   values.append(_normalize_email(req.email))

    if not set_clauses:
        return {"ok": True}  # nothing to update

    values.append(username)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE users SET {', '.join(set_clauses)} WHERE username=%s",
                values,
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此使用者")
            # role / club_id here mean the PRIMARY club and the role there.
            # Other memberships are managed with PUT /users/{u}/memberships.
            if req.role is not None or "club_id" in in_fields:
                _ensure_membership(cur, username)
    return {"ok": True}


@app.put("/api/users/{username}/reset-password")
def reset_password(username: str, req: ResetPasswordRequest, user: dict = Depends(require_club_admin_or_above)):
    """system_admin/club_admin sets a new temporary password for another user.
    Mirrors create_user's must_change_pw=true so the affected user is forced
    through the existing self-service change-password flow on next login."""
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密碼至少需要 6 個字元")
    new_hash = bcrypt.hashpw(req.new_password.encode(), bcrypt.gensalt()).decode()
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "club_admin":
                # club_admin 只能重設「目前分會」一般會員的密碼，不可動其他管理員帳號
                cur.execute(
                    """UPDATE users SET password_hash=%s, must_change_pw=true
                       WHERE username=%s AND role <> 'system_admin'
                         AND EXISTS (SELECT 1 FROM club_memberships m
                                     WHERE m.username = users.username AND m.club_id = %s
                                       AND m.role = 'club_member')""",
                    (new_hash, username, user["club_id"]),
                )
            else:
                cur.execute(
                    "UPDATE users SET password_hash=%s, must_change_pw=true WHERE username=%s",
                    (new_hash, username),
                )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此使用者或無權限重設密碼")
    return {"ok": True}


class ApproveRequest(BaseModel):
    role:    Optional[str] = None
    club_id: Optional[int] = None


@app.put("/api/users/{username}/approve")
def approve_user(username: str, req: Optional[ApproveRequest] = None,
                 user: dict = Depends(require_club_admin_or_above)):
    """
    Approve a pending self-registration: set status = 'active'.

    club_admin approves as-is (club_member in their own club; the body is
    ignored). system_admin may send {role, club_id} to assign them in the
    same step — that is how a club-less registration gets placed. Fields
    left out of the body keep what the registrant chose.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "club_admin":
                cur.execute(
                    "UPDATE users SET status='active'"
                    " WHERE username=%s AND status='pending'"
                    " AND EXISTS (SELECT 1 FROM club_memberships m"
                    "             WHERE m.username = users.username AND m.club_id = %s)",
                    (username, user["club_id"]),
                )
                approved = cur.rowcount
            else:  # system_admin
                cur.execute(
                    "SELECT role, club_id FROM users WHERE username=%s AND status='pending'",
                    (username,),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="找不到此待審核用戶或無權限")
                fields = (getattr(req, "model_fields_set", None)       # Pydantic v2
                          or getattr(req, "__fields_set__", set())) if req else set()
                role    = req.role if req and req.role is not None else row[0]
                club_id = req.club_id if "club_id" in fields else row[1]
                if role not in ("system_admin", "club_admin", "club_member"):
                    raise HTTPException(status_code=400, detail="無效的角色")
                # A club_admin's every permission is scoped by club_id.
                if role == "club_admin" and club_id is None:
                    raise HTTPException(status_code=400, detail="分會管理員必須指定所屬分會")
                if club_id is not None:
                    cur.execute("SELECT 1 FROM clubs WHERE id=%s", (club_id,))
                    if not cur.fetchone():
                        raise HTTPException(status_code=400, detail="找不到這個分會，請重新選擇")
                cur.execute(
                    "UPDATE users SET status='active', role=%s, club_id=%s"
                    " WHERE username=%s AND status='pending'",
                    (role, club_id, username),
                )
                approved = cur.rowcount
                if approved:
                    # The club assigned here replaces the one asked for at
                    # registration, rather than adding to it.
                    cur.execute("DELETE FROM club_memberships WHERE username=%s"
                                " AND club_id IS DISTINCT FROM %s", (username, club_id))
                    _ensure_membership(cur, username)
            if not approved:
                raise HTTPException(status_code=404, detail="找不到此待審核用戶或無權限")
    return {"ok": True}


@app.delete("/api/users/{username}/reject")
def reject_user(username: str, user: dict = Depends(require_club_admin_or_above)):
    """Reject a pending self-registration by deleting the pending account."""
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "club_admin":
                cur.execute(
                    "DELETE FROM users WHERE username=%s AND status='pending'"
                    " AND EXISTS (SELECT 1 FROM club_memberships m"
                    "             WHERE m.username = users.username AND m.club_id = %s)",
                    (username, user["club_id"]),
                )
            else:  # system_admin
                cur.execute(
                    "DELETE FROM users WHERE username=%s AND status='pending'",
                    (username,),
                )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此待審核用戶或無權限")
    return {"ok": True}


@app.delete("/api/users/{username}")
def delete_user(username: str, user: dict = Depends(require_club_admin_or_above)):
    if username == "admin":
        raise HTTPException(status_code=400, detail="admin 帳號不可刪除")
    with get_db() as conn:
        with conn.cursor() as cur:
            if user["role"] == "club_admin":
                # A club admin removes someone from THEIR club — only an
                # ordinary member, never themselves. The account itself goes
                # only if that was the person's last club; someone who also
                # belongs elsewhere keeps their account and other clubs.
                if username == user["username"]:
                    raise HTTPException(status_code=400, detail="不能把自己移出分會")
                cur.execute(
                    "DELETE FROM club_memberships m USING users u"
                    " WHERE m.username = u.username AND m.username=%s AND m.club_id=%s"
                    "   AND m.role='club_member' AND u.role <> 'system_admin'",
                    (username, user["club_id"]),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="找不到此使用者或無權限移除")
                if _memberships(cur, username):
                    _sync_primary(cur, username)
                    return {"ok": True, "removed": "membership"}
                cur.execute("DELETE FROM users WHERE username=%s", (username,))
                return {"ok": True, "removed": "account"}
            cur.execute("DELETE FROM users WHERE username=%s", (username,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此使用者或無權限刪除")
    return {"ok": True, "removed": "account"}


class AddMemberRequest(BaseModel):
    who:  str                      # username or email of an existing account
    role: str = "club_member"


@app.post("/api/clubs/{club_id}/members")
def add_club_member(club_id: int, req: AddMemberRequest,
                    user: dict = Depends(require_club_admin_or_above)):
    """
    Add an EXISTING account to a club — how a member of one club joins
    another. A system admin may add to any club; a club admin only to their
    current club, and only as a member or club admin there. The person's
    other clubs are untouched.
    """
    if user["role"] != "system_admin" and club_id != user["club_id"]:
        raise HTTPException(status_code=403, detail="只能把會員加進你目前操作的分會")
    if req.role not in ("club_admin", "club_member"):
        raise HTTPException(status_code=400, detail="角色只能是「一般會員」或「分會管理員」")
    who = (req.who or "").strip()
    if not who:
        raise HTTPException(status_code=400, detail="請輸入帳號或 Email")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM clubs WHERE id=%s", (club_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="找不到此分會")
            cur.execute("SELECT username, status, name_zh, name_en FROM users"
                        " WHERE username=%s OR (email IS NOT NULL AND email=lower(%s))"
                        " ORDER BY (username=%s) DESC",
                        (who, who, who))
            found = cur.fetchall()
            if not found:
                raise HTTPException(status_code=404, detail="找不到這個帳號或 Email，對方需要先有帳號")
            username, status, name_zh, name_en = found[0]
            if status == "pending":
                raise HTTPException(status_code=400, detail="這個帳號還在審核中，請先完成審核")
            cur.execute("INSERT INTO club_memberships (username, club_id, role) VALUES (%s, %s, %s)"
                        " ON CONFLICT DO NOTHING", (username, club_id, req.role))
            if cur.rowcount == 0:
                raise HTTPException(status_code=400, detail="這位已經是這個分會的會員")
            _sync_primary(cur, username)      # gives a club-less account its first club
    return {"ok": True, "username": username, "nameZh": name_zh, "nameEn": name_en}


class MembershipItem(BaseModel):
    club_id: int
    role:    str = "club_member"


class MembershipsRequest(BaseModel):
    memberships: List[MembershipItem]


@app.put("/api/users/{username}/memberships")
def set_memberships(username: str, req: MembershipsRequest,
                    user: dict = Depends(require_system_admin)):
    """A system admin sets every club a person belongs to, and the role in each."""
    wanted = {}
    for m in req.memberships:
        if m.role not in ("club_admin", "club_member"):
            raise HTTPException(status_code=400, detail="角色只能是「一般會員」或「分會管理員」")
        wanted[m.club_id] = m.role
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="找不到此使用者")
            if wanted:
                cur.execute("SELECT id FROM clubs WHERE id = ANY(%s)", (list(wanted),))
                missing = set(wanted) - {r[0] for r in cur.fetchall()}
                if missing:
                    raise HTTPException(status_code=400, detail="找不到部分分會，請重新整理後再試")
            cur.execute("DELETE FROM club_memberships WHERE username=%s AND NOT (club_id = ANY(%s))",
                        (username, list(wanted)))
            for cid, role in wanted.items():
                cur.execute("INSERT INTO club_memberships (username, club_id, role) VALUES (%s, %s, %s)"
                            " ON CONFLICT (username, club_id) DO UPDATE SET role = EXCLUDED.role",
                            (username, cid, role))
            _sync_primary(cur, username)
    return {"ok": True}


# ------------------------------------------------------------------ machines (電子名牌)
# A machine is an electronic name badge (see migration 0020). Two kinds of
# caller:
#   - the badge itself, with no account: it registers, polls for its token,
#     then reads what to show. Its token opens ONLY these machine endpoints —
#     it is not a member's session, and get_current_user does not accept it.
#   - club admins and above, on the 機台管理 page: pair a badge by the code on
#     its screen, rebind, disable, delete.
#
# Flow: register → badge shows the code → an admin enters it and picks a
# member → the badge's next /token poll collects its token → it reads
# /machines/me/badge every minute or so (ETag, so an unchanged badge is a 304).
# A 401 there means the badge is no longer paired: register again.

MACHINE_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I
MACHINE_CODE_LEN = 6
MACHINE_PAIR_TTL = timedelta(minutes=10)
MACHINE_POLL_INTERVAL = 5          # seconds; a hint to the badge


def _sha256(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode()).hexdigest()


def _normalize_machine_code(code: str) -> str:
    # People type what they read off a small screen: tolerate spaces, dashes
    # and lowercase.
    return re.sub(r"[^A-Za-z0-9]", "", code or "").upper()


_MACHINE_REASON = r"^[A-Z][A-Z0-9_]{0,49}$"      # DEVICE_LOST, DAMAGED, …


class MachineRegisterRequest(BaseModel):
    serial: str


class MachineTokenRequest(BaseModel):
    machine_id:  int
    poll_secret: str


class MachinePairRequest(BaseModel):
    code:     str
    username: str
    name:     Optional[str] = None
    club_id:  Optional[int] = None     # system_admin only; a club admin pairs into their club


class MachineUpdateRequest(BaseModel):
    name:     Optional[str] = None
    username: Optional[str] = None     # rebind to this member
    unbind:   bool = False
    status:   Optional[str] = None     # 'active' | 'disabled'
    club_id:  Optional[int] = None     # system_admin only; moving clubs drops the binding
    reason:      Optional[str] = Field(None, pattern=_MACHINE_REASON)   # why `status` changes
    description: Optional[str] = Field(None, max_length=500)


@app.post("/api/machines/register")
def machine_register(req: MachineRegisterRequest):
    """
    Called by the badge, unauthenticated. Registering again with the same
    serial keeps the machine (and any binding) and just issues a new code —
    what a badge does whenever it finds itself unpaired.
    """
    import secrets
    serial = (req.serial or "").strip()
    if not serial or len(serial) > 100:
        raise HTTPException(status_code=400, detail="序號不得為空，且不可超過 100 字")
    poll_secret = secrets.token_urlsafe(32)
    with get_db() as conn:
        with conn.cursor() as cur:
            # Housekeeping: dead codes, and badges that registered but were
            # never paired into any club.
            cur.execute("DELETE FROM machine_pairings WHERE expires_at < NOW()")
            cur.execute("DELETE FROM machines mc WHERE club_id IS NULL AND status = 'pending'"
                        " AND device_uuid IS NULL"
                        " AND created_at < NOW() - INTERVAL '1 day'"
                        " AND NOT EXISTS (SELECT 1 FROM machine_pairings p WHERE p.machine_id = mc.id)")
            cur.execute("INSERT INTO machines (serial) VALUES (%s)"
                        " ON CONFLICT (serial) DO UPDATE SET serial = EXCLUDED.serial"
                        " RETURNING id, status, device_uuid IS NOT NULL", (serial,))
            machine_id, status, is_device = cur.fetchone()
            # A serial is no proof of identity: a device with its own
            # credentials must not be taken over through this open endpoint.
            if is_device:
                raise HTTPException(status_code=409, detail="此裝置請改用 /api/devices/register")
            if status == "retired":
                raise HTTPException(status_code=403, detail="此機台已除役")
            for _ in range(10):
                code = "".join(secrets.choice(MACHINE_CODE_CHARS) for _ in range(MACHINE_CODE_LEN))
                cur.execute("SELECT 1 FROM machine_pairings WHERE code_hash=%s", (_sha256(code),))
                if not cur.fetchone():
                    break
            else:
                raise HTTPException(status_code=503, detail="暫時無法產生配對碼，請稍後再試")
            cur.execute(
                "INSERT INTO machine_pairings (machine_id, code_hash, poll_secret_hash, expires_at)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (machine_id) DO UPDATE SET code_hash = EXCLUDED.code_hash,"
                "   poll_secret_hash = EXCLUDED.poll_secret_hash, paired_at = NULL,"
                "   expires_at = EXCLUDED.expires_at",
                (machine_id, _sha256(code), _sha256(poll_secret),
                 datetime.now(timezone.utc) + MACHINE_PAIR_TTL),
            )
    return {"machine_id": machine_id, "pairing_code": code, "poll_secret": poll_secret,
            "expires_in": int(MACHINE_PAIR_TTL.total_seconds()),
            "poll_interval": MACHINE_POLL_INTERVAL}


@app.post("/api/machines/token")
def machine_token(req: MachineTokenRequest):
    """
    The badge polls this while showing its code. {"status": "pending"} until
    an admin pairs it; then the token, exactly once. 404: the code expired or
    was replaced — register again.
    """
    import secrets
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT paired_at, expires_at > NOW() FROM machine_pairings"
                        " WHERE machine_id=%s AND poll_secret_hash=%s",
                        (req.machine_id, _sha256(req.poll_secret or "")))
            row = cur.fetchone()
            if not row or not row[1]:
                raise HTTPException(status_code=404, detail="配對碼已失效，請重新註冊")
            if row[0] is None:
                return {"status": "pending"}
            token = "mt_" + secrets.token_urlsafe(32)
            cur.execute("INSERT INTO machine_tokens (token_hash, machine_id) VALUES (%s, %s)",
                        (_sha256(token), req.machine_id))
            cur.execute("DELETE FROM machine_pairings WHERE machine_id=%s", (req.machine_id,))
    return {"status": "paired", "access_token": token, "token_type": "Bearer"}


def get_current_machine(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    """The machine a pairing-code badge's token belongs to. Also records that it was seen."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE machine_tokens SET last_used_at = NOW()"
                " WHERE token_hash=%s AND revoked_at IS NULL RETURNING machine_id",
                (_sha256(credentials.credentials),),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="機台憑證無效，請重新配對")
            cur.execute("UPDATE machines SET last_seen_at = NOW() WHERE id=%s"
                        " RETURNING id, status", (row[0],))
            m = cur.fetchone()
    if not m:
        raise HTTPException(status_code=401, detail="機台憑證無效，請重新配對")
    return {"id": m[0], "status": m[1]}


@app.get("/api/machines/me/badge")
def machine_badge(request: Request, machine: dict = Depends(get_current_machine)):
    """
    What the badge shows. 403 while disabled (keep polling — an admin may
    re-enable it); 401 once it is unbound, or its member has left the club
    (register again to be re-paired). Only for pairing-code badges; the MQTT
    ones are told what to show.
    """
    if machine["status"] == "disabled":
        raise HTTPException(status_code=403, detail="此機台已停用")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT mc.name, u.name_zh, u.name_en, u.level,"
                "       c.name, c.name_zh, c.name_en, c.logo_url"
                " FROM machines mc"
                " JOIN users u ON u.username = mc.bound_username"
                " JOIN club_memberships m ON m.username = mc.bound_username AND m.club_id = mc.club_id"
                " JOIN clubs c ON c.id = mc.club_id"
                " WHERE mc.id=%s AND mc.status = 'active'",
                (machine["id"],),
            )
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=401, detail="機台尚未綁定會員，請重新配對")
    body = json.dumps({
        "machineName": r[0] or "",
        "member": {"nameZh": r[1] or "", "nameEn": r[2] or "", "level": r[3] or "TM"},
        "club":   {"name": r[4] or "", "nameZh": r[5] or "", "nameEn": r[6] or "",
                   "logoUrl": r[7] or ""},
    }, ensure_ascii=False)
    etag = f'"{_sha256(body)[:32]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(content=body, media_type="application/json", headers={"ETag": etag})


def _machine_club_scope(user: dict, club_id: Optional[int]) -> Optional[int]:
    """The club an admin works on: a club admin's current club; a system
    admin's chosen one (None: all clubs)."""
    if user["role"] == "system_admin":
        return club_id
    if user["club_id"] is None:
        raise HTTPException(status_code=403, detail="你目前沒有所屬分會")
    return user["club_id"]


def _require_club_member(cur, username: str, club_id: int):
    cur.execute("SELECT 1 FROM club_memberships m JOIN users u USING (username)"
                " WHERE m.username=%s AND m.club_id=%s AND u.status <> 'pending'",
                (username, club_id))
    if not cur.fetchone():
        raise HTTPException(status_code=400, detail="這位不是本分會的會員，無法綁定")


def _load_machine_for(cur, machine_id: int, user: dict) -> tuple:
    """(club_id, bound_username, status) of a machine this admin may manage."""
    cur.execute("SELECT club_id, bound_username, status FROM machines WHERE id=%s", (machine_id,))
    row = cur.fetchone()
    if not row or (user["role"] != "system_admin" and row[0] != user["club_id"]):
        raise HTTPException(status_code=404, detail="找不到此機台或無權限")
    return row


def _iso(ts) -> Optional[str]:
    return ts.isoformat() if ts else None


@app.get("/api/machines")
def list_machines(club_id: Optional[int] = Query(None),
                  user: dict = Depends(require_club_admin_or_above)):
    scope = _machine_club_scope(user, club_id)
    where, args = ("WHERE mc.club_id = %s", [scope]) if scope is not None else (
        # Registered devices show up before they have a club: someone has to assign one.
        "WHERE (mc.club_id IS NOT NULL OR mc.device_uuid IS NOT NULL)", [])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT mc.id, mc.serial, mc.name, mc.club_id, c.name, mc.bound_username,"
                "       u.name_zh, u.name_en, u.level, mc.status, mc.bound_by, mc.bound_at,"
                "       mc.last_seen_at, mc.created_at,"
                "       EXISTS (SELECT 1 FROM club_memberships m"
                "               WHERE m.username = mc.bound_username AND m.club_id = mc.club_id),"
                "       mc.product_id, mc.hardware_revision, mc.firmware_version,"
                "       mc.device_uuid, e.reason, e.description, e.created_at,"
                "       mc.profile_revision, mc.profile, mc.last_report, mc.reported_at,"
                "       reg.status, reg.error_code, upd.status, upd.error_code"
                " FROM machines mc"
                " LEFT JOIN clubs c ON c.id = mc.club_id"
                " LEFT JOIN users u ON u.username = mc.bound_username"
                " LEFT JOIN LATERAL (SELECT reason, description, created_at FROM machine_events"
                "                    WHERE machine_id = mc.id ORDER BY id DESC LIMIT 1) e ON TRUE"
                + _BADGE_STATE_SQL +
                f" {where} ORDER BY c.name, mc.name NULLS LAST, mc.id",
                args,
            )
            rows = cur.fetchall()
    return [{
        "id": r[0], "serial": r[1], "name": r[2] or "", "clubId": r[3], "clubName": r[4] or "",
        "username": r[5], "nameZh": r[6] or "", "nameEn": r[7] or "", "level": r[8] or "",
        "status": r[9], "boundBy": r[10], "boundAt": _iso(r[11]),
        "lastSeenAt": _iso(r[12]), "createdAt": _iso(r[13]),
        # False when the member has since left the club: the badge shows nothing.
        "bindingValid": bool(r[5]) and r[14],
        "productId": r[15] or "", "hardwareRevision": r[16] or "", "firmwareVersion": r[17] or "",
        # An MQTT badge (registered through /api/devices); the rest is only for those.
        "isDevice": r[18] is not None,
        # The last suspend / reactivate / retire.
        "statusReason": r[19] or "", "statusNote": r[20] or "", "statusAt": _iso(r[21]),
        **({} if r[18] is None else {
            "deviceId": str(r[18]), "onlineSeconds": _device_online_seconds(),
            "registrationStatus": r[26], "registrationError": r[27],
            # Whether the badge has confirmed showing this profile.
            "profileStatus": r[28], "profileError": r[29], "revision": r[22], "profile": r[23],
            # Only what the badge can measure; a missing reading is not 0.
            "report": r[24] or {}, "reportedAt": _iso(r[25]),
        }),
    } for r in rows]


@app.post("/api/machines/pair")
def pair_machine(req: MachinePairRequest, user: dict = Depends(require_club_admin_or_above)):
    """Bind the badge showing `code` to a member of the admin's club."""
    club_id = _machine_club_scope(user, req.club_id)
    if club_id is None:
        raise HTTPException(status_code=400, detail="請先選擇分會")
    code = _normalize_machine_code(req.code)
    if len(code) != MACHINE_CODE_LEN:
        raise HTTPException(status_code=400, detail=f"配對碼應為 {MACHINE_CODE_LEN} 碼")
    name = (req.name or "").strip()[:100] or None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT mc.id, mc.club_id, mc.status, mc.serial FROM machine_pairings p"
                " JOIN machines mc ON mc.id = p.machine_id"
                " WHERE p.code_hash=%s AND p.expires_at > NOW() AND p.paired_at IS NULL",
                (_sha256(code),),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="配對碼錯誤或已過期，請確認名牌上顯示的配對碼")
            machine_id, old_club, status, serial = row
            if status == "disabled":
                raise HTTPException(status_code=400, detail="此機台已停用，請先在列表中恢復使用")
            # A badge still bound in another club stays theirs until they let go.
            if (user["role"] != "system_admin" and old_club is not None
                    and old_club != club_id and status == "active"):
                raise HTTPException(status_code=403, detail="這台機台目前綁定在其他分會，請先由該分會解除綁定")
            _require_club_member(cur, req.username, club_id)
            cur.execute(
                "UPDATE machines SET club_id=%s, bound_username=%s, status='active',"
                " name=COALESCE(%s, name), bound_by=%s, bound_at=NOW() WHERE id=%s",
                (club_id, req.username, name, user["username"], machine_id),
            )
            # Whatever token the badge held before is replaced by the one it
            # collects on its next poll.
            cur.execute("UPDATE machine_tokens SET revoked_at = NOW()"
                        " WHERE machine_id=%s AND revoked_at IS NULL", (machine_id,))
            cur.execute("UPDATE machine_pairings SET paired_at = NOW(), expires_at = %s"
                        " WHERE machine_id=%s",
                        (datetime.now(timezone.utc) + MACHINE_PAIR_TTL, machine_id))
    return {"ok": True, "id": machine_id, "serial": serial}


@app.put("/api/machines/{machine_id}")
def update_machine(machine_id: int, req: MachineUpdateRequest,
                   user: dict = Depends(require_club_admin_or_above)):
    with _machine_lock(machine_id):
        out = _update_machine(machine_id, req, user)
        _sync_quietly(machine_id)
    return out


def _update_machine(machine_id: int, req: MachineUpdateRequest, user: dict) -> dict:
    if req.status is not None and req.status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail="狀態只能是「啟用」或「停用」")
    if req.unbind and req.username:
        raise HTTPException(status_code=400, detail="不能同時換綁與解除綁定")
    with get_db() as conn:
        with conn.cursor() as cur:
            club_id, bound, status = _load_machine_for(cur, machine_id, user)
            before = (club_id, bound)
            if status == "retired":
                raise HTTPException(status_code=409, detail="此機台已除役，無法再變更")
            if req.club_id is not None and req.club_id != club_id:
                if user["role"] != "system_admin":
                    raise HTTPException(status_code=403, detail="只有系統管理員可以指定機台所屬分會")
                cur.execute("SELECT 1 FROM clubs WHERE id=%s", (req.club_id,))
                if not cur.fetchone():
                    raise HTTPException(status_code=400, detail="找不到此分會")
                cur.execute("UPDATE machines SET club_id=%s, bound_username=NULL, bound_by=NULL,"
                            " bound_at=NULL WHERE id=%s", (req.club_id, machine_id))
                club_id, bound = req.club_id, None
            if req.name is not None:
                cur.execute("UPDATE machines SET name=%s WHERE id=%s",
                            (req.name.strip()[:100] or None, machine_id))
            if req.username and req.username != bound:
                # Rebinding keeps the badge's token: it simply shows the new
                # member on its next read.
                _require_club_member(cur, req.username, club_id)
                cur.execute("UPDATE machines SET bound_username=%s, bound_by=%s, bound_at=NOW()"
                            " WHERE id=%s", (req.username, user["username"], machine_id))
                bound = req.username
            if req.unbind:
                cur.execute("UPDATE machines SET bound_username=NULL, bound_by=NULL, bound_at=NULL"
                            " WHERE id=%s", (machine_id,))
                cur.execute("UPDATE machine_tokens SET revoked_at = NOW()"
                            " WHERE machine_id=%s AND revoked_at IS NULL", (machine_id,))
                bound = None
            if (club_id, bound) != before:
                _wearer_changed(cur, machine_id)
            # 'active' needs someone to show; unbound it falls back to pending.
            new_status = req.status or status
            if new_status == "active" and not bound:
                new_status = "pending"
            elif new_status == "pending" and bound:
                new_status = "active"
            if (new_status == "disabled") != (status == "disabled"):
                _change_lifecycle(cur, machine_id,
                                  "suspend" if new_status == "disabled" else "reactivate",
                                  req.reason or "ADMIN_ACTION", req.description, user["username"])
            else:
                cur.execute("UPDATE machines SET status=%s WHERE id=%s", (new_status, machine_id))
    return {"ok": True, "status": new_status}


@app.delete("/api/machines/{machine_id}")
def delete_machine(machine_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            _load_machine_for(cur, machine_id, user)
            cur.execute("SELECT device_uuid IS NOT NULL FROM machines WHERE id=%s", (machine_id,))
            if cur.fetchone()[0]:
                # Its token would go on working, and a retired device could register again.
                raise HTTPException(status_code=400, detail="MQTT 名牌不能刪除，請改用「除役」")
            cur.execute("DELETE FROM machines WHERE id=%s", (machine_id,))
    return {"ok": True}


# ------------------------------------------------------------------ devices (MQTT 名牌)
# Badges that follow the device-platform protocol (README「機台管理」). They are
# rows of `machines` too, marked by device_uuid, so one 機台管理 page manages
# both kinds. Two channels:
#   HTTPS, called by the badge: register and login with its bootstrap secret,
#     both answered with a 24-hour JWT for MQTT; verify is for the Log Server.
#   MQTT (api/_mqtt.py): we push what to show (retained, so a badge that was
#     off still gets it) and highlight commands; it answers and reports.
#
# Rules that hold everywhere below:
#   - Save first, publish after the commit, then record what the broker said —
#     and only over a state that is still open, since the badge's own answer
#     may have been quicker. No database row stays locked while we wait.
#   - One thing at a time per badge: _machine_lock. (One API process; README.)
#   - What could not be published stays PENDING and goes out later: _mqtt_tick.

DEVICE_TOKEN_TTL = 24 * 3600       # seconds, both JWTs
DEVICE_TOKEN_ISSUER = "name-badge-backend"
DEVICE_SCOPE = "logs:upload"
DEVICE_ACK_SECONDS = 120           # for a badge to answer a REGISTER or PROFILE_UPDATE
COMMAND_TTL_SECONDS = 30           # a highlight may start this long after the draw
COMMAND_GRACE_SECONDS = 15         # and its result may take this much longer than it runs
_DEVICE_SN_RE = re.compile(r"[A-Za-z0-9:_-]{1,64}")      # it goes into MQTT topics: no / + #
_DEVICE_ACTIONS = {                # action → (new API status, timestamp field)
    "suspend":    ("SUSPENDED", "suspendedAt"),
    "reactivate": ("ACTIVE",    "reactivatedAt"),
    "retire":     ("RETIRED",   "retiredAt"),
}
_MQTT_TOPICS = ["v1/products/name-badge/devices/+/config/ack", "device/+/report",
                "v1/products/name-badge/devices/+/commands/result"]
_MQTT_TOPIC_RE = re.compile(r"v1/products/name-badge/devices/([^/]+)/(config/ack|commands/result)"
                            r"|device/([^/]+)/(report)")


def _device_topic(sn: str, what: str) -> str:
    return f"v1/products/name-badge/devices/{sn}/{what}"


def _device_online_seconds() -> int:
    """Nothing heard over MQTT for this long: offline. Must exceed the badges' report interval."""
    return int(os.getenv("DEVICE_ONLINE_SECONDS") or 300)


class _McuSpec(BaseModel):
    model:           str = Field(min_length=1, max_length=64)
    board:           str = Field(min_length=1, max_length=64)
    siliconRevision: str = Field(min_length=1, max_length=32)
    flashSizeMB:     Optional[int] = None


class _BatterySpec(BaseModel):
    chemistry:      str = Field(min_length=1, max_length=32)
    capacityMah:    int
    nominalVoltage: Optional[float] = None


class _ChargerSpec(BaseModel):
    model: str = Field(min_length=1, max_length=64)


class _DisplaySpec(BaseModel):
    controller: str = Field(min_length=1, max_length=64)
    resolution: str = Field(min_length=1, max_length=32)
    interface:  str = Field(min_length=1, max_length=32)
    sizeInch:   Optional[float] = None


class DeviceComponents(BaseModel):
    mcu:     _McuSpec
    battery: _BatterySpec
    charger: _ChargerSpec
    display: _DisplaySpec


class DeviceRegisterRequest(BaseModel):
    deviceSn:         str
    productId:        str = Field(min_length=1, max_length=64)
    hardwareRevision: str = Field(min_length=1, max_length=32)
    firmwareVersion:  str = Field(min_length=1, max_length=32)
    bootstrapSecret:  str
    components:       DeviceComponents


class DeviceLoginRequest(BaseModel):
    deviceSn:        str
    bootstrapSecret: str


class DeviceLifecycleRequest(BaseModel):
    reason:      str = Field(pattern=_MACHINE_REASON)
    description: Optional[str] = Field(None, max_length=500)


class BrokerError(HTTPException):
    """The broker did not take a message. Answered as the protocol says: {"error": {"code": …}}."""

    def __init__(self, status: int, code: str, detail: str, reason: Optional[int] = None):
        super().__init__(status_code=status, detail=detail)
        self.code, self.reason = code, reason


@app.exception_handler(BrokerError)
async def _broker_error_response(_request: Request, e: BrokerError):
    error = {"code": e.code}
    if e.reason is not None:
        error["mqttReasonCode"] = f"0x{e.reason:02x}"
    return JSONResponse({"error": error, "detail": e.detail}, status_code=e.status_code)


# ---------------- secrets and tokens
def _device_bootstrap_secret(sn: str) -> str:
    """HMAC-SHA256 of the serial, keyed with the 64-character string shared with the firmware (as text, not decoded); hex."""
    import hashlib
    key = os.getenv("DEVICE_BOOTSTRAP_KEY", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise HTTPException(status_code=503, detail="DEVICE_BOOTSTRAP_KEY 未設定或不是 64 個十六進位字元")
    return hmac.new(key.encode(), sn.encode(), hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _check_bootstrap(sn: str, secret: str):
    if not _DEVICE_SN_RE.fullmatch(sn):
        raise HTTPException(status_code=400, detail="deviceSn 格式不正確")
    if not _same(_device_bootstrap_secret(sn), secret.lower()):
        raise HTTPException(status_code=401, detail="bootstrapSecret 不正確")


_device_keys: Dict[str, Any] = {}


def _device_jwt_key():
    """The RSA key that signs device tokens; EMQX checks them with its public half."""
    path = os.getenv("DEVICE_JWT_PRIVATE_KEY_FILE", "")
    if path not in _device_keys:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        try:
            with open(path, "rb") as f:
                _device_keys[path] = load_pem_private_key(f.read(), password=None)
        except (OSError, ValueError, TypeError) as e:
            print(f"[devices] DEVICE_JWT_PRIVATE_KEY_FILE: {type(e).__name__}")
            raise HTTPException(status_code=503, detail="裝置 JWT 的簽章金鑰未設定或無法讀取（DEVICE_JWT_PRIVATE_KEY_FILE）")
    return _device_keys[path]


def _device_token(audience: str, sn: str, device_uuid: str, **extra) -> tuple:
    """(signed JWT, when it expires in Unix seconds)"""
    now = int(time.time())
    claims = {"iss": DEVICE_TOKEN_ISSUER, "aud": audience, "sub": sn, "deviceId": str(device_uuid),
              "iat": now, "exp": now + DEVICE_TOKEN_TTL, **extra}
    return jwt.encode(claims, _device_jwt_key(), algorithm="RS256"), claims["exp"]


def _device_mqtt_settings(sn: str, device_uuid: str) -> dict:
    host = os.getenv("MQTT_BROKER_HOST", "")
    if not host:
        raise HTTPException(status_code=503, detail="MQTT 伺服器位址未設定（MQTT_BROKER_HOST）")
    token, expires = _device_token("emqx", sn, device_uuid)
    return {"brokerHost": host, "brokerPort": int(os.getenv("MQTT_BROKER_PORT") or 8883),
            "jwt": token, "expiresAt": expires}


def _device_status(status: str) -> str:
    return {"disabled": "SUSPENDED", "retired": "RETIRED"}.get(status, "ACTIVE")


def _unix(ts: datetime) -> int:
    return int(ts.timestamp())


@contextmanager
def _emqx_errors():
    from api import _emqx
    if not _emqx.configured():
        raise HTTPException(status_code=503, detail="EMQX 管理 API 未設定（EMQX_API_*），無法切斷或恢復名牌的連線，操作沒有完成")
    try:
        yield
    except _emqx.EmqxError as e:
        print(f"[devices] EMQX: {e}")
        raise HTTPException(status_code=502, detail="MQTT 伺服器（EMQX）沒有回應或拒絕要求，操作沒有完成，請再試一次")


# ---------------- the MQTT connection
_mqtt_client = None
_machine_locks: Dict[int, Any] = {}


def _machine_lock(machine_id: int):
    import threading
    return _machine_locks.setdefault(machine_id, threading.RLock())


def _mqtt_start():
    """On API startup. Without MQTT settings (Vercel, local) there is simply no connection."""
    global _mqtt_client
    from api import _mqtt
    if _mqtt_client is None and _mqtt.configured():
        client = _mqtt.Platform(_MQTT_TOPICS, _on_mqtt_message, _mqtt_tick)
        client.start()
        _mqtt_client = client


def _mqtt_stop():
    global _mqtt_client
    client, _mqtt_client = _mqtt_client, None
    if client:
        client.stop()


def _publish(topic: str, message: Optional[dict], retain: bool = False):
    """
    Returns once the broker has the message; raises BrokerError otherwise.

    0x10 ("nobody is subscribed right now") is only an error for a command. A
    retained message is stored all the same, and a badge registering for the
    first time cannot be subscribed yet: refusing would lock it out for good.
    """
    from api import _mqtt
    try:
        if _mqtt_client is None:
            raise _mqtt.Unavailable()
        reason = _mqtt_client.publish(topic, message, retain)
    except _mqtt.Unavailable:
        raise BrokerError(503, "MQTT_UNAVAILABLE", "目前連不上 MQTT 伺服器，請稍後再試")
    except _mqtt.AckTimeout:
        raise BrokerError(504, "MQTT_PUBACK_TIMEOUT", "MQTT 伺服器沒有確認收到，不確定是否送出，請稍後再試")
    if reason >= 0x80:
        raise BrokerError(502, "MQTT_REJECTED", "MQTT 伺服器拒絕了這則訊息", reason)
    if reason == _mqtt.NO_SUBSCRIBERS and not retain:
        raise BrokerError(409, "MQTT_NO_SUBSCRIBERS", "名牌目前沒有連線，訊息沒有送達", reason)


# ---------------- operations: REGISTER and PROFILE_UPDATE
def _new_operation(cur, machine_id: int, operation: str, assignment_id=None, revision=None) -> str:
    """Starts an attempt; an earlier one still open is superseded."""
    cur.execute("UPDATE machine_operations SET status='FAILED', error_code='SUPERSEDED', updated_at=NOW()"
                " WHERE machine_id=%s AND operation=%s AND status IN ('PENDING', 'MESSAGE_SENT')",
                (machine_id, operation))
    cur.execute("SELECT nextval('machine_operations_id_seq')")
    n = cur.fetchone()[0]
    operation_id = f"{'REG' if operation == 'REGISTER' else 'UPD'}-{n:04d}"
    # A registration holds back profile updates, so it has a deadline from the
    # start; an update that is still waiting to go out does not.
    cur.execute("INSERT INTO machine_operations (id, operation_id, machine_id, operation, assignment_id,"
                "   revision, deadline_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s THEN NOW() + %s * INTERVAL '1 second' END)",
                (n, operation_id, machine_id, operation, assignment_id, revision,
                 operation == "REGISTER", DEVICE_ACK_SECONDS))
    return operation_id


def _operation_sent(operation_id: str):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE machine_operations SET status='MESSAGE_SENT', updated_at=NOW(),"
                        "   deadline_at = NOW() + %s * INTERVAL '1 second'"
                        " WHERE operation_id=%s AND status='PENDING'", (DEVICE_ACK_SECONDS, operation_id))


def _operation_rejected(machine_id: int, operation_id: str, operation: str):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE machine_operations SET status='FAILED', error_code='MQTT_REJECTED', updated_at=NOW()"
                        " WHERE operation_id=%s AND status='PENDING'", (operation_id,))
            if operation == "REGISTER":
                _after_registration(cur, machine_id)


def _after_registration(cur, machine_id: int):
    """
    The retained REGISTER has done its job, whichever way it ended: queue the
    wearer's profile to take its place, or an empty message if nobody wears it.
    """
    cur.execute("SELECT assignment_id, profile_revision FROM machines WHERE id=%s", (machine_id,))
    assignment, revision = cur.fetchone()
    if assignment:
        _new_operation(cur, machine_id, "PROFILE_UPDATE", assignment, revision)
    else:
        cur.execute("UPDATE machines SET clear_retained=TRUE WHERE id=%s", (machine_id,))


def _clean_profile(p: dict) -> dict:
    """Trimmed, without control characters, and without the empty fields (which the badge clears)."""
    out = {}
    for k in ("name", "jobTitle", "organization", "organizationUnit", "role", "logoUrl"):
        v = re.sub(r"[\x00-\x1f\x7f]+", " ", str(p.get(k) or "")).strip()
        if v:
            out[k] = v
    return out


def _default_profile(cur, machine_id: int) -> dict:
    cur.execute("SELECT u.name_zh, u.name_en, u.username, u.level, c.name_zh, c.name, c.logo_url"
                " FROM machines mc JOIN users u ON u.username = mc.bound_username"
                " LEFT JOIN clubs c ON c.id = mc.club_id WHERE mc.id=%s", (machine_id,))
    zh, en, username, level, club_zh, club, logo = cur.fetchone()
    logo = logo or ""
    if logo.startswith("/"):
        logo = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/") + logo
    return _clean_profile({
        "name": (" ".join(x for x in (zh, en) if x) or username)[:100],
        "organization": (club_zh or club or "")[:100], "role": level or "TM",
        "logoUrl": logo if re.match(r"https?://", logo) else ""})


def _wearer_changed(cur, machine_id: int):
    """After binding, rebinding or unbinding. _sync_badge then tells the badge."""
    cur.execute("SELECT bound_username, profile_revision FROM machines WHERE id=%s AND device_uuid IS NOT NULL",
                (machine_id,))
    row = cur.fetchone()
    if not row:
        return          # a pairing-code badge reads what to show by itself
    _cancel_commands(cur, machine_id, "ASSIGNMENT_CHANGED")
    if not row[0]:
        cur.execute("UPDATE machine_operations SET status='FAILED', error_code='SUPERSEDED', updated_at=NOW()"
                    " WHERE machine_id=%s AND operation='PROFILE_UPDATE' AND status IN ('PENDING', 'MESSAGE_SENT')",
                    (machine_id,))
        cur.execute("UPDATE machines SET assignment_id=NULL, profile=NULL, profile_edited_at=NULL,"
                    " clear_retained=TRUE WHERE id=%s", (machine_id,))
        return
    cur.execute("SELECT nextval('machine_assignment_seq')")
    assignment = f"ASSIGN-{cur.fetchone()[0]:04d}"
    cur.execute("UPDATE machines SET assignment_id=%s, profile=%s::jsonb, profile_edited_at=NULL,"
                " profile_revision = profile_revision + 1, clear_retained=FALSE WHERE id=%s",
                (assignment, json.dumps(_default_profile(cur, machine_id)), machine_id))
    _new_operation(cur, machine_id, "PROFILE_UPDATE", assignment, row[1] + 1)


def _sync_badge(machine_id: int):
    """
    Publish what the broker should now keep for this badge, if that has not
    happened yet: the waiting profile update, or an empty message. Held back
    while a registration is open, because both use the same retained message.
    """
    with _machine_lock(machine_id):
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT serial, assignment_id, profile_revision, profile, clear_retained,"
                            "   EXISTS (SELECT 1 FROM machine_operations o WHERE o.machine_id = mc.id"
                            "           AND operation='REGISTER' AND status IN ('PENDING', 'MESSAGE_SENT'))"
                            " FROM machines mc WHERE id=%s", (machine_id,))
                serial, assignment, revision, profile, clear, registering = cur.fetchone()
                cur.execute("SELECT operation_id FROM machine_operations WHERE machine_id=%s"
                            " AND operation='PROFILE_UPDATE' AND status='PENDING' ORDER BY id DESC LIMIT 1",
                            (machine_id,))
                op = cur.fetchone()
        if registering:
            return
        topic = _device_topic(serial, "config/set")
        if clear:
            _publish(topic, None, retain=True)
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE machines SET clear_retained=FALSE WHERE id=%s", (machine_id,))
        elif op:
            try:
                _publish(topic, {"operation": "PROFILE_UPDATE", "operationId": op[0], "assignmentId": assignment,
                                 "revision": revision, "profile": profile}, retain=True)
            except BrokerError as e:
                if e.code == "MQTT_REJECTED":
                    _operation_rejected(machine_id, op[0], "PROFILE_UPDATE")
                raise
            _operation_sent(op[0])


def _sync_quietly(machine_id: int):
    """For callers whose own work is done and saved: if the broker is away, _mqtt_tick catches up."""
    try:
        _sync_badge(machine_id)
    except BrokerError as e:
        print(f"[devices] badge {machine_id}: {e.code}")


# ---------------- called by the badge
@app.post("/api/devices/register", status_code=202)
def device_register(req: DeviceRegisterRequest):
    """
    Called by a badge without credentials, also to start over. 202 means the
    broker holds our REGISTER message; the badge connects with the JWT, finds
    it, and confirms over MQTT. A repeated call while that is open continues
    the same attempt.
    """
    _check_bootstrap(req.deviceSn, req.bootstrapSecret)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO machines AS mc (serial, product_id, hardware_revision, firmware_version, components,"
                "   device_uuid) VALUES (%s, %s, %s, %s, %s::jsonb, gen_random_uuid())"
                " ON CONFLICT (serial) DO UPDATE SET product_id = EXCLUDED.product_id,"
                "   hardware_revision = EXCLUDED.hardware_revision, firmware_version = EXCLUDED.firmware_version,"
                "   components = EXCLUDED.components, device_uuid = COALESCE(mc.device_uuid, EXCLUDED.device_uuid)"
                " RETURNING id, status, device_uuid, bound_username, assignment_id",
                (req.deviceSn, req.productId, req.hardwareRevision, req.firmwareVersion,
                 json.dumps(req.components.model_dump(exclude_none=True))))
            machine_id, status, device_uuid, bound, assignment = cur.fetchone()
            if _device_status(status) != "ACTIVE":
                raise HTTPException(status_code=403, detail="此裝置已停用或除役")
            # Before anything is saved or sent: can we answer at all?
            mqtt = _device_mqtt_settings(req.deviceSn, device_uuid)
            # Left over if this badge used to run the pairing-code firmware.
            cur.execute("DELETE FROM machine_pairings WHERE machine_id=%s", (machine_id,))
            cur.execute("UPDATE machine_tokens SET revoked_at = NOW()"
                        " WHERE machine_id=%s AND revoked_at IS NULL", (machine_id,))
            if bound and not assignment:
                _wearer_changed(cur, machine_id)
    with _machine_lock(machine_id):
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE machine_operations SET deadline_at = NOW() + %s * INTERVAL '1 second'"
                            " WHERE machine_id=%s AND operation='REGISTER' AND status IN ('PENDING', 'MESSAGE_SENT')"
                            "   AND deadline_at > NOW() RETURNING operation_id, status",
                            (DEVICE_ACK_SECONDS, machine_id))
                op = cur.fetchone() or (_new_operation(cur, machine_id, "REGISTER"), "PENDING")
        if op[1] == "PENDING":
            try:
                _publish(_device_topic(req.deviceSn, "config/set"),
                         {"operation": "REGISTER", "operationId": op[0]}, retain=True)
            except BrokerError as e:
                if e.code == "MQTT_REJECTED":
                    _operation_rejected(machine_id, op[0], "REGISTER")
                raise
            _operation_sent(op[0])
    return {"deviceId": str(device_uuid), "deviceSn": req.deviceSn, "status": "ACTIVE", "operationId": op[0],
            "registrationStatus": "MESSAGE_SENT", "mqtt": mqtt}


@app.post("/api/devices/login")
def device_login(req: DeviceLoginRequest):
    """A registered badge's next 24 hours: one token for the Log Server, one for MQTT."""
    _check_bootstrap(req.deviceSn, req.bootstrapSecret)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT device_uuid, status FROM machines WHERE serial=%s AND device_uuid IS NOT NULL",
                        (req.deviceSn,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="此裝置尚未註冊")
    if _device_status(row[1]) != "ACTIVE":
        raise HTTPException(status_code=403, detail="此裝置已停用或除役")
    token, expires = _device_token("log-server", req.deviceSn, row[0], scope=DEVICE_SCOPE)
    return {"accessToken": token, "tokenType": "Bearer", "expiresAt": expires,
            "mqtt": _device_mqtt_settings(req.deviceSn, row[0])}


@app.post("/api/devices/verify")
def device_verify(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    200 only for a token that may be used. 401 (bad or expired) and 403
    (suspended or retired) also say {"valid": false}, so a caller that looks
    at the status alone and one that looks at the body alone are both right.
    """
    row = None
    key = _device_jwt_key().public_key()
    try:
        claims = jwt.decode(credentials.credentials, key, algorithms=["RS256"], audience="log-server",
                            issuer=DEVICE_TOKEN_ISSUER, options={"require": ["exp", "iat", "sub"]})
    except jwt.InvalidTokenError:
        claims = None
    if claims:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT product_id, status FROM machines WHERE serial=%s AND device_uuid::text=%s",
                            (claims["sub"], str(claims.get("deviceId"))))
                row = cur.fetchone()
    if not row:
        return JSONResponse({"valid": False, "detail": "裝置 Token 無效或已過期，請重新登入"}, status_code=401)
    status = _device_status(row[1])
    valid = status == "ACTIVE"
    return JSONResponse({
        "valid": valid, "deviceId": claims["deviceId"], "deviceSn": claims["sub"], "productId": row[0],
        "status": status, "scope": str(claims.get("scope") or "").split(), "expiresAt": claims["exp"],
    }, status_code=200 if valid else 403)


# ---------------- what the badges send
def _on_mqtt_message(topic: str, payload: bytes):
    m = _MQTT_TOPIC_RE.fullmatch(topic)
    try:
        data = json.loads(payload)
    except ValueError:
        data = None
    if not m or not isinstance(data, dict):
        print(f"[mqtt] ignored a malformed message on {topic[:120]}")
        return
    sn, kind = (m[1], m[2]) if m[1] else (m[3], m[4])
    with get_db() as conn:
        with conn.cursor() as cur:
            # The topic says which badge it is: the broker lets each one
            # publish only under its own serial.
            cur.execute("UPDATE machines SET last_seen_at = NOW()"
                        " WHERE serial=%s AND device_uuid IS NOT NULL AND status <> 'retired' RETURNING id", (sn,))
            row = cur.fetchone()
            if not row:
                return
            {"config/ack": _on_config_ack, "commands/result": _on_command_result,
             "report": _on_report}[kind](cur, row[0], data)
    if kind == "config/ack":
        _sync_quietly(row[0])          # a registration that just ended lets the profile through


def _error_code(data: dict) -> str:
    return re.sub(r"[^\w.:-]+", "_", str(data.get("errorCode") or "UNKNOWN"))[:100]


def _on_config_ack(cur, machine_id: int, data: dict):
    operation = data.get("operation")
    done = {"REGISTER": "REGISTERED", "PROFILE_UPDATE": "APPLIED"}.get(operation)
    if not done or data.get("status") not in (done, "FAILED"):
        return
    cur.execute("SELECT id, operation_id, status, error_code, assignment_id, revision FROM machine_operations"
                " WHERE machine_id=%s AND operation=%s ORDER BY id DESC LIMIT 1 FOR UPDATE", (machine_id, operation))
    op = cur.fetchone()
    # Only the latest attempt, only while it is undecided. A missing answer is
    # not a decision: one that comes after the deadline still counts.
    if not op or op[1] != data.get("operationId"):
        return
    late = op[2] == "FAILED" and op[3] == "ACK_TIMEOUT"
    if op[2] not in ("PENDING", "MESSAGE_SENT") and not late:
        return
    if operation == "PROFILE_UPDATE" and (op[4], op[5]) != (data.get("assignmentId"), data.get("revision")):
        return
    ok = data["status"] == done
    cur.execute("UPDATE machine_operations SET status=%s, error_code=%s, updated_at=NOW() WHERE id=%s",
                (data["status"], None if ok else _error_code(data), op[0]))
    if operation == "REGISTER" and not late:
        _after_registration(cur, machine_id)


def _on_report(cur, machine_id: int, data: dict):
    def number(key, low, high):
        v = data.get(key)
        return v if type(v) is int and low <= v <= high else None
    at, firmware = number("reportedAt", 1, 2 ** 40), data.get("firmwareVersion")
    if at is None or not isinstance(firmware, str) or not firmware.strip():
        return
    if at > time.time() + 600:         # a wrong clock would hide every later report
        print(f"[mqtt] badge {machine_id}: reportedAt is in the future, report ignored")
        return
    # What the badge cannot measure is absent, never 0 or false.
    sample = {"batteryPercent": number("batteryPercent", 0, 100), "wifiRssiDbm": number("wifiRssiDbm", -200, 50),
              "uptimeSec": number("uptimeSec", 0, 2 ** 40),
              "charging": data.get("charging") if isinstance(data.get("charging"), bool) else None}
    cur.execute("UPDATE machines SET last_report=%s::jsonb, reported_at=to_timestamp(%s), firmware_version=%s"
                " WHERE id=%s AND (reported_at IS NULL OR reported_at < to_timestamp(%s))",
                (json.dumps({k: v for k, v in sample.items() if v is not None}), at, firmware.strip()[:32],
                 machine_id, at))


def _on_command_result(cur, machine_id: int, data: dict):
    status = data.get("status")
    if status not in ("ACCEPTED", "SUCCEEDED", "FAILED", "EXPIRED"):
        return
    # sent_at: an answer proves it arrived, even if the broker never said so.
    cur.execute("UPDATE badge_commands SET status=%s, error_code=%s, sent_at=COALESCE(sent_at, NOW()),"
                " updated_at=NOW() WHERE command_id=%s AND machine_id=%s AND status = ANY(%s)",
                (status, _error_code(data) if status == "FAILED" else None, str(data.get("commandId")), machine_id,
                 ["PENDING", "MESSAGE_SENT"] + (["ACCEPTED"] if status != "ACCEPTED" else [])))


_sync_retry_at: Dict[int, float] = {}


def _mqtt_tick():
    """Every few seconds: close what nobody answered, and send what is still waiting."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE machine_operations SET status='FAILED', error_code='ACK_TIMEOUT', updated_at=NOW()"
                        " WHERE status IN ('PENDING', 'MESSAGE_SENT') AND deadline_at < NOW()"
                        " RETURNING machine_id, operation")
            for machine_id, operation in cur.fetchall():
                if operation == "REGISTER":
                    _after_registration(cur, machine_id)
            # Broker never said it had the message: not delivered. Unless it is
            # only that answer that went missing; then nobody knows.
            cur.execute("UPDATE badge_commands SET updated_at=NOW(),"
                        "   status = CASE WHEN sent_at IS NULL AND error_code IS DISTINCT FROM 'MQTT_PUBACK_TIMEOUT'"
                        "                 THEN 'FAILED' ELSE 'TIMED_OUT' END,"
                        "   error_code = CASE WHEN sent_at IS NULL THEN COALESCE(error_code, 'NOT_DELIVERED') END"
                        " WHERE status IN ('PENDING', 'MESSAGE_SENT', 'ACCEPTED') AND deadline_at < NOW()")
            # Members leave clubs in several places that know nothing of
            # badges. Theirs must stop showing them.
            gone = ("mc.device_uuid IS NOT NULL AND mc.assignment_id IS NOT NULL AND mc.status <> 'retired'"
                    " AND NOT EXISTS (SELECT 1 FROM club_memberships m"
                    "                 WHERE m.username = mc.bound_username AND m.club_id = mc.club_id)")
            cur.execute(f"SELECT mc.id FROM machines mc WHERE {gone}")
            left = [r[0] for r in cur.fetchall()]
    for machine_id in left:
        with _machine_lock(machine_id), get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE machines mc SET bound_username=NULL, bound_by=NULL, bound_at=NULL,"
                            "   status = CASE WHEN status='active' THEN 'pending' ELSE status END"
                            f" WHERE mc.id=%s AND {gone}", (machine_id,))
                if cur.rowcount:
                    _wearer_changed(cur, machine_id)
    if _mqtt_client is None or not _mqtt_client.ready:
        return
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM machines mc WHERE device_uuid IS NOT NULL AND (clear_retained OR EXISTS ("
                        "   SELECT 1 FROM machine_operations o WHERE o.machine_id = mc.id"
                        "   AND operation='PROFILE_UPDATE' AND status='PENDING')) ORDER BY id")
            waiting = [r[0] for r in cur.fetchall()]
    now = time.monotonic()
    for machine_id in waiting:
        if _sync_retry_at.get(machine_id, 0) > now:
            continue
        try:
            _sync_badge(machine_id)
            _sync_retry_at.pop(machine_id, None)
        except BrokerError as e:
            print(f"[devices] badge {machine_id}: {e.code}")
            _sync_retry_at[machine_id] = now + 60
            if e.code != "MQTT_REJECTED":
                return          # it is the broker, not this badge


# ---------------- suspend / reactivate / retire
def _change_lifecycle(cur, machine_id: int, action: str, reason: str,
                      description: Optional[str], actor: str) -> tuple:
    """
    Suspend, reactivate or retire, for either kind of badge. Returns (serial,
    when). Permission is the caller's to check. Call it last in a transaction:
    EMQX is changed inside it, so if EMQX refuses, nothing is recorded here,
    and every call to it is safe to repeat.
    """
    cur.execute("SELECT serial, status, bound_username, device_uuid IS NOT NULL FROM machines"
                " WHERE id=%s FOR UPDATE", (machine_id,))
    serial, status, bound, is_device = cur.fetchone()
    if status == "retired":
        raise HTTPException(status_code=409, detail="此機台已除役，無法再變更")
    if action == "suspend" and status == "disabled":
        raise HTTPException(status_code=409, detail="此機台已經是停用狀態")
    if action == "reactivate" and status != "disabled":
        raise HTTPException(status_code=409, detail="此機台不是停用狀態，不需要恢復")
    new = {"suspend": "disabled", "retire": "retired",
           "reactivate": "active" if bound else "pending"}[action]
    cur.execute("UPDATE machines SET status=%s WHERE id=%s", (new, machine_id))
    if action == "retire":
        cur.execute("DELETE FROM machine_pairings WHERE machine_id=%s", (machine_id,))
        cur.execute("UPDATE machine_tokens SET revoked_at = NOW()"
                    " WHERE machine_id=%s AND revoked_at IS NULL", (machine_id,))
        if is_device:
            cur.execute("UPDATE machine_operations SET status='FAILED', error_code='RETIRED', updated_at=NOW()"
                        " WHERE machine_id=%s AND status IN ('PENDING', 'MESSAGE_SENT')", (machine_id,))
            cur.execute("UPDATE machines SET clear_retained=TRUE WHERE id=%s", (machine_id,))
    if action != "reactivate":
        _cancel_commands(cur, machine_id, _DEVICE_ACTIONS[action][0])
    cur.execute("INSERT INTO machine_events (machine_id, action, reason, description, actor)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING created_at",
                (machine_id, action, reason, (description or "").strip() or None, actor))
    at = cur.fetchone()[0]
    if is_device:
        # Its MQTT username is its serial. No new token from us, and a ban in
        # EMQX for the one it still holds.
        from api import _emqx
        with _emqx_errors():
            if action == "reactivate":
                _emqx.unban(serial)
            else:
                _emqx.ban(serial, reason)
                _emqx.kick(serial)
    return serial, at


def _find_device(cur, device_id: str, user: dict) -> tuple:
    """(row id, public id) for a deviceId, or the plain number of a pairing-code badge."""
    by_number = re.fullmatch(r"[0-9]{1,9}", device_id)
    cur.execute(f"SELECT id, COALESCE(device_uuid::text, id::text) FROM machines"
                f" WHERE {'id' if by_number else 'device_uuid::text'} = %s",
                (int(device_id) if by_number else device_id.lower(),))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="找不到此機台或無權限")
    _load_machine_for(cur, row[0], user)
    return row


def _device_lifecycle(device_id: str, action: str, req: DeviceLifecycleRequest, user: dict) -> dict:
    with get_db() as conn:
        with conn.cursor() as cur:
            machine_id, public_id = _find_device(cur, device_id, user)
    with _machine_lock(machine_id):
        with get_db() as conn:
            with conn.cursor() as cur:
                serial, at = _change_lifecycle(cur, machine_id, action, req.reason,
                                               req.description, user["username"])
        _sync_quietly(machine_id)
    status, at_field = _DEVICE_ACTIONS[action]
    return {"deviceId": public_id, "deviceSn": serial, "status": status,
            at_field: _unix(at), "reason": req.reason}


@app.post("/api/devices/{device_id}/suspend")
def suspend_device(device_id: str, req: DeviceLifecycleRequest,
                   user: dict = Depends(require_club_admin_or_above)):
    return _device_lifecycle(device_id, "suspend", req, user)


@app.post("/api/devices/{device_id}/reactivate")
def reactivate_device(device_id: str, req: DeviceLifecycleRequest,
                      user: dict = Depends(require_club_admin_or_above)):
    return _device_lifecycle(device_id, "reactivate", req, user)


@app.post("/api/devices/{device_id}/retire")
def retire_device(device_id: str, req: DeviceLifecycleRequest,
                  user: dict = Depends(require_club_admin_or_above)):
    # All or nothing: had revoking failed, this would have been an error.
    return {**_device_lifecycle(device_id, "retire", req, user), "credentialsRevoked": True}


# ---------------- what a badge shows
class BadgeProfile(BaseModel):
    name:             str = Field(min_length=1, max_length=100)
    jobTitle:         Optional[str] = Field(None, max_length=100)
    organization:     Optional[str] = Field(None, max_length=100)
    organizationUnit: Optional[str] = Field(None, max_length=100)
    role:             Optional[str] = Field(None, max_length=100)
    logoUrl:          Optional[str] = Field(None, max_length=500)


class BadgeProfileRequest(BaseModel):
    revision: Optional[int] = None
    profile:  BadgeProfile


# The latest registration (reg) and the latest delivery of the current profile
# (upd), to join onto `machines mc`.
_BADGE_STATE_SQL = (
    " LEFT JOIN LATERAL (SELECT status, error_code FROM machine_operations o WHERE o.machine_id = mc.id"
    "   AND o.operation='REGISTER' ORDER BY o.id DESC LIMIT 1) reg ON TRUE"
    " LEFT JOIN LATERAL (SELECT operation_id, status, error_code FROM machine_operations o"
    "   WHERE o.machine_id = mc.id AND o.operation='PROFILE_UPDATE' AND o.assignment_id = mc.assignment_id"
    "   AND o.revision = mc.profile_revision ORDER BY o.id DESC LIMIT 1) upd ON TRUE")
# Someone wearing several shows on the one bound last.
_CURRENT_BADGE_SQL = ("mc.device_uuid IS NOT NULL AND mc.status <> 'retired'"
                      " AND mc.assignment_id IS NOT NULL ORDER BY mc.bound_at DESC NULLS LAST, mc.id DESC LIMIT 1")


def _my_badge(cur, username: str) -> Optional[dict]:
    cur.execute("SELECT mc.id, mc.device_uuid, mc.serial, mc.name, c.name, mc.status, mc.profile_revision, mc.profile,"
                "       mc.last_seen_at, mc.last_report, mc.reported_at, reg.status, reg.error_code,"
                "       upd.operation_id, upd.status, upd.error_code, mc.profile_edited_at"
                " FROM machines mc LEFT JOIN clubs c ON c.id = mc.club_id" + _BADGE_STATE_SQL +
                " WHERE mc.bound_username=%s AND " + _CURRENT_BADGE_SQL, (username,))
    r = cur.fetchone()
    return r and {
        "id": r[0], "deviceId": str(r[1]), "deviceSn": r[2], "name": r[3] or "", "clubName": r[4] or "",
        "status": _device_status(r[5]), "revision": r[6], "profile": r[7] or {},
        "lastSeenAt": _iso(r[8]), "onlineSeconds": _device_online_seconds(),
        "report": r[9] or {}, "reportedAt": _iso(r[10]),
        "registrationStatus": r[11], "registrationError": r[12],
        "operationId": r[13], "profileStatus": r[14], "profileError": r[15], "edited": r[16] is not None,
    }


@app.get("/api/badge/me")
def get_my_badge(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            return {"badge": _my_badge(cur, user["username"])}


@app.put("/api/badge/me", status_code=202)
def update_my_badge(req: BadgeProfileRequest, user: dict = Depends(get_current_user)):
    """
    Replace what the caller's own badge shows. 202 once the broker has it
    (MESSAGE_SENT); PENDING if it has to wait for the badge to finish
    registering. Sending the same again continues the delivery, or starts a
    new one of the same revision if it had failed.
    """
    profile = _clean_profile(req.profile.model_dump())
    if "name" not in profile:
        raise HTTPException(status_code=400, detail="請填寫名牌上的姓名")
    if "logoUrl" in profile and not re.fullmatch(r"https?://[^\s/]+\S*", profile["logoUrl"]):
        raise HTTPException(status_code=400, detail="Logo 網址要以 http:// 或 https:// 開頭")
    with get_db() as conn:
        with conn.cursor() as cur:
            badge = _my_badge(cur, user["username"])
    if not badge:
        raise HTTPException(status_code=404, detail="你目前沒有綁定名牌，請聯絡分會幹部")
    with _machine_lock(badge["id"]):
        with get_db() as conn:
            with conn.cursor() as cur:
                badge, before = _my_badge(cur, user["username"]), badge
                if not badge or badge["id"] != before["id"]:
                    raise HTTPException(status_code=409, detail="你的名牌剛剛換了，請重新整理")
                if badge["status"] != "ACTIVE":
                    raise HTTPException(status_code=409, detail="你的名牌目前停用中，無法更新")
                current, base = badge["revision"], req.revision
                # base == current - 1: the answer to this very edit got lost.
                if profile == badge["profile"] and base in (None, current, current - 1):
                    if badge["profileStatus"] in (None, "FAILED"):
                        _queue_profile(cur, badge["id"])
                elif base != current and (base is not None or badge["edited"]):
                    raise HTTPException(status_code=409, detail="名牌內容已經被改過，請重新整理後再修改")
                else:
                    cur.execute("UPDATE machines SET profile=%s::jsonb, profile_revision = profile_revision + 1,"
                                " profile_edited_at=NOW() WHERE id=%s", (json.dumps(profile), badge["id"]))
                    _queue_profile(cur, badge["id"])
        _sync_badge(badge["id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            return _profile_delivery(cur, badge["id"])


def _queue_profile(cur, machine_id: int):
    cur.execute("SELECT assignment_id, profile_revision FROM machines WHERE id=%s", (machine_id,))
    _new_operation(cur, machine_id, "PROFILE_UPDATE", *cur.fetchone())


def _profile_delivery(cur, machine_id: int) -> dict:
    cur.execute("SELECT upd.operation_id, mc.device_uuid, mc.profile_revision, upd.status"
                " FROM machines mc" + _BADGE_STATE_SQL + " WHERE mc.id=%s", (machine_id,))
    op, device_uuid, revision, status = cur.fetchone()
    return {"operationId": op, "deviceId": str(device_uuid), "revision": revision, "status": status}


@app.post("/api/devices/{device_id}/profile/resend", status_code=202)
def resend_badge_profile(device_id: str, user: dict = Depends(require_club_admin_or_above)):
    """Send the current profile again: same revision, new operation."""
    with get_db() as conn:
        with conn.cursor() as cur:
            machine_id, _ = _find_device(cur, device_id, user)
    with _machine_lock(machine_id):
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, assignment_id FROM machines WHERE id=%s", (machine_id,))
                status, assignment = cur.fetchone()
                if not assignment or status == "retired":
                    raise HTTPException(status_code=409, detail="這台名牌目前沒有要顯示的會員")
                _queue_profile(cur, machine_id)
        _sync_badge(machine_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            return _profile_delivery(cur, machine_id)


# ------------------------------------------------------------------ activities（活動與抽人亮燈）
# An activity has participants, optionally in (nested) groups, who check in on
# the day. POST /api/command picks one of them at random and lights up the
# badge they wear. Activities belong to a club and are for its admins.

_PUBLIC_ID = {"activity": "ACT", "group": "G", "participant": "P"}


def _pub(kind: str, n: Optional[int]) -> Optional[str]:
    return None if n is None else f"{_PUBLIC_ID[kind]}-{n}"


def _unpub(kind: str, value: str) -> int:
    m = re.fullmatch(_PUBLIC_ID[kind] + r"-([0-9]{1,9})", value or "")
    if not m:
        raise HTTPException(status_code=404, detail={"activity": "找不到此活動或無權限", "group": "找不到這個組別",
                                                     "participant": "找不到這位參加者"}[kind])
    return int(m[1])


class ActivityCreateRequest(BaseModel):
    name:    str = Field(min_length=1, max_length=100)
    club_id: Optional[int] = None      # system_admin only; without one it is open to every club


class ActivityUpdateRequest(BaseModel):
    name:   Optional[str] = Field(None, min_length=1, max_length=100)
    status: Optional[str] = Field(None, pattern=r"^(DRAFT|ACTIVE|FINISHED)$")


class GroupRequest(BaseModel):
    name:     str = Field(min_length=1, max_length=100)
    parentId: Optional[str] = None     # only when creating


class ParticipantsAddRequest(BaseModel):
    usernames: List[str] = Field(min_length=1, max_length=5000)
    groupId:   Optional[str] = None


class ParticipantsUpdateRequest(BaseModel):
    participantIds: List[str] = Field(min_length=1, max_length=5000)
    checkedIn:      Optional[bool] = None
    groupId:        Optional[str] = None     # sent as null: out of every group


class HighlightParameters(BaseModel):
    durationMs: int = Field(ge=1000, le=60000)
    intervalMs: int = Field(ge=100, le=5000)


class BadgeCommandRequest(BaseModel):
    requestId:   str = Field(min_length=1, max_length=100)
    activityId:  str
    groupId:     Optional[str] = None
    commandType: str = Field(pattern=r"^HIGHLIGHT_BADGE$")
    parameters:  HighlightParameters


def _load_activity(cur, activity_id: str, user: dict, editing: bool = False) -> tuple:
    """(id, club_id, name, status) of an activity this admin may manage. club_id None: open to
    every club, and only system admins manage it."""
    cur.execute("SELECT id, club_id, name, status FROM activities WHERE id=%s", (_unpub("activity", activity_id),))
    row = cur.fetchone()
    if not row or (user["role"] != "system_admin" and (row[1] is None or row[1] != user["club_id"])):
        raise HTTPException(status_code=404, detail="找不到此活動或無權限")
    if editing and row[3] == "FINISHED":
        raise HTTPException(status_code=409, detail="活動已結束，要修改請先重新開始")
    return row


def _load_group(cur, aid: int, group_id: Optional[str]) -> Optional[int]:
    if group_id is None:
        return None
    gid = _unpub("group", group_id)
    cur.execute("SELECT 1 FROM activity_groups WHERE id=%s AND activity_id=%s", (gid, aid))
    if not cur.fetchone():
        raise HTTPException(status_code=404, detail="找不到這個組別")
    return gid


def _required_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="請填寫名稱")
    return name


def _participants(cur, aid: int) -> list:
    """Everyone in the activity; `problem` is why a draw would pass them over, None if it would not."""
    cur.execute("SELECT p.id, p.username, u.name_zh, u.name_en, p.group_id, p.checked_in_at, mc.id, mc.name, mc.serial,"
                "       mc.status, mc.assignment_id, mc.last_seen_at > NOW() - %s * INTERVAL '1 second',"
                "       reg.status, upd.status,"
                "       (SELECT string_agg(c.name, '、' ORDER BY lower(c.name)) FROM club_memberships m"
                "         JOIN clubs c ON c.id = m.club_id WHERE m.username = p.username)"
                " FROM activity_participants p JOIN users u USING (username)"
                " LEFT JOIN LATERAL (SELECT mc.* FROM machines mc WHERE mc.bound_username = p.username AND "
                + _CURRENT_BADGE_SQL + ") mc ON TRUE" + _BADGE_STATE_SQL +
                " WHERE p.activity_id=%s ORDER BY p.id", (_device_online_seconds(), aid))
    out = []
    for r in cur.fetchall():
        problem = ("NOT_CHECKED_IN" if not r[5] else "NO_BADGE" if r[6] is None
                   else "BADGE_SUSPENDED" if r[9] != "active" else "NOT_REGISTERED" if r[12] != "REGISTERED"
                   else "OFFLINE" if not r[11] else "PROFILE_NOT_SHOWN" if r[13] != "APPLIED" else None)
        out.append({"id": r[0], "username": r[1], "nameZh": r[2] or "", "nameEn": r[3] or "", "groupId": r[4],
                    "checkedInAt": r[5], "machineId": r[6], "badge": (r[7] or r[8]) if r[6] else None,
                    "assignmentId": r[10], "problem": problem, "clubNames": r[14] or ""})
    return out


@app.get("/api/activities")
def list_activities(club_id: Optional[int] = Query(None), user: dict = Depends(require_club_admin_or_above)):
    scope = _machine_club_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT a.id, a.name, a.status, a.created_at, c.name, COUNT(p.id), COUNT(p.checked_in_at)"
                        " FROM activities a LEFT JOIN clubs c ON c.id = a.club_id"
                        " LEFT JOIN activity_participants p ON p.activity_id = a.id"
                        " WHERE %s::int IS NULL OR a.club_id = %s GROUP BY a.id, c.name ORDER BY a.id DESC",
                        (scope, scope))
            return [{"activityId": _pub("activity", r[0]), "name": r[1], "status": r[2], "createdAt": _iso(r[3]),
                     "clubName": r[4], "participants": r[5], "checkedIn": r[6]} for r in cur.fetchall()]


@app.post("/api/activities", status_code=201)
def create_activity(req: ActivityCreateRequest, user: dict = Depends(require_club_admin_or_above)):
    club_id = _machine_club_scope(user, req.club_id)     # None only for a system admin: every club
    with get_db() as conn:
        with conn.cursor() as cur:
            if club_id is not None:
                cur.execute("SELECT 1 FROM clubs WHERE id=%s", (club_id,))
                if not cur.fetchone():
                    raise HTTPException(status_code=400, detail="找不到此分會")
            cur.execute("INSERT INTO activities (club_id, name, created_by) VALUES (%s, %s, %s) RETURNING id",
                        (club_id, _required_name(req.name), user["username"]))
            return {"activityId": _pub("activity", cur.fetchone()[0])}


@app.get("/api/activities/{activity_id}")
def get_activity(activity_id: str, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            aid, club_id, name, status = _load_activity(cur, activity_id, user)
            cur.execute("SELECT id, name, parent_id FROM activity_groups WHERE activity_id=%s ORDER BY id", (aid,))
            groups = [{"groupId": _pub("group", g[0]), "name": g[1], "parentId": _pub("group", g[2])}
                      for g in cur.fetchall()]
            people = [{"participantId": _pub("participant", p["id"]), "groupId": _pub("group", p["groupId"]),
                       "checkedInAt": _iso(p["checkedInAt"]),
                       **{k: p[k] for k in ("username", "nameZh", "nameEn", "clubNames", "badge", "problem")}}
                      for p in _participants(cur, aid)]
            cur.execute("SELECT b.command_id, b.participant_id, b.username, u.name_zh, u.name_en, b.group_id, g.name,"
                        "       b.status, b.error_code, b.created_at"
                        " FROM badge_commands b LEFT JOIN users u USING (username)"
                        " LEFT JOIN activity_groups g ON g.id = b.group_id"
                        " WHERE b.activity_id=%s ORDER BY b.id DESC LIMIT 20", (aid,))
            commands = [{"commandId": c[0], "participantId": _pub("participant", c[1]),
                         "name": " ".join(x for x in c[3:5] if x) or c[2], "groupId": _pub("group", c[5]),
                         "groupName": c[6] or "", "status": c[7], "errorCode": c[8], "createdAt": _iso(c[9])}
                        for c in cur.fetchall()]
    return {"activityId": activity_id, "clubId": club_id, "name": name, "status": status,
            "groups": groups, "participants": people, "commands": commands}


@app.put("/api/activities/{activity_id}")
def update_activity(activity_id: str, req: ActivityUpdateRequest, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            aid, _, name, status = _load_activity(cur, activity_id, user)
            cur.execute("UPDATE activities SET name=%s, status=%s WHERE id=%s",
                        (_required_name(req.name) if req.name is not None else name, req.status or status, aid))
    return {"ok": True}


@app.delete("/api/activities/{activity_id}")
def delete_activity(activity_id: str, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM activities WHERE id=%s", (_load_activity(cur, activity_id, user)[0],))
    return {"ok": True}


@app.post("/api/activities/{activity_id}/groups", status_code=201)
def create_group(activity_id: str, req: GroupRequest, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            aid = _load_activity(cur, activity_id, user, editing=True)[0]
            cur.execute("INSERT INTO activity_groups (activity_id, parent_id, name) VALUES (%s, %s, %s) RETURNING id",
                        (aid, _load_group(cur, aid, req.parentId), _required_name(req.name)))
            return {"groupId": _pub("group", cur.fetchone()[0])}


@app.put("/api/activities/{activity_id}/groups/{group_id}")
def rename_group(activity_id: str, group_id: str, req: GroupRequest,
                 user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            aid = _load_activity(cur, activity_id, user, editing=True)[0]
            cur.execute("UPDATE activity_groups SET name=%s WHERE id=%s",
                        (_required_name(req.name), _load_group(cur, aid, group_id)))
    return {"ok": True}


@app.delete("/api/activities/{activity_id}/groups/{group_id}")
def delete_group(activity_id: str, group_id: str, user: dict = Depends(require_club_admin_or_above)):
    """Its subgroups go too; the people stay in the activity, without a group."""
    with get_db() as conn:
        with conn.cursor() as cur:
            aid = _load_activity(cur, activity_id, user, editing=True)[0]
            cur.execute("DELETE FROM activity_groups WHERE id=%s", (_load_group(cur, aid, group_id),))
    return {"ok": True}


@app.post("/api/activities/{activity_id}/participants")
def add_participants(activity_id: str, req: ParticipantsAddRequest,
                     user: dict = Depends(require_club_admin_or_above)):
    """Members of the activity's club, or of any club. Anyone already in it is left as they are."""
    names = list(dict.fromkeys(req.usernames))
    with get_db() as conn:
        with conn.cursor() as cur:
            aid, club_id, _, _ = _load_activity(cur, activity_id, user, editing=True)
            gid = _load_group(cur, aid, req.groupId)
            cur.execute("SELECT m.username FROM club_memberships m JOIN users u USING (username)"
                        " WHERE (%s::int IS NULL OR m.club_id=%s) AND u.status <> 'pending'"
                        "   AND m.username = ANY(%s)", (club_id, club_id, names))
            known = {r[0] for r in cur.fetchall()}
            unknown = [n for n in names if n not in known]
            if unknown:
                raise HTTPException(status_code=400, detail=("這些人不是任何分會的會員：" if club_id is None else "這些人不是本分會的會員：") + "、".join(unknown[:10]))
            psycopg2.extras.execute_values(
                cur, "INSERT INTO activity_participants (activity_id, username, group_id) VALUES %s"
                     " ON CONFLICT (activity_id, username) DO NOTHING RETURNING id",
                [(aid, n, gid) for n in names], page_size=500)
            return {"added": len(cur.fetchall())}


@app.put("/api/activities/{activity_id}/participants")
def update_participants(activity_id: str, req: ParticipantsUpdateRequest,
                        user: dict = Depends(require_club_admin_or_above)):
    """Check people in or out, or move them to another group."""
    ids = [_unpub("participant", p) for p in req.participantIds]
    with get_db() as conn:
        with conn.cursor() as cur:
            aid = _load_activity(cur, activity_id, user, editing=True)[0]
            if req.checkedIn is not None:
                cur.execute("UPDATE activity_participants"
                            " SET checked_in_at = CASE WHEN %s THEN COALESCE(checked_in_at, NOW()) END"
                            " WHERE activity_id=%s AND id = ANY(%s)", (req.checkedIn, aid, ids))
            if "groupId" in req.model_fields_set:
                cur.execute("UPDATE activity_participants SET group_id=%s WHERE activity_id=%s AND id = ANY(%s)",
                            (_load_group(cur, aid, req.groupId), aid, ids))
    return {"ok": True}


@app.delete("/api/activities/{activity_id}/participants/{participant_id}")
def remove_participant(activity_id: str, participant_id: str, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            aid = _load_activity(cur, activity_id, user, editing=True)[0]
            cur.execute("DELETE FROM activity_participants WHERE activity_id=%s AND id=%s",
                        (aid, _unpub("participant", participant_id)))
    return {"ok": True}


# ---------------- the draw
def _cancel_commands(cur, machine_id: int, error_code: str):
    cur.execute("UPDATE badge_commands SET status='FAILED', error_code=%s, updated_at=NOW()"
                " WHERE machine_id=%s AND status IN ('PENDING', 'MESSAGE_SENT', 'ACCEPTED')",
                (error_code, machine_id))


def _group_and_below(cur, aid: int, gid: int) -> set:
    cur.execute("WITH RECURSIVE t AS (SELECT id FROM activity_groups WHERE id=%s AND activity_id=%s"
                "  UNION SELECT g.id FROM activity_groups g JOIN t ON g.parent_id = t.id) SELECT id FROM t", (gid, aid))
    return {r[0] for r in cur.fetchall()}


@app.post("/api/command", status_code=202)
def badge_command(req: BadgeCommandRequest, user: dict = Depends(require_club_admin_or_above)):
    """
    Light up the badge of one random participant who is checked in and whose
    badge can show it. The pick is saved under requestId before anything is
    sent: repeating the request never draws someone else.
    """
    import secrets
    params = req.parameters.model_dump()
    with get_db() as conn:
        with conn.cursor() as cur:
            aid, _, _, status = _load_activity(cur, req.activityId, user)
            gid = _load_group(cur, aid, req.groupId)
            find = "SELECT id, group_id, parameters FROM badge_commands WHERE activity_id=%s AND request_id=%s"
            cur.execute(find, (aid, req.requestId))
            row = cur.fetchone()
            if not row:
                if status != "ACTIVE":
                    raise HTTPException(status_code=409, detail="活動不在進行中，不能抽人")
                groups = _group_and_below(cur, aid, gid) if gid else None
                pool = [p for p in _participants(cur, aid)
                        if p["problem"] is None and (groups is None or p["groupId"] in groups)]
                if not pool:
                    raise HTTPException(status_code=409, detail="沒有符合條件的人：要已報到，而且名牌在線、已顯示本人的資料")
                pick = secrets.choice(pool)
                cur.execute("SELECT nextval('badge_commands_id_seq')")
                n = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO badge_commands (id, command_id, activity_id, request_id, group_id, participant_id,"
                    "   username, machine_id, assignment_id, command_type, parameters, created_by, expires_at, deadline_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,"
                    "   NOW() + %s * INTERVAL '1 second', NOW() + %s * INTERVAL '1 second')"
                    " ON CONFLICT (activity_id, request_id) DO NOTHING",
                    (n, f"CMD-{n:04d}", aid, req.requestId, gid, pick["id"], pick["username"], pick["machineId"],
                     pick["assignmentId"], req.commandType, json.dumps(params), user["username"], COMMAND_TTL_SECONDS,
                     COMMAND_TTL_SECONDS + params["durationMs"] / 1000 + COMMAND_GRACE_SECONDS))
                cur.execute(find, (aid, req.requestId))
                row = cur.fetchone()
            if (row[1], row[2]) != (gid, params):
                raise HTTPException(status_code=409, detail="這個 requestId 已用在另一次抽選，請換一個")
    return _send_command(row[0])


def _send_command(cid: int) -> dict:
    def load(cur):
        cur.execute("SELECT b.command_id, b.participant_id, mc.device_uuid, b.status, b.sent_at, b.expires_at,"
                    "       b.expires_at > NOW(), mc.serial, b.command_type, b.assignment_id, b.parameters, b.machine_id"
                    " FROM badge_commands b JOIN machines mc ON mc.id = b.machine_id WHERE b.id=%s", (cid,))
        return cur.fetchone()
    with get_db() as conn:
        with conn.cursor() as cur:
            machine_id = load(cur)[11]
    with _machine_lock(machine_id):
        with get_db() as conn:
            with conn.cursor() as cur:
                c = load(cur)
        if c[4] is None:
            if c[3] != "PENDING" or not c[6]:
                raise HTTPException(status_code=409, detail="上次抽選沒有送達名牌，已經過期，請重新抽一次")
            try:
                _publish(_device_topic(c[7], "commands/request"), {
                    "commandId": c[0], "commandType": c[8], "assignmentId": c[9], "parameters": c[10],
                    "expiresAt": _unix(c[5])})
            except BrokerError as e:
                # Still PENDING: the same requestId tries again, same badge, until it expires.
                with get_db() as conn:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE badge_commands SET error_code=%s, updated_at=NOW()"
                                    " WHERE id=%s AND status='PENDING'", (e.code, cid))
                raise
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE badge_commands SET sent_at=COALESCE(sent_at, NOW()), updated_at=NOW(),"
                                "   error_code = CASE WHEN status='PENDING' THEN NULL ELSE error_code END,"
                                "   status = CASE WHEN status='PENDING' THEN 'MESSAGE_SENT' ELSE status END"
                                " WHERE id=%s", (cid,))
                    c = load(cur)
    return {"commandId": c[0], "participantId": _pub("participant", c[1]), "deviceId": str(c[2]), "status": c[3]}


# ------------------------------------------------------------------ upload
@app.post("/api/upload/presign")
def presign_upload(req: PresignRequest, user: dict = Depends(require_club_admin_or_above)):
    ext = req.filename.rsplit(".", 1)[-1].lower() if "." in req.filename else "jpg"
    tw_tz = timezone(timedelta(hours=8))
    ts = datetime.now(tw_tz).strftime("%H%M%S")
    # Files for a known club are filed under media/clubs/{id}/; otherwise flat media/.
    # A club admin files only under their own club (分會管理 is open to them).
    if req.club_id:
        _social_scope(user, req.club_id)
    base = f"media/clubs/{req.club_id}" if req.club_id else "media"
    if req.meeting_date and req.meeting_no:
        key = f"{base}/{req.meeting_date}_No{req.meeting_no}_{ts}_{uuid.uuid4().hex[:8]}.{ext}"
    elif req.meeting_date:
        key = f"{base}/{req.meeting_date}_{ts}_{uuid.uuid4().hex[:8]}.{ext}"
    else:
        key = f"{base}/{ts}_{uuid.uuid4()}.{ext}"
    upload_url = _store_presign_put(key, req.content_type, 300)
    return {"uploadUrl": upload_url, "publicUrl": _store_url(key)}


# ------------------------------------------------------------------ word render
# A club that uploaded its own Word template gets its PDF and JPG in that
# layout, not the web one. The browser fills the template (the same
# lib/wordExport.js the 下載 Word button uses, so the files agree to the
# letter) and sends the .docx here; LibreOffice lays it out and poppler cuts
# the pages into JPGs.
#
# Only where LibreOffice is installed: the Azure VM's API image (Dockerfile.api).
# Elsewhere (Vercel) `available` is false and the page keeps the web layout.

_WORD_RENDER_LOCK = __import__("threading").Lock()   # one LibreOffice at a time on a 1-vCPU VM
_WORD_RENDER_MAX = 20 * 1024 * 1024
# On the 1 GB VM a one-page agenda has taken over 90 s while Chromium is also
# running (an export_agenda render). The web page's own fetch waits as long.
_WORD_RENDER_TIMEOUT = 240


def _soffice() -> Optional[str]:
    import shutil
    return shutil.which("soffice") or shutil.which("libreoffice")


@app.get("/api/word-render")
def word_render_status(user: dict = Depends(get_current_user)):
    import shutil
    return {"available": bool(_soffice() and shutil.which("pdftoppm"))}


class WordRenderRequest(BaseModel):
    docx: str                          # base64, or a data: URL
    formats: List[str] = ["pdf"]       # pdf and/or jpg
    dpi: int = 150


@app.post("/api/word-render")
def word_render(req: WordRenderRequest, user: dict = Depends(get_current_user)):
    import base64
    import shutil
    import subprocess
    import tempfile

    soffice = _soffice()
    if not soffice or not shutil.which("pdftoppm"):
        raise HTTPException(status_code=503, detail="這個環境沒有 Word 轉檔功能")
    formats = [f for f in req.formats if f in ("pdf", "jpg")] or ["pdf"]
    b64 = req.docx[req.docx.find(",") + 1:] if req.docx.startswith("data:") else req.docx
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(status_code=400, detail="docx 不是有效的 base64")
    if len(raw) > _WORD_RENDER_MAX:
        raise HTTPException(status_code=400, detail="Word 檔太大")
    if raw[:2] != b"PK":
        raise HTTPException(status_code=400, detail="這不是 Word（.docx）檔")

    with tempfile.TemporaryDirectory(prefix="wordrender_") as tmp:
        src = os.path.join(tmp, "agenda.docx")
        with open(src, "wb") as fh:
            fh.write(raw)
        # Own profile directory: LibreOffice refuses to start when another
        # instance holds the default one, and the API user's home may be read-only.
        profile = "file:///" + os.path.join(tmp, "profile").replace("\\", "/").lstrip("/")
        with _WORD_RENDER_LOCK:
            try:
                subprocess.run([soffice, f"-env:UserInstallation={profile}", "--headless",
                                "--convert-to", "pdf", "--outdir", tmp, src],
                               check=True, timeout=_WORD_RENDER_TIMEOUT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                raise HTTPException(status_code=504, detail="Word 轉檔逾時")
            except subprocess.CalledProcessError:
                raise HTTPException(status_code=502, detail="Word 轉檔失敗")
        pdf_path = os.path.join(tmp, "agenda.pdf")
        if not os.path.exists(pdf_path):
            raise HTTPException(status_code=502, detail="Word 轉檔失敗")
        out = {}
        if "pdf" in formats:
            with open(pdf_path, "rb") as fh:
                out["pdf"] = "data:application/pdf;base64," + base64.b64encode(fh.read()).decode()
        if "jpg" in formats:
            dpi = max(72, min(int(req.dpi or 150), 300))
            try:
                subprocess.run(["pdftoppm", "-r", str(dpi), "-jpeg", "-jpegopt", "quality=92",
                                pdf_path, os.path.join(tmp, "page")],
                               check=True, timeout=_WORD_RENDER_TIMEOUT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                raise HTTPException(status_code=502, detail="PDF 轉 JPG 失敗")
            pages = sorted((f for f in os.listdir(tmp) if f.startswith("page") and f.endswith(".jpg")),
                           key=lambda f: int(re.sub(r"\D", "", f) or 0))
            jpgs = []
            for name in pages:
                with open(os.path.join(tmp, name), "rb") as fh:
                    jpgs.append("data:image/jpeg;base64," + base64.b64encode(fh.read()).decode())
            out["jpg"] = jpgs
    return out


# ------------------------------------------------------------------ image proxy
@app.get("/api/image-proxy")
def image_proxy(
    url: str = Query(...),
    user: dict = Depends(get_current_user),
):
    key = _store_key(url)
    if not key:
        raise HTTPException(status_code=400, detail="Invalid image URL")
    try:
        data, content_type = _store_get(key)
    except Exception:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(content=data, media_type=content_type or "image/jpeg",
                    headers={"Cache-Control": "max-age=3600"})


# Blob deployments only (see the storage layer at the top). Like R2's public
# bucket, a file is readable by anyone holding its link — keys carry random
# parts — and needs no login, so links handed to Claude via MCP still work.
@app.get("/api/files/{key:path}")
def get_file(key: str):
    if not _blob_mode():
        raise HTTPException(status_code=404, detail="找不到檔案")
    _check_file_key(key)
    from azure.core.exceptions import ResourceNotFoundError
    from fastapi.responses import StreamingResponse
    try:
        dl = _blob().download_blob(key)
    except ResourceNotFoundError:
        raise HTTPException(status_code=404, detail="找不到檔案")
    props = dl.properties
    # Every key is written once — except an export's status.json, which the
    # render overwrites when it finishes.
    cache = "no-store" if key.endswith("/" + _EXPORT_STATUS_NAME) \
        else "public, max-age=31536000, immutable"
    headers = {"Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
    if props.size is not None:
        headers["Content-Length"] = str(props.size)
    return StreamingResponse(dl.chunks(), headers=headers,
                             media_type=props.content_settings.content_type or "application/octet-stream")


@app.put("/api/files/upload/{key:path}")
async def put_file(key: str, request: Request, ct: str = Query(...), exp: int = Query(...),
                   sig: str = Query(...)):
    """The blob stand-in for an R2 presigned PUT (_store_presign_put)."""
    if not _blob_mode():
        raise HTTPException(status_code=404, detail="找不到檔案")
    _check_file_key(key)
    if not hmac.compare_digest(sig, _upload_sig(key, ct, exp)):
        raise HTTPException(status_code=403, detail="上傳連結無效")
    if exp < time.time():
        raise HTTPException(status_code=403, detail="上傳連結已過期，請重新上傳")
    sent = (request.headers.get("content-type") or "").split(";", 1)[0].strip()
    if sent != ct.split(";", 1)[0].strip():
        raise HTTPException(status_code=400, detail="檔案類型與上傳連結不符")
    body = await request.body()
    if len(body) > _FILE_UPLOAD_MAX:
        raise HTTPException(status_code=413, detail="檔案太大")
    await run_in_threadpool(_store_put, key, body, ct)
    return Response(status_code=200)


# ------------------------------------------------------------------ roles sheet
# Server-side fetch of a club's Google Sheet role plan. The URL is *not* taken
# from the request — it is read from clubs.settings.roles_sheet_url (edited in
# the 版型 modal on /club) — so this endpoint cannot be pointed at an arbitrary
# host, and the browser never has to deal with Google's CORS rules.
_GS_ID_RE  = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_GS_GID_RE = re.compile(r"[#&?]gid=([0-9]+)")


def _sheet_csv_url(url: str) -> str:
    """Turn any Google Sheets link into its CSV export URL for the pinned tab."""
    if not url:
        raise HTTPException(status_code=400, detail="這個分會尚未設定 Google Sheet 網址")
    m = _GS_ID_RE.search(url)
    if not m or "docs.google.com" not in url:
        raise HTTPException(status_code=400, detail="網址格式不正確，請貼上 Google Sheet 的連結")
    gid = _GS_GID_RE.search(url)
    # No #gid= in the link means the first tab — which is rarely the roles tab,
    # so ask for an explicit one rather than silently importing the wrong sheet.
    if not gid:
        raise HTTPException(
            status_code=400,
            detail="網址缺少分頁編號（#gid=…），請在該分頁上複製網址列的完整連結",
        )
    return (
        f"https://docs.google.com/spreadsheets/d/{m.group(1)}"
        f"/export?format=csv&gid={gid.group(1)}"
    )


@app.get("/api/clubs/{club_id}/roles-sheet")
def fetch_roles_sheet(club_id: int, user: dict = Depends(require_club_admin_or_above)):
    if user["role"] != "system_admin" and user["club_id"] != club_id:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT settings FROM clubs WHERE id=%s", (club_id,))
            row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到此分會")

    settings = parse_jsonb(row[0])
    csv_url = _sheet_csv_url((settings.get("roles_sheet_url") or "").strip())

    import urllib.error
    import urllib.request
    req = urllib.request.Request(csv_url, headers={"User-Agent": "EntrepreneurAgenda/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            # Google answers a private sheet with a 302 to an HTML sign-in page
            # rather than a 4xx, so check what actually came back.
            if "text/csv" not in res.headers.get("Content-Type", ""):
                raise HTTPException(
                    status_code=400,
                    detail="無法讀取試算表，請將共用設定改為「知道連結的任何人可檢視」",
                )
            body = res.read(4 * 1024 * 1024)
    except HTTPException:
        raise
    except urllib.error.HTTPError as e:
        detail = "找不到這個分頁（gid），請確認網址" if e.code == 404 else f"讀取試算表失敗（{e.code}）"
        raise HTTPException(status_code=400, detail=detail)
    except Exception:
        raise HTTPException(status_code=502, detail="連線 Google Sheet 失敗，請稍後再試")

    return {"csv": body.decode("utf-8-sig", errors="replace"), "sourceUrl": csv_url}


# ------------------------------------------------------------------ pathways
# The Pathways catalog behind the agenda editor's and role matrix's dropdowns
# (tables from migration 0013). Everyone signed in reads it; only a system
# admin changes it, and always as a whole — the 「Pathways 路徑管理」page edits
# a draft of the full catalog and PUTs it back, so a save can never leave a
# path pointing at a project that another half-finished save removed.

_PATHWAY_CODE_RE = re.compile(r"^[A-Z]{2,4}$")
_PATHWAY_LEVELS = ("1", "2", "3", "4", "5")
# Education Series (migration 0030): '' = an ordinary Pathways project.
_PATHWAY_SERIES = ("", "SCS", "BSS", "LES")


class PathwayProjectItem(BaseModel):
    id: Optional[int] = None    # absent = new project
    en: str
    zh: str = ""
    duration: str = ""          # suggested speech length, e.g. 5'-7', or a bulleted list (0025, 0027)
    objectives: str = ""        # 演講目標 (中文) — the Word mark {{演講目標}} on 國語 speeches
    objectivesEn: str = ""      # speech objectives (English) — {{演講目標}} on English speeches
    series: str = ""            # Education Series presentation: SCS / BSS / LES (0030)


class PathwayItem(BaseModel):
    code: str
    en: str
    zh: str = ""
    legacy: bool = False
    required: Dict[str, List[str]] = {}   # level → project English names, in order


class PathwayRoleOption(BaseModel):
    en: str
    zh: str = ""


class PathwayRoleRequirement(BaseModel):
    times: int = 1                        # serve this many times …
    options: List[PathwayRoleOption]      # … in any one of these roles


class PathwayCatalogRequest(BaseModel):
    projects: List[PathwayProjectItem]
    paths: List[PathwayItem]
    electives: Dict[str, List[str]] = {}  # level → project English names, in order
    # Both apply to every non-legacy path (0030). Left out = kept as stored,
    # so an older page saving without them doesn't wipe them.
    education: Optional[Dict[str, List[str]]] = None           # level → Education Series names
    roles: Optional[Dict[str, List[PathwayRoleRequirement]]] = None  # level → requirements


def _load_pathway_catalog(cur) -> dict:
    cur.execute("SELECT id, name_en, name_zh, duration, objectives, objectives_en, series FROM pathway_projects"
                " ORDER BY sort_order, id")
    projects = [{"id": r[0], "en": r[1], "zh": r[2], "duration": r[3], "objectives": r[4], "objectivesEn": r[5],
                 "series": r[6]}
                for r in cur.fetchall()]

    cur.execute("SELECT code, name_en, name_zh, legacy FROM pathways ORDER BY sort_order, code")
    paths = [{"code": r[0], "en": r[1], "zh": r[2], "legacy": r[3], "required": {}}
             for r in cur.fetchall()]
    by_code = {p["code"]: p for p in paths}

    cur.execute("""
        SELECT r.pathway_code, r.level, p.name_en
        FROM pathway_required r JOIN pathway_projects p ON p.id = r.project_id
        ORDER BY r.pathway_code, r.level, r.sort_order
    """)
    for code, level, name in cur.fetchall():
        by_code[code]["required"].setdefault(str(level), []).append(name)

    cur.execute("""
        SELECT e.level, p.name_en
        FROM pathway_electives e JOIN pathway_projects p ON p.id = e.project_id
        ORDER BY e.level, e.sort_order
    """)
    electives: Dict[str, List[str]] = {}
    for level, name in cur.fetchall():
        electives.setdefault(str(level), []).append(name)

    cur.execute("""
        SELECT e.level, p.name_en
        FROM pathway_education e JOIN pathway_projects p ON p.id = e.project_id
        ORDER BY e.level, e.sort_order
    """)
    education: Dict[str, List[str]] = {}
    for level, name in cur.fetchall():
        education.setdefault(str(level), []).append(name)

    cur.execute("SELECT level, times, options FROM pathway_level_roles ORDER BY level, sort_order, id")
    roles: Dict[str, list] = {}
    for level, times, options in cur.fetchall():
        roles.setdefault(str(level), []).append({"times": times, "options": parse_jsonb(options) or []})

    return {"projects": projects, "paths": paths, "electives": electives,
            "education": education, "roles": roles}


def _clean_name(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _clean_text_block(s: str) -> str:
    """Multi-line text (演講目標): trims each line, keeps the line breaks."""
    lines = (re.sub(r"[ \t]+", " ", x).strip() for x in re.split(r"\r\n?|\n", s or ""))
    return "\n".join(x for x in lines if x)


@app.get("/api/pathways")
def get_pathways(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            return _load_pathway_catalog(cur)


@app.put("/api/pathways")
def put_pathways(req: PathwayCatalogRequest, user: dict = Depends(require_system_admin)):
    # ---- validate the whole payload before touching anything
    projects = []
    seen = set()
    for p in req.projects:
        en, zh = _clean_name(p.en), _clean_name(p.zh)
        if not en:
            raise HTTPException(status_code=400, detail="專案的英文名稱不可空白")
        if en.lower() in seen:
            raise HTTPException(status_code=400, detail=f"專案名稱重複：{en}")
        seen.add(en.lower())
        series = _clean_name(p.series).upper()
        if series not in _PATHWAY_SERIES:
            raise HTTPException(status_code=400, detail=f"{en}：不明的教育系列「{p.series}」")
        projects.append({"id": p.id, "en": en, "zh": zh, "duration": _clean_text_block(p.duration),
                         "objectives": _clean_text_block(p.objectives),
                         "objectives_en": _clean_text_block(p.objectivesEn), "series": series})
    known = {p["en"] for p in projects}
    series_of = {p["en"]: p["series"] for p in projects}

    def level_lists(raw: Dict[str, List[str]], where: str) -> Dict[int, List[str]]:
        out = {}
        for level, names in raw.items():
            if level not in _PATHWAY_LEVELS:
                raise HTTPException(status_code=400, detail=f"{where}：等級必須是 1～5")
            clean = []
            for n in names:
                n = _clean_name(n)
                if n not in known:
                    raise HTTPException(status_code=400, detail=f"{where}：找不到專案「{n}」")
                if n not in clean:
                    clean.append(n)
            out[int(level)] = clean
        return out

    paths = []
    codes = set()
    for p in req.paths:
        code = _clean_name(p.code).upper()
        if not _PATHWAY_CODE_RE.match(code):
            raise HTTPException(status_code=400, detail=f"路徑代碼「{p.code}」須為 2～4 個英文字母")
        if code in codes:
            raise HTTPException(status_code=400, detail=f"路徑代碼重複：{code}")
        codes.add(code)
        en = _clean_name(p.en)
        if not en:
            raise HTTPException(status_code=400, detail=f"{code} 的英文名稱不可空白")
        paths.append({"code": code, "en": en, "zh": _clean_name(p.zh), "legacy": p.legacy,
                      "required": level_lists(p.required, code)})
    electives = level_lists(req.electives, "選修清單")

    education = None
    if req.education is not None:
        education = level_lists(req.education, "教育系列")
        for names in education.values():
            for n in names:
                if not series_of[n]:
                    raise HTTPException(status_code=400, detail=f"教育系列：「{n}」不是教育系列簡報")

    roles = None
    if req.roles is not None:
        roles = {}
        for level, reqs in req.roles.items():
            if level not in _PATHWAY_LEVELS:
                raise HTTPException(status_code=400, detail="會議角色：等級必須是 1～5")
            clean = []
            for r in reqs:
                options = [{"en": _clean_name(o.en), "zh": _clean_name(o.zh)} for o in r.options]
                options = [o for o in options if o["en"]]
                if not options:
                    raise HTTPException(status_code=400, detail=f"會議角色：第 {level} 級有一項沒有填角色")
                if not 1 <= r.times <= 9:
                    raise HTTPException(status_code=400, detail=f"會議角色：第 {level} 級的次數須為 1～9")
                clean.append((r.times, options))
            roles[int(level)] = clean

    renamed_agendas = 0
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name_en, name_zh FROM pathway_projects FOR UPDATE")
            existing = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            for p in projects:
                if p["id"] is not None and p["id"] not in existing:
                    raise HTTPException(status_code=409, detail="目錄已被其他人修改，請重新載入後再編輯")

            # Old stored value → new English name, for every renamed project,
            # so agendas that pointed at the old name keep resolving.
            renames = {}
            for p in projects:
                if p["id"] is None:
                    continue
                old_en, old_zh = existing[p["id"]]
                if old_en != p["en"]:
                    renames[old_en] = p["en"]
                if old_zh and old_zh != p["zh"]:
                    renames[old_zh] = p["en"]

            # Every write below is one statement per table (execute_values),
            # not one per row: the API and the DB can be far apart (Vercel's
            # default region vs. Neon in Singapore), and ~240 round trips ran a
            # save past the function time limit.
            batch = lambda sql, rows, **kw: psycopg2.extras.execute_values(cur, sql, rows, page_size=10000, **kw)

            # ---- projects: delete gone, park kept names (renames/swaps would
            # trip the UNIQUE mid-way), then write final names and insert new ones.
            keep = [p["id"] for p in projects if p["id"] is not None]
            cur.execute("DELETE FROM pathway_projects WHERE NOT (id = ANY(%s))", (keep or [0],))
            cur.execute("UPDATE pathway_projects SET name_en = '#parked#' || id WHERE id = ANY(%s)", (keep or [0],))
            ids = {p["en"]: p["id"] for p in projects if p["id"] is not None}
            kept = [(p["id"], p["en"], p["zh"], p["duration"], p["objectives"], p["objectives_en"], p["series"], order)
                    for order, p in enumerate(projects) if p["id"] is not None]
            added = [(p["en"], p["zh"], p["duration"], p["objectives"], p["objectives_en"], p["series"], order)
                     for order, p in enumerate(projects) if p["id"] is None]
            if kept:
                batch("UPDATE pathway_projects AS p SET name_en = v.en, name_zh = v.zh, duration = v.d,"
                      " objectives = v.obj, objectives_en = v.obj_en, series = v.s, sort_order = v.o, updated_at = NOW()"
                      " FROM (VALUES %s) AS v(id, en, zh, d, obj, obj_en, s, o) WHERE p.id = v.id",
                      kept, template="(%s::int, %s::text, %s::text, %s::text, %s::text, %s::text, %s::text, %s::int)")
            if added:
                rows = batch("INSERT INTO pathway_projects (name_en, name_zh, duration, objectives, objectives_en, series, sort_order)"
                             " VALUES %s RETURNING id, name_en", added, fetch=True)
                ids.update({en: pid for pid, en in rows})

            # ---- paths and their level lists: replaced wholesale
            cur.execute("DELETE FROM pathway_required")
            cur.execute("DELETE FROM pathway_electives")
            cur.execute("DELETE FROM pathways WHERE NOT (code = ANY(%s))", (list(codes) or [""],))
            if paths:
                batch("INSERT INTO pathways (code, name_en, name_zh, legacy, sort_order) VALUES %s"
                      " ON CONFLICT (code) DO UPDATE SET name_en=EXCLUDED.name_en, name_zh=EXCLUDED.name_zh,"
                      " legacy=EXCLUDED.legacy, sort_order=EXCLUDED.sort_order, updated_at=NOW()",
                      [(p["code"], p["en"], p["zh"], p["legacy"], order) for order, p in enumerate(paths)])
            required = [(p["code"], level, ids[n], j)
                        for p in paths for level, names in p["required"].items() for j, n in enumerate(names)]
            if required:
                batch("INSERT INTO pathway_required (pathway_code, level, project_id, sort_order) VALUES %s", required)
            elective_rows = [(level, ids[n], j) for level, names in electives.items() for j, n in enumerate(names)]
            if elective_rows:
                batch("INSERT INTO pathway_electives (level, project_id, sort_order) VALUES %s", elective_rows)
            if education is not None:
                # Projects that were deleted above took their rows with them
                # (ON DELETE CASCADE); the rest is rewritten from the payload.
                cur.execute("DELETE FROM pathway_education")
                education_rows = [(level, ids[n], j) for level, names in education.items() for j, n in enumerate(names)]
                if education_rows:
                    batch("INSERT INTO pathway_education (level, project_id, sort_order) VALUES %s", education_rows)
            if roles is not None:
                cur.execute("DELETE FROM pathway_level_roles")
                role_rows = [(level, j, times, json.dumps(options, ensure_ascii=False))
                             for level, reqs in roles.items() for j, (times, options) in enumerate(reqs)]
                if role_rows:
                    batch("INSERT INTO pathway_level_roles (level, sort_order, times, options) VALUES %s",
                          role_rows, template="(%s::smallint, %s::int, %s::smallint, %s::jsonb)")

            # ---- follow renames into saved agendas (all clubs — the catalog is global)
            if renames:
                cur.execute("""
                    SELECT id, data FROM agendas
                    WHERE jsonb_typeof(data->'speeches') = 'array'
                      AND EXISTS (SELECT 1 FROM jsonb_array_elements(data->'speeches') s
                                  WHERE s->>'pathwayProject' = ANY(%s))
                """, (list(renames),))
                updates = []
                for agenda_id, data in cur.fetchall():
                    data = parse_jsonb(data)
                    for sp in data["speeches"]:
                        if isinstance(sp, dict) and sp.get("pathwayProject") in renames:
                            sp["pathwayProject"] = renames[sp["pathwayProject"]]
                    updates.append((agenda_id, json.dumps(data)))
                if updates:
                    batch("UPDATE agendas AS a SET data = v.data::jsonb FROM (VALUES %s) AS v(id, data) WHERE a.id = v.id",
                          updates, template="(%s::int, %s::text)")
                renamed_agendas = len(updates)

            catalog = _load_pathway_catalog(cur)

    return {**catalog, "renamedAgendas": renamed_agendas}


# ------------------------------------------------------------------ social posts
# Draft storage for the 社群發文 feature: one row per post, holding the shared
# body plus a per-platform variant and the image URLs. Publishing to Facebook /
# Instagram / Threads lives further down in the META section and reads exactly
# this shape — a post is stored the same way whether it is ever published or
# only copied out by hand.

# The platforms, from the same file the composer reads (lib/socialPlatforms.json).
with open(os.path.join(os.path.dirname(__file__), "..", "lib", "socialPlatforms.json"), encoding="utf-8") as _f:
    SOCIAL_PLATFORMS = tuple(p["key"] for p in json.load(_f)["platforms"])

# Only what the copywriter needs to know. The UI keeps its own copy of these
# (lib/socialPlatforms.js) for the character counters and preview cards.
_PLATFORM_BRIEF = {
    "facebook":  "Facebook 粉絲專頁：連結可點，字數寬鬆，語氣完整、資訊齊全，hashtag 最多 2-3 個。",
    "instagram": "Instagram：貼文一定要配圖；內文連結不可點，需要時請寫「報名連結在個人簡介」；"
                 "開頭第一行要抓住注意力，段落簡短，結尾放 5-10 個相關 hashtag；上限 2200 字。",
    "threads":   "Threads：上限 500 字，口語、像在跟朋友說話，最多 1-2 個 hashtag，不要條列式。",
}

_STATUSES = ("draft", "ready", "posted")

# What each kind is for, in the copywriter's own terms. The differences are not
# cosmetic: a promo asks the reader to turn up, a recap tells someone who did
# not what they missed, and the tense, the call to action and which facts
# matter all follow from that.
_KIND_BRIEF = {
    "promo": (
        "例會宣傳。目的是邀請人來參加下一場例會，讀者多半還不是會員。"
        "務必自然地寫進日期、時間、地址與入場費——這四件事缺一則讀者無法赴約，"
        "但不要寫成條列的活動公告，要讓它們融進邀請的語氣裡。"
        "結尾給一個明確、低壓力的行動（歡迎直接來、可以先私訊詢問）。"
    ),
    "recap": (
        "例會回顧。目的是記錄剛結束的那場例會，讀者是會員與關注分會的人。"
        "用過去式寫當天實際發生的事——誰上台、講了什麼、現場的氣氛與收穫。"
        "不需要重複地址與費用；若資料裡有下一場的時間，結尾可以順帶一提。"
        "重點是真實的細節，不是把議程重講一遍。"
    ),
    "other": (
        "一般貼文，可能是特殊活動、重要事項佈達或分會公告。"
        "以使用者的補充指示為主要依據，例會資料只在相關時引用。"
        "先把要傳達的事情講清楚，再談語氣。"
    ),
}


def _social_scope(user: dict, club_id: Optional[int]) -> Optional[int]:
    """Resolve which club a request may act on, mirroring the agendas rules."""
    if user["role"] == "system_admin":
        return club_id
    if club_id is not None and club_id != user["club_id"]:
        # One club at a time: a club you belong to but are not acting in has
        # to be switched to first, so it is your role THERE that applies.
        if club_id in (user.get("memberships") or {}):
            raise HTTPException(status_code=403,
                                detail="這是你所屬的另一個分會，請先切換到該分會再操作"
                                       "（網站：側邊欄的分會切換；AI 助理：switch_club）")
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
    return user["club_id"]


def _social_row(r):
    return {
        "id": r[0], "clubId": r[1], "agendaId": r[2],
        "title": r[3], "status": r[4], "body": r[5],
        "variants": r[6] or {}, "images": r[7] or [],
        "createdAt": r[8].isoformat() if r[8] else "",
        "updatedAt": r[9].isoformat() if r[9] else "",
        "published": r[10] or {},
        "kind": r[11] or "other",
        # Human review of a governed post: none / pending / approved / rejected.
        "reviewState": r[12] or "none",
        "governance": r[13] or {},
        "reviewedBy": r[14] or "",
        "reviewedAt": r[15].isoformat() if r[15] else "",
    }


_SOCIAL_COLS = ("id, club_id, agenda_id, title, status, body, variants, images,"
                " created_at, updated_at, published, kind,"
                " review_state, governance, reviewed_by, reviewed_at")

# What the post is for. Drives the copywriter's brief, which facts are
# required, and which image template applies.
_POST_KINDS = ("promo", "recap", "other")


class SocialPostRequest(BaseModel):
    club_id:   Optional[int] = None
    agenda_id: Optional[int] = None
    kind:      str = "other"
    title:     str = ""
    status:    str = "draft"
    body:      str = ""
    variants:  Dict[str, Any] = {}
    images:    List[Any] = []


class SocialGenerateRequest(BaseModel):
    club_id:   Optional[int] = None
    agenda_id: Optional[int] = None
    brief:     str = ""              # free-text steer from the user
    platforms: List[str] = []
    provider:  str = "anthropic"     # whose account writes it — see _COPY_PROVIDERS
    model:     str = ""              # one of COPY_MODELS[provider]; blank = cheapest
    kind:      str = "other"         # see _KIND_BRIEF
    # Governed generation (promo / recap with a meeting) saves its result and
    # needs to know which post to overwrite; blank = a new post.
    post_id:   Optional[int] = None
    options:   Optional[Dict[str, Any]] = None   # see GovernedOptions


@app.get("/api/social-posts")
def list_social_posts(
    club_id: Optional[int] = Query(default=None),
    user: dict = Depends(get_current_user),
):
    cid = _social_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            if cid is None:
                # Only a system_admin reaches here (no club filter chosen).
                cur.execute(f"SELECT {_SOCIAL_COLS} FROM social_posts"
                            " ORDER BY created_at DESC LIMIT 200")
            else:
                cur.execute(f"SELECT {_SOCIAL_COLS} FROM social_posts WHERE club_id=%s"
                            " ORDER BY created_at DESC LIMIT 200", (cid,))
            rows = cur.fetchall()
    return [_social_row(r) for r in rows]


@app.post("/api/social-posts")
def create_social_post(req: SocialPostRequest,
                       user: dict = Depends(require_club_admin_or_above)):
    cid = _social_scope(user, req.club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO social_posts"
                " (club_id, agenda_id, kind, title, status, body, variants, images)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb) RETURNING id",
                (cid, req.agenda_id, _kind_of(req), req.title[:200], req.status,
                 req.body, json.dumps(req.variants), json.dumps(req.images)),
            )
            new_id = cur.fetchone()[0]
    return {"id": new_id}


def _load_social_post(cur, post_id: int, user: dict):
    cur.execute(f"SELECT {_SOCIAL_COLS} FROM social_posts WHERE id=%s", (post_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這則貼文")
    if user["role"] != "system_admin" and row[1] != user["club_id"]:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
    return row


@app.get("/api/social-posts/{post_id}")
def get_social_post(post_id: int, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            return _social_row(_load_social_post(cur, post_id, user))


@app.put("/api/social-posts/{post_id}")
def update_social_post(post_id: int, req: SocialPostRequest,
                       user: dict = Depends(require_club_admin_or_above)):
    if req.status not in _STATUSES:
        raise HTTPException(status_code=400, detail="狀態不正確")
    with get_db() as conn:
        with conn.cursor() as cur:
            before = _social_row(_load_social_post(cur, post_id, user))   # 404 / 403 before writing
            # An approved post whose text changes goes back to review: what
            # was approved is the text, not the post id. (Images and status
            # do not reopen it.)
            state = before["reviewState"]
            if state == "approved" and (req.body != before["body"]
                                        or _variant_texts(req.variants) != _variant_texts(before["variants"])):
                state = "pending"
            cur.execute(
                "UPDATE social_posts SET agenda_id=%s, kind=%s, title=%s, status=%s,"
                " body=%s, variants=%s::jsonb, images=%s::jsonb, review_state=%s, updated_at=NOW()"
                " WHERE id=%s",
                (req.agenda_id, _kind_of(req), req.title[:200], req.status, req.body,
                 json.dumps(req.variants), json.dumps(req.images), state, post_id),
            )
    return {"ok": True, "reviewState": state}


def _variant_texts(variants) -> dict:
    return {p: (v or {}).get("text", "") for p, v in (variants or {}).items() if isinstance(v, dict)}


@app.delete("/api/social-posts/{post_id}")
def delete_social_post(post_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            _load_social_post(cur, post_id, user)
            cur.execute("DELETE FROM social_posts WHERE id=%s", (post_id,))
    return {"ok": True}


def _kind_of(req) -> str:
    k = getattr(req, "kind", None) or "other"
    return k if k in _POST_KINDS else "other"


_LABEL_RE = re.compile(r"^\s*(venue|地點|地址|場地)\s*[:：]\s*", re.I)


def _strip_label(v: str) -> str:
    return _LABEL_RE.sub("", v or "").strip()


def _meeting_fields(cur, agenda_id: int, user: dict) -> dict:
    """
    The handful of facts a post is written around, from wherever they live.

    Date, time and venue are per meeting and live on the agenda; the door fee
    is a club-level fact. Two of these were previously unreachable: the agenda
    stores the address under `venueInfo`, and `venue` — which this read — is
    never set, so the address silently never reached the copywriter; and the
    club's fee was not fetched at all.
    """
    cur.execute("SELECT a.data, a.club_id, c.name, c.name_zh, c.fee, c.settings,"
                " c.logo_url, c.name_en"
                " FROM agendas a LEFT JOIN clubs c ON c.id = a.club_id"
                " WHERE a.id=%s", (agenda_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這場議程")
    if user["role"] != "system_admin" and row[1] != user["club_id"]:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")

    d = parse_jsonb(row[0])
    st = parse_jsonb(row[5])

    def pick(*vals):
        for v in vals:
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    return {
        "clubName":   pick(row[3], row[2]),
        "clubNameEn": pick(row[7], row[2]),
        "date":       pick(d.get("meetingDate")),
        "time":       pick(d.get("timeRange"), st.get("timeRange")),
        # The agenda's own line wins: it is the one someone checked for this
        # meeting. The club setting is the standing address behind it. The
        # stored text often carries its own "Venue:" label, which reads fine in
        # an agenda and wrong once a template draws it as an address.
        "venue":      _strip_label(pick(d.get("venueInfo"), d.get("venue"),
                                        st.get("venue"))),
        "transit":    pick(st.get("transit")),
        "fee":        pick(row[4], st.get("membershipFee")),
        "theme":      pick(d.get("meetingTheme")),
        "meetingNo":  pick(str(d.get("meetingNo") or "")),
        # themeImgUrl is deliberately NOT here: it belongs to the agenda sheet,
        # and a post's artwork is chosen for the post.
        "logo":       pick(row[6]),
        "agenda":     d,
    }


# Which facts a kind cannot be written without. A promo missing any of them is
# an invitation nobody can act on, so it is refused rather than half-written.
_KIND_REQUIRED = {
    "promo": (("date", "日期"), ("venue", "地址"), ("fee", "入場費")),
}


def _meeting_brief(cur, agenda_id: int, user: dict) -> str:
    """Flatten one agenda into the few lines a copywriter actually needs."""
    f = _meeting_fields(cur, agenda_id, user)
    d = f["agenda"]

    lines = [f"分會：{f['clubName']}"]
    for key, label in (("date", "日期"), ("time", "時間"), ("meetingNo", "場次"),
                       ("theme", "主題"), ("venue", "地點"),
                       ("transit", "交通"), ("fee", "入場費")):
        if f.get(key):
            lines.append(f"{label}：{f[key]}")

    for i, sp in enumerate(d.get("speeches") or [], start=1):
        if not isinstance(sp, dict):
            continue
        bits = [b for b in (sp.get("speaker"), sp.get("title"), sp.get("pathwayProject")) if b]
        if bits:
            lines.append(f"演講{i}：{' / '.join(bits)}")

    vs = d.get("varietySession") or {}
    if vs.get("enabled") and vs.get("host"):
        lines.append(f"暖場活動主持人：{vs['host']}")
    for key, label in (("tme", "總主持人"), ("tableTopicsMaster", "即席問答主持人")):
        if d.get(key):
            lines.append(f"{label}：{d[key]}")
    return "\n".join(lines)


# Free-form copy (kind "other", or no meeting) is written through the same
# model clients as the governed engine (api/_postgen/infrastructure/llm): one
# place that knows each SDK's call shape, its errors and its truncation and
# refusal cases. Both providers get the identical system prompt, user text and
# schema (as a forced tool call) and return the parsed dict.
_COPY_PROVIDERS = ("anthropic", "openai")


def _write_copy(provider: str, api_key: str, system: str, user_text: str, schema: dict,
                model: dict) -> dict:
    from api._postgen.core.exceptions import LLMError
    tool = {"name": "emit_social_copy", "description": "回傳這則貼文的文案",
            "input_schema": schema}
    try:
        return _engine_llm(provider, api_key, model).generate(system, user_text, tool)
    except LLMError as e:
        raise HTTPException(status_code=502, detail=f"{e}。{e.hint}")


# Model ids move faster than this file does, so the choice is an env var with a
# widely-available default. A wrong id surfaces as OpenAI's own error rather
# than as something invented here.
# Which models a club may pick, listed cheapest first so the choice can be
# scanned by price. The preselected one is marked `default` rather than being
# whichever happens to sort first — display order and the default answer
# different questions, and tying them together means one cannot change without
# silently changing the other. Prices are per million tokens and are a guide
# for the UI, not something this code bills against; check the provider for
# the live rate.
#
# Copy comes back as a forced tool call (see _write_copy), which the API does
# not allow together with extended thinking, so no model here runs with it.
COPY_MODELS = {
    "anthropic": [
        {"id": "claude-haiku-4-5",  "label": "Haiku 4.5",  "note": "最省",
         "price": "US$1 / $5"},
        {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "note": "均衡",
         "price": "US$2 / $10"},
        {"id": "claude-opus-5-5",   "label": "Opus 5.5",   "note": "最強",
         "price": "US$4 / $20", "default": True},
    ],
    "openai": [
        {"id": "gpt-6-luna",  "label": "GPT-6 Luna",  "note": "最省",
         "price": "US$0.10 / $0.50", "default": True},
        {"id": "gpt-6.1-sol", "label": "GPT-6.1 Sol", "note": "均衡",
         "price": "US$2 / $10"},
        {"id": "gpt-6-astra", "label": "GPT-6 Astra", "note": "最強",
         "price": "US$10 / $50"},
    ],
}

# Image generation is OpenAI-only — Anthropic's API has no image output.
IMAGE_MODELS = [
    {"id": "gpt-image-1-mini",       "label": "GPT-Image 1 mini", "note": "最省",
     "price": "輸出 US$8 /百萬 token", "default": True},
    {"id": "gpt-image-2.5-flare",    "label": "GPT-Image 2.5 Flare", "note": "快",
     "price": "輸出 US$30 /百萬 token"},
    {"id": "gpt-image-2.5-sunburst", "label": "GPT-Image 2.5 Sunburst", "note": "最強",
     "price": "輸出 US$30 /百萬 token"},
]

# `auto` lets the model choose, which also means it chooses what you pay —
# roughly a 15x spread on gpt-image-1. The default is the cheapest rung
# instead, so the bill is a decision rather than a surprise.
IMAGE_QUALITIES = ("low", "medium", "high", "auto")


def _default_model(models: list) -> dict:
    return next((m for m in models if m.get("default")), models[0])


def _copy_model(provider: str, wanted: str) -> dict:
    allowed = COPY_MODELS.get(provider) or COPY_MODELS["anthropic"]
    for m in allowed:
        if m["id"] == wanted:
            return m
    return _default_model(allowed)




@app.get("/api/ai-models")
def list_ai_models(user: dict = Depends(get_current_user)):
    """The pickable models, so the browser and the server cannot disagree."""
    return {"copy": COPY_MODELS, "image": IMAGE_MODELS,
            "imageQualities": list(IMAGE_QUALITIES),
            "imageSizes": list(_IMAGE_SIZES)}


@app.get("/api/meeting-fields")
def get_meeting_fields(agenda_id: int = Query(...),
                       user: dict = Depends(get_current_user)):
    """
    The facts a post is built around — for the image templates, which compose
    them as real text rather than asking an image model to draw them.

    Same source as the copywriter's brief, so the picture and the caption can
    never disagree about when or where the meeting is.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            f = _meeting_fields(cur, agenda_id, user)
    f.pop("agenda", None)          # the raw agenda is not the caller's business
    return f


@app.post("/api/social-posts/generate")
def generate_social_copy(req: SocialGenerateRequest,
                         user: dict = Depends(require_club_admin_or_above)):
    # Promo and recap posts about a meeting go through the governed engine
    # (see "governed posts" below), which saves the result as a post awaiting
    # review and returns that post. Everything else is written freely here.
    if req.kind in _GOVERNED_KINDS and req.agenda_id:
        return {"post": _governed_generate(req, user)}
    provider = req.provider if req.provider in _COPY_PROVIDERS else "anthropic"

    # The caller's own connected account is what pays. Anthropic additionally
    # falls back to the server-wide key, so a club that has connected nothing
    # still works out of the box; OpenAI has no such fallback by design — there
    # is no server OpenAI account to spend.
    api_key = _load_api_key(user["username"], provider, _social_scope(user, req.club_id))
    if not api_key and provider == "anthropic":
        api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        label = "Anthropic" if provider == "anthropic" else "OpenAI"
        raise HTTPException(
            status_code=400,
            detail=f"沒有可用的 {label} 帳號。請在「AI 帳號」填自己的金鑰，"
                   "或由分會幹部設定一組分會共用的。",
        )

    platforms = [p for p in req.platforms if p in SOCIAL_PLATFORMS] or list(SOCIAL_PLATFORMS)
    _social_scope(user, req.club_id)   # permission check only

    kind = req.kind if req.kind in _POST_KINDS else "other"

    context = ""
    if req.agenda_id:
        with get_db() as conn:
            with conn.cursor() as cur:
                fields = _meeting_fields(cur, req.agenda_id, user)
                context = _meeting_brief(cur, req.agenda_id, user)
        # A promo without the date, address or fee is an invitation nobody can
        # act on. Refusing here names the missing field and where to fill it;
        # generating anyway produces copy that looks finished and is not.
        missing = [label for key, label in _KIND_REQUIRED.get(kind, ())
                   if not fields.get(key)]
        if missing:
            raise HTTPException(
                status_code=400,
                detail="例會宣傳缺少「" + "、".join(missing) + "」。"
                       "日期與地址在該場議程裡填，入場費在分會設定裡填。",
            )

    if not context and not req.brief.strip():
        raise HTTPException(status_code=400, detail="請先選擇一場例會，或寫幾句想發的內容")

    rules = "\n".join(f"- {_PLATFORM_BRIEF[p]}" for p in platforms)
    system = (
        "你是台灣一個 Toastmasters 國際演講會分會的社群小編。\n"
        f"這一則的用途：{_KIND_BRIEF[kind]}\n"
        "寫作要求：\n"
        "- 一律使用繁體中文（台灣用語），可自然夾雜英文專有名詞。\n"
        "- 語氣真誠、有溫度，像社團成員在分享，不要像廣告文案或新聞稿。\n"
        "- 不要編造任何沒有提供的資訊（時間、地點、講者、費用一律以資料為準）。\n"
        "- 不要使用誇大的行銷字眼，也不要用 emoji 洗版（每則最多 3 個）。\n"
        "先寫一段各平台共用的主文案，再依各平台特性改寫：\n" + rules
    )

    parts = []
    if context:
        parts.append(f"這場例會的資料：\n{context}")
    if req.brief.strip():
        parts.append(f"補充指示：\n{req.brief.strip()}")

    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string",
                      "description": "這則貼文的內部標題，10 字以內，只給管理者辨識用"},
            "body":  {"type": "string", "description": "各平台共用的主文案"},
            "variants": {
                "type": "object",
                "properties": {p: {"type": "string"} for p in platforms},
                "required": platforms,
                "additionalProperties": False,
            },
        },
        "required": ["title", "body", "variants"],
        "additionalProperties": False,
    }

    data = _write_copy(provider, api_key, system, "\n\n".join(parts), schema,
                       _copy_model(provider, req.model))

    return {
        "title": data.get("title", ""),
        "body": data.get("body", ""),
        # Normalised to the stored shape so the client can drop it straight in.
        "variants": {p: {"text": (data.get("variants") or {}).get(p, ""), "enabled": True}
                     for p in platforms},
    }


# ------------------------------------------------------------------ governed posts
# Promo and recap posts are written by PostGenerator's governed engine
# (api/_postgen, merged in from toastmasters-d67/post-generator). The engine
# keeps three red lines: facts never pass through the model (the renderer prints
# them from structured input), locked brand lines are printed verbatim, and
# nothing missing is made up. Its Quality Checker can block a draft, and a
# human must approve it before it can be published or its poster downloaded.
#
# The engine itself never touches the database. Everything club-specific is
# read here into a ClubProfile; the agenda becomes its PostRequest here too.
#
# Trust: the QC result and the review state are written only by the server.
# A governed generation is saved straight into social_posts, so the browser
# never holds a "result" it could hand back altered.

# api/_postgen imports itself as `api._postgen`, which needs the project root
# on sys.path. uvicorn (api.index) already has it; a runtime that loads this
# file by path (Vercel) may not.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in __import__("sys").path:
    __import__("sys").path.insert(0, _PROJECT_ROOT)

_GOVERNED_KINDS = {"promo": "PRE_EVENT", "recap": "POST_REVIEW"}
_REVIEW_STATES = ("none", "pending", "approved", "rejected")
_CJK_RE = re.compile(r"[㐀-鿿豈-﫿]")
_LEVEL_SUFFIX_RE = re.compile(r",\s*[A-Za-z0-9]{2,6}\s*$")


def _split_theme(theme: str) -> tuple:
    """「勇氣 Courage」→ ("勇氣", "Courage")；只有一種語言就整串放第一格。"""
    theme = (theme or "").strip().strip("-").strip()
    if not theme or not _CJK_RE.search(theme):
        return theme, ""
    words = theme.split()
    zh = " ".join(w for w in words if _CJK_RE.search(w))
    en = " ".join(w for w in words if not _CJK_RE.search(w))
    return (zh, en) if zh and en else (theme, "")


def _person(v) -> str:
    """議程存的會員值（「郭家瑀, DL5」）→ 貼文上的名字（「郭家瑀」）。"""
    return _LEVEL_SUFFIX_RE.sub("", str(v or "")).strip()


def _role_emoji(role_type: str) -> str:
    for keys, emoji in ((("總主持",), "🎤"), (("演講",), "🗣️"), (("講評",), "💬"),
                        (("即席",), "💡"), (("計時",), "⏱️"), (("贅",), "📝"),
                        (("暖場", "多元"), "🔥"), (("攝影",), "📸"), (("板書", "白板"), "🖊️")):
        if any(k in role_type for k in keys):
            return emoji
    return ""


def _agenda_roles(d: dict, club_settings: dict) -> list:
    """回顧文的角色名單：依角色目錄的分組順序，與角色安排頁、Word「所有角色」相同。"""
    out = []

    def add(role_type, value):
        name = _person(value)
        if name:
            out.append({"roleType": role_type, "name": name, "emoji": _role_emoji(role_type)})

    speeches = [s for s in (d.get("speeches") or []) if isinstance(s, dict)]
    evaluators = d.get("evaluators") or []
    for g in _ROLE_CATALOG["groups"]:
        roles = [r for r in _ROLE_CATALOG["roles"] if r["group"] == g["key"]]
        if g["key"] == "speech":
            for i, sp in enumerate(speeches, 1):
                add(f"指定演講者 #{i}", sp.get("speaker"))
        elif g["key"] == "eval":
            for i, ev in enumerate(evaluators, 1):
                add(f"個別講評員 #{i}", ev)
            for r in roles:
                add(r["zh"], d.get(r["key"]))
            for i, ev in enumerate(d.get("evalEvaluators") or [], 1):
                add(f"講評員講評 #{i}", ev)
        elif g["key"] == "custom":
            values = d.get("customRoles") or {}
            for cr in club_settings.get("custom_roles") or []:
                add(cr.get("zh") or "", values.get(cr.get("id")))
        else:
            for r in roles:
                if r.get("kind") == "variety":
                    vs = d.get("varietySession") or {}
                    if vs.get("enabled"):
                        add(r["zh"], vs.get("host"))
                else:
                    add(r["zh"], d.get(r["key"]))
    return out


def _post_profile(cur, club_id: int):
    """這個分會給引擎的一切：名稱、貼文品牌設定、分會常態、上傳的模板。"""
    from api._postgen.context import ClubProfile

    cur.execute("SELECT name, name_zh, fee, settings FROM clubs WHERE id=%s", (club_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這個分會")
    st = parse_jsonb(row[3])
    cur.execute("SELECT prefs FROM club_post_prefs WHERE club_id=%s", (club_id,))
    prefs_row = cur.fetchone()
    cur.execute("SELECT id, use, name, style, file_url, role_slots_per_page, role_pages"
                " FROM post_templates WHERE club_id=%s AND enabled ORDER BY created_at",
                (club_id,))
    templates = tuple({
        "id": t[0], "use": t[1], "name": t[2], "style": t[3] or [], "file": f"{t[0]}.pptx",
        "file_url": t[4], "role_slots_per_page": t[5] or 4, "role_pages": t[6],
    } for t in cur.fetchall())
    return ClubProfile(
        club_id=club_id,
        name=(row[1] or row[0] or "").strip(),
        prefs=parse_jsonb(prefs_row[0]) if prefs_row else {},
        standing={
            "venue": _strip_label(st.get("venue") or ""),
            "transport": (st.get("transit") or "").strip(),
            "fee": (row[2] or "").strip(),
            "meeting_time": (st.get("timeRange") or "").strip(),
        },
        templates=templates,
    )


def _next_meeting(cur, club_id: int, after: str) -> dict:
    """同分會、這場之後最近的一場議程（回顧文的「下次例會」）。"""
    if not after:
        return {}
    cur.execute("SELECT data FROM agendas WHERE club_id=%s AND data->>'meetingDate' > %s"
                " ORDER BY data->>'meetingDate' LIMIT 1", (club_id, after))
    row = cur.fetchone()
    if not row:
        return {}
    d = parse_jsonb(row[0])
    return {"date": d.get("meetingDate") or "", "time": (d.get("timeRange") or "").strip(),
            "venue": _strip_label(d.get("venueInfo") or "")}


class GovernedOptions(BaseModel):
    """這一篇的選項（都可省略）。"""
    host_highlight: str = ""                 # 宣傳：總主持人的特色（有填才寫）
    role_notes: Dict[str, str] = {}          # 回顧：角色姓名 → 這次的亮點筆記
    tuning: Dict[str, str] = {}              # emotion / length / use_emoji
    layout: Dict[str, Any] = {}              # titleTagline / reviewHeadline / ctaText / orgLine / infoEmoji / emojiSet
    poster: bool = True                      # 要不要一併產出 PPTX 海報計畫


def _governed_request(cur, agenda_id: int, user: dict, kind: str, brief: str,
                      opts: GovernedOptions):
    """一場議程 → 引擎的 PostRequest。事實全部來自資料庫，不經使用者打字。"""
    from api._postgen.schemas.post_request import PostRequest

    f = _meeting_fields(cur, agenda_id, user)
    d = f["agenda"]
    cur.execute("SELECT club_id FROM agendas WHERE id=%s", (agenda_id,))
    club_id = cur.fetchone()[0]
    cur.execute("SELECT settings FROM clubs WHERE id=%s", (club_id,))
    club_settings = parse_jsonb((cur.fetchone() or [None])[0])
    zh, en = _split_theme(f.get("theme") or "")
    question = (d.get("themeQuestion") or d.get("tableTopicsQuestion") or "").strip()
    platforms = ["FACEBOOK"] + (["PPTX_POSTER"] if opts.poster else [])
    raw = {
        "postType": _GOVERNED_KINDS[kind],
        "platforms": platforms,
        "topic": {"title_zh": zh, "title_en": en, "question_zh": question},
        "meetingDate": f.get("date") or "",
        "extraNotes": (brief or "")[:500],
        "runtime": {"emotion": opts.tuning.get("emotion") or None,
                    "useEmoji": opts.tuning.get("use_emoji") or None,
                    "length": opts.tuning.get("length") or None},
        "layout": opts.layout or {},
    }
    if kind == "promo":
        raw["event"] = {"date": f.get("date") or "", "time": f.get("time") or "",
                        "venue": f.get("venue") or "", "transport": f.get("transit") or "",
                        "fee": f.get("fee") or ""}
        raw["host"] = {"name": _person(d.get("tme")), "role": "總主持人",
                       "highlight": (opts.host_highlight or "").strip()[:300]}
    else:
        nxt = _next_meeting(cur, club_id, f.get("date") or "")
        raw["nextEvent"] = {**nxt, "transport": f.get("transit") or "", "fee": f.get("fee") or ""}
        roles = _agenda_roles(d, club_settings)
        for r in roles:
            r["contribution"] = (opts.role_notes.get(r["name"]) or "").strip()[:300]
        raw["roles"] = roles
    try:
        return club_id, PostRequest.model_validate(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"這一篇的選項不正確：{e}")


def _resolve_ai_key(username: str, provider: str, club_id: Optional[int]):
    """(金鑰, 來源)。來源只用來告訴使用者這次記在誰的帳上。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key_cipher FROM user_ai_credentials"
                        " WHERE username=%s AND provider=%s", (username, provider))
            row = cur.fetchone()
    if row:
        return _open(row[0]), "user"
    if club_id is not None:
        key = _get_club_secret(club_id, _club_ai_name(provider))
        if key:
            return key, "club"
    if provider == "anthropic" and os.getenv("ANTHROPIC_API_KEY"):
        return os.getenv("ANTHROPIC_API_KEY"), "server"
    return None, ""


def _engine_llm(provider: str, api_key: str, model: dict):
    from api._postgen.domain.secret import Secret
    if provider == "openai":
        from api._postgen.infrastructure.llm.openai_client import OpenAIClient
        return OpenAIClient(Secret(api_key), model["id"])
    from api._postgen.infrastructure.llm.client import AnthropicClient
    # Sonnet／Opus 5.5 一律先思考，思考也算在 max_tokens 裡；8000 對角色多的回顧太緊。
    return AnthropicClient(Secret(api_key), model["id"], max_tokens=16000)


def _platform_texts(svc, ctx, cc, fb_text: str, platforms: list) -> dict:
    """三個平台的文字都從同一份受控內容出來（見 renderers/social.py）。"""
    from api._postgen.renderers import social
    texts = {"facebook": fb_text or "",
             "instagram": social.instagram(ctx.req, cc, svc.settings, fb_text or ""),
             "threads": social.threads(ctx.req, cc, svc.settings)}
    return {p: {"text": texts[p], "enabled": True} for p in platforms}


def _governance_record(resp, req, key_source: str, cc=None) -> dict:
    return {
        # The model's content as approved — a poster on another template is
        # re-planned from this, so its role highlights are the reviewed ones.
        "content": cc.model_dump(mode="json") if cc is not None else None,
        "postType": resp.post_type,
        "qc": [c.model_dump() for c in resp.qc],
        "complianceNotes": [n.model_dump() for n in resp.compliance_notes],
        "blocked": resp.blocked,
        "aiWrittenHighlights": resp.ai_written_highlights,
        "posterPlan": resp.poster_plan,
        "usedModel": resp.used_model,
        "keySource": key_source,
        "request": req.model_dump(by_alias=True, mode="json"),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }


def _save_governed(cur, post_id: Optional[int], club_id: int, agenda_id: int, kind: str,
                   title: str, variants: dict, body: str, governance: dict, user: dict) -> int:
    """受控生成的結果直接存檔；核可狀態一律回到 pending（重新生成 = 重新審稿）。"""
    if post_id:
        row = _load_social_post(cur, post_id, user)
        if row[1] != club_id:
            raise HTTPException(status_code=400, detail="這則貼文與那場議程不屬於同一個分會")
        cur.execute(
            "UPDATE social_posts SET agenda_id=%s, kind=%s, title=COALESCE(NULLIF(title,''),%s),"
            " body=%s, variants=%s::jsonb,"
            " governance=%s::jsonb, review_state='pending', reviewed_by=NULL, reviewed_at=NULL,"
            " status='draft', updated_at=NOW() WHERE id=%s",
            (agenda_id, kind, title[:200], body, json.dumps(variants), json.dumps(governance), post_id))
        return post_id
    cur.execute(
        "INSERT INTO social_posts (club_id, agenda_id, kind, title, status, body, variants, images,"
        " governance, review_state) VALUES (%s,%s,%s,%s,'draft',%s,%s::jsonb,'[]'::jsonb,%s::jsonb,"
        " 'pending') RETURNING id",
        (club_id, agenda_id, kind, title[:200], body, json.dumps(variants), json.dumps(governance)))
    return cur.fetchone()[0]


def _governed_generate(req, user: dict) -> dict:
    """宣傳／回顧：跑受控引擎、存成待核可的貼文，回傳那一筆。"""
    from api._postgen.core.exceptions import LLMError
    from api._postgen.service import GenerationService

    kind = req.kind
    platforms = [p for p in req.platforms if p in SOCIAL_PLATFORMS] or list(SOCIAL_PLATFORMS)
    _social_scope(user, req.club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            try:
                opts = GovernedOptions.model_validate(req.options or {})
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"這一篇的選項不正確：{e}")
            club_id, preq = _governed_request(cur, req.agenda_id, user, kind, req.brief, opts)
            if user["role"] != "system_admin" and club_id != user["club_id"]:
                raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
            profile = _post_profile(cur, club_id)

    provider = req.provider if req.provider in _COPY_PROVIDERS else "anthropic"
    if os.getenv("LLM_FAKE") == "1":
        # Tests and local demos: PostGenerator's fake model, no key, no cost.
        from api._postgen.infrastructure.llm.fake import FakeLLMClient
        svc = GenerationService(FakeLLMClient(), profile, key_source="fake", model="fake")
        resp = svc.generate(preq)
        return _store_governed_result(svc, svc.last_ctx, svc.last_cc, resp, user, req.post_id,
                                      req.agenda_id, kind, platforms, "fake")
    api_key, source = _resolve_ai_key(user["username"], provider, club_id)
    if not api_key:
        label = "Anthropic" if provider == "anthropic" else "OpenAI"
        raise HTTPException(status_code=400,
                            detail=f"沒有可用的 {label} 帳號。請在「AI 帳號」填自己的金鑰，"
                                   "或由分會幹部設定一組分會共用的。")
    model = _copy_model(provider, req.model)
    svc = GenerationService(_engine_llm(provider, api_key, model), profile,
                            key_source=source, model=model["id"])
    try:
        resp = svc.generate(preq)
    except LLMError as e:
        raise HTTPException(status_code=502, detail=f"{e}。{e.hint}")
    return _store_governed_result(svc, svc.last_ctx, svc.last_cc, resp, user, req.post_id,
                                  req.agenda_id, kind, platforms, source)


def _store_governed_result(svc, ctx, cc, resp, user, post_id, agenda_id, kind, platforms,
                           source) -> dict:
    """把一次受控生成（網頁或 MCP 兩段式）存成待核可的貼文。

    三個平台的文字都從 `cc`——Facebook 文字印出來的那同一份內容——改寫。
    """
    variants = _platform_texts(svc, ctx, cc, resp.facebook or "", platforms)
    theme = ctx.req.topic.title_zh or ctx.req.topic.title_en
    title = ("宣傳｜" if kind == "promo" else "回顧｜") + (theme or "例會")
    governance = _governance_record(resp, ctx.req, source, cc)
    with get_db() as conn:
        with conn.cursor() as cur:
            new_id = _save_governed(cur, post_id, svc.profile.club_id, agenda_id, kind, title,
                                    variants, resp.facebook or "", governance, user)
            return _social_row(_load_social_post(cur, new_id, user))


@app.get("/api/post-facts")
def get_post_facts(agenda_id: int = Query(...), user: dict = Depends(get_current_user)):
    """生成前給使用者看的：這場的主題、總主持人與回顧文會列出的角色（填亮點筆記用）。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            f = _meeting_fields(cur, agenda_id, user)
            cur.execute("SELECT c.settings FROM agendas a JOIN clubs c ON c.id=a.club_id"
                        " WHERE a.id=%s", (agenda_id,))
            st = parse_jsonb((cur.fetchone() or [None])[0])
    d = f.pop("agenda")
    return {"theme": f.get("theme", ""), "date": f.get("date", ""), "host": _person(d.get("tme")),
            "roles": _agenda_roles(d, st)}


# ---- review gate ----

class ReviewRequest(BaseModel):
    action: str                               # approve | reject | reopen
    confirmed: List[str] = []                 # 已逐一審閱過的 AI 補寫角色
    note: str = ""


@app.post("/api/social-posts/{post_id}/review")
def review_social_post(post_id: int, req: ReviewRequest,
                       user: dict = Depends(require_club_admin_or_above)):
    """人工核可。只有幹部能做；被品質檢查擋下的不能核可。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            post = _social_row(_load_social_post(cur, post_id, user))
            state, gov = post["reviewState"], post["governance"]
            if state == "none":
                raise HTTPException(status_code=400, detail="這則貼文不是受控生成的，不需要核可")
            if req.action == "approve":
                if gov.get("blocked"):
                    raise HTTPException(status_code=400,
                                        detail="品質檢查有紅線未過，不能核可。請依治理面板修正後重新生成")
                missing = [n for n in gov.get("aiWrittenHighlights") or []
                           if n not in set(req.confirmed)]
                if missing:
                    raise HTTPException(
                        status_code=400,
                        detail="這些角色的描述是 AI 依職責補寫的，請逐一確認後再核可：" + "、".join(missing))
                new_state = "approved"
            elif req.action == "reject":
                new_state = "rejected"
            elif req.action == "reopen":
                new_state = "pending"
            else:
                raise HTTPException(status_code=400, detail="action 必須是 approve、reject 或 reopen")
            gov = {**gov, "reviewNote": req.note[:500]} if req.note else gov
            cur.execute("UPDATE social_posts SET review_state=%s, governance=%s::jsonb,"
                        " reviewed_by=%s, reviewed_at=NOW(), updated_at=NOW() WHERE id=%s",
                        (new_state, json.dumps(gov), user["username"], post_id))
            return _social_row(_load_social_post(cur, post_id, user))


def _require_approved(post: dict):
    if post["reviewState"] in ("pending", "rejected"):
        raise HTTPException(status_code=403,
                            detail="這則貼文還沒通過人工核可（目前：" +
                                   {"pending": "待核可", "rejected": "已退回"}[post["reviewState"]] +
                                   "）。請先在貼文的治理面板完成核可")


# ---- poster (PPTX) ----

class PosterRequest(BaseModel):
    template_id: str = ""
    # None = 沒給，沿用這則貼文已存的海報照片；{} = 全部不放。
    photos: Optional[Dict[str, str]] = None   # PHOTO_HOST／PHOTO_GROUP → 本分會上傳的圖片網址
    role_photos: Optional[Dict[str, str]] = None  # 角色姓名 → 本分會上傳的圖片網址


def _download_r2(url: str, suffix: str) -> str:
    """R2 上的檔案 → 本機暫存路徑。只收本系統 R2 的網址。"""
    import tempfile
    key = _store_key(url)
    if not key:
        raise HTTPException(status_code=400, detail="檔案不在本系統的儲存空間")
    raw, _ = _store_get(key, limit=30 * 1024 * 1024)
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
    return path


def _template_local_path(tpl: dict) -> str:
    from api._postgen.modules.template_selector import pptx_registry
    if tpl.get("file_url"):
        return _download_r2(tpl["file_url"], ".pptx")
    return str(pptx_registry.template_path(tpl))


_PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _is_club_photo(club_id: int, url: str) -> bool:
    """這個分會上傳到本系統 R2 的圖片。海報照片只收這種——別處的網址不下載。"""
    key = _store_key(url)
    return (bool(key) and key.startswith(f"media/clubs/{club_id}/")
            and ".." not in url and key.lower().endswith(_PHOTO_EXTS))


def _poster_photo_picks(club_id: int, photos: dict, role_photos: dict) -> tuple[dict, dict]:
    photos = {k: v for k, v in (photos or {}).items() if v and k in ("PHOTO_HOST", "PHOTO_GROUP")}
    role_photos = {k: v for k, v in (role_photos or {}).items() if k and v}
    if not all(_is_club_photo(club_id, v) for v in [*photos.values(), *role_photos.values()]):
        raise HTTPException(status_code=400,
                            detail="海報照片要是本分會上傳到系統的圖片（jpg、png、webp、gif）")
    return photos, role_photos


def _save_poster_photos(post_id: int, photos: dict, role_photos: dict) -> None:
    """記下哪張照片放哪個框。不算內容：不動 updated_at，重新生成貼文時會清掉。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE social_posts SET governance = COALESCE(governance, '{}'::jsonb)"
                        " || jsonb_build_object('posterPhotos', %s::jsonb) WHERE id=%s",
                        (json.dumps({"photos": photos, "rolePhotos": role_photos}), post_id))


def _build_poster(post: dict, club_id: int, req: PosterRequest) -> dict:
    """依存好的海報計畫填模板 → 上傳 R2 → 回傳網址。不重新呼叫模型。"""
    from api._postgen.infrastructure.pptx.template_filler import fill_template
    from api._postgen.modules.template_selector import pptx_registry
    from api._postgen.renderers import pptx as pptx_renderer
    from api._postgen.schemas.post_request import PostRequest
    from api._postgen.domain.canonical_content import CanonicalContent

    _require_approved(post)
    gov = post["governance"]
    plan = dict(gov.get("posterPlan") or {})
    if not plan:
        raise HTTPException(status_code=400, detail="這則貼文沒有海報計畫，請勾選海報後重新生成")
    with get_db() as conn:
        with conn.cursor() as cur:
            profile = _post_profile(cur, club_id)
    templates = pptx_registry.list_templates(list(profile.templates), plan.get("use"))
    tpl = pptx_registry.resolve_from(templates, req.template_id or plan.get("template_id"))
    if not tpl:
        raise HTTPException(status_code=404, detail="找不到這個海報模板")
    if req.template_id and req.template_id != plan.get("template_id"):
        # Another template: the same content and facts, re-planned for its
        # page count. Nothing is regenerated.
        if not gov.get("content"):
            raise HTTPException(status_code=400,
                                detail="這則貼文產生得比較早，只能用原本的模板；要換模板請重新產生")
        preq = PostRequest.model_validate(gov.get("request") or {})
        cc = CanonicalContent.model_validate(gov["content"])
        plan = pptx_renderer.build_poster_plan(preq, cc, profile.settings(), [tpl], tpl["id"]) or plan
        if plan.get("dropped_roles"):
            raise HTTPException(status_code=400, detail="這個模板頁數不夠，會漏掉角色："
                                                        + "、".join(plan["dropped_roles"]))
    saved = gov.get("posterPhotos") or {}
    photos, role_photos = _poster_photo_picks(
        club_id,
        saved.get("photos") if req.photos is None else req.photos,
        saved.get("rolePhotos") if req.role_photos is None else req.role_photos)
    temp_files = []
    downloaded = {}

    def resolve_photo(ref):
        if not _is_club_photo(club_id, ref):
            return None
        if ref not in downloaded:   # one photo can fill several frames
            downloaded[ref] = _download_r2(ref, os.path.splitext(ref)[1] or ".jpg")
            temp_files.append(downloaded[ref])
        return downloaded[ref]

    plan["photos"] = photos
    plan["role_photos"] = pptx_renderer.role_photos_by_name(
        plan.get("role_pages") or [], role_photos,
        int(tpl.get("role_slots_per_page") or 4))
    src = _template_local_path(tpl)
    try:
        data = fill_template(src, plan, resolve_photo=resolve_photo)
    finally:
        for p in temp_files + ([src] if tpl.get("file_url") else []):
            try:
                os.remove(p)
            except OSError:
                pass
    key = f"media/clubs/{club_id}/social/poster_{post['id']}_{uuid.uuid4().hex[:8]}.pptx"
    _store_put(key, data, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
    _save_poster_photos(post["id"], photos, role_photos)
    return {"url": _store_url(key), "template": tpl["id"], "templateName": tpl["name"],
            "photos": photos, "rolePhotos": role_photos}


@app.post("/api/social-posts/{post_id}/poster")
def make_post_poster(post_id: int, req: PosterRequest,
                     user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            post = _social_row(_load_social_post(cur, post_id, user))
    return _build_poster(post, post["clubId"], req)


@app.put("/api/social-posts/{post_id}/poster-photos")
def save_post_poster_photos(post_id: int, req: PosterRequest,
                            user: dict = Depends(require_club_admin_or_above)):
    """海報照片一上傳就記下來，不必等產生海報（也不必按貼文的儲存）。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            post = _social_row(_load_social_post(cur, post_id, user))
    saved = post["governance"].get("posterPhotos") or {}
    photos, role_photos = _poster_photo_picks(
        post["clubId"],
        saved.get("photos") if req.photos is None else req.photos,
        saved.get("rolePhotos") if req.role_photos is None else req.role_photos)
    _save_poster_photos(post_id, photos, role_photos)
    return {"photos": photos, "rolePhotos": role_photos}


# ---- club post prefs ----

def _prefs_scope(user: dict, club_id: int) -> int:
    cid = _social_scope(user, club_id)
    if cid is None:
        raise HTTPException(status_code=400, detail="請指定分會")
    return cid


@app.get("/api/clubs/{club_id}/post-prefs")
def get_post_prefs(club_id: int, user: dict = Depends(get_current_user)):
    from api._postgen import context as pctx
    cid = _prefs_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            profile = _post_profile(cur, cid)
    brand = profile.brand()
    return {
        "prefs": profile.prefs,
        # What applies when a field is left blank, for placeholders.
        "defaults": {
            "brand_signature": pctx.DEFAULT_SIGNATURE.format(name=profile.name or "本分會"),
            "fixed_hashtags": pctx.DEFAULT_FIXED_HASHTAGS,
            "banned_words": pctx.DEFAULT_BANNED_WORDS,
            "post_persona": pctx.DEFAULT_PERSONA,
        },
        "effective": {k: brand[k] for k in ("brand_signature", "fixed_hashtags", "banned_words")},
        # Each knob's options with the instruction the model actually gets, so
        # the settings page can say what a choice does (the engine owns both).
        "tuningChoices": {k: [{"value": v, "hint": hint} for v, hint in opts.items()]
                          for k, opts in pctx.TUNING_CHOICES.items()},
        "maxLength": pctx.POST_PREF_MAX,
        "templateTokens": _template_token_help(),
        "standing": profile.standing,
    }


def _template_token_help() -> dict:
    """The marks a poster template may use, per kind — from the engine's contract."""
    from api._postgen.domain import template_tokens as tt
    return {
        "PRE_EVENT": {"required": sorted(tt.PRE_EVENT_REQUIRED), "optional": sorted(tt.PRE_EVENT_OPTIONAL),
                      "photos": sorted(tt.PRE_EVENT_PHOTOS)},
        "POST_REVIEW": {"required": sorted(tt.RECAP_COVER_REQUIRED | tt.RECAP_ROLE_REQUIRED
                                           | tt.RECAP_CLOSING_REQUIRED),
                        "optional": sorted(tt.RECAP_COVER_OPTIONAL | tt.RECAP_ROLE_OPTIONAL
                                           | tt.RECAP_CLOSING_OPTIONAL),
                        "photos": sorted(tt.RECAP_PHOTOS)},
    }


@app.put("/api/clubs/{club_id}/post-prefs")
def update_post_prefs(club_id: int, payload: Dict[str, Any],
                      user: dict = Depends(require_club_admin_or_above)):
    from api._postgen.context import clean_prefs
    cid = _prefs_scope(user, club_id)
    # null = back to the default (the only way to undo a list, since an empty
    # list is itself a choice: "no fixed hashtags").
    reset = {k for k, v in payload.items() if v is None}
    try:
        cleaned = clean_prefs({k: v for k, v in payload.items() if v is not None})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT prefs FROM club_post_prefs WHERE club_id=%s", (cid,))
            row = cur.fetchone()
            merged = {**(parse_jsonb(row[0]) if row else {}), **cleaned}
            # A list explicitly emptied is a decision ("no fixed hashtags");
            # a blank text field means "use the default", so drop it.
            merged = {k: v for k, v in merged.items()
                      if k not in reset and (isinstance(v, list) or v)}
            cur.execute("INSERT INTO club_post_prefs (club_id, prefs, updated_by, updated_at)"
                        " VALUES (%s,%s::jsonb,%s,NOW()) ON CONFLICT (club_id) DO UPDATE"
                        " SET prefs=EXCLUDED.prefs, updated_by=EXCLUDED.updated_by, updated_at=NOW()",
                        (cid, json.dumps(merged), user["username"]))
    return get_post_prefs(cid, user)


# ---- poster templates ----

def _template_row(r) -> dict:
    return {"id": r[0], "clubId": r[1], "use": r[2], "name": r[3], "style": r[4] or [],
            "fileUrl": r[5], "roleSlotsPerPage": r[6], "rolePages": r[7], "enabled": r[8],
            "source": "upload"}


_TEMPLATE_COLS = "id, club_id, use, name, style, file_url, role_slots_per_page, role_pages, enabled"


@app.get("/api/post-templates")
def list_post_templates(club_id: Optional[int] = Query(default=None),
                        user: dict = Depends(get_current_user)):
    from api._postgen.modules.template_selector import pptx_registry
    cid = _social_scope(user, club_id)
    builtin = [{"id": t["id"], "use": t["use"], "name": t["name"], "style": t["style"],
                "rolePages": t.get("role_pages"), "enabled": True, "source": "builtin"}
               for t in pptx_registry.list_templates([])]
    if cid is None:
        return builtin
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_TEMPLATE_COLS} FROM post_templates WHERE club_id=%s"
                        " ORDER BY created_at", (cid,))
            uploaded = [_template_row(r) for r in cur.fetchall()]
    return uploaded + builtin


def check_poster_template(path: str, use: str) -> dict:
    """上傳的 .pptx 在存進模板庫之前先檢查：缺必要 token 拒收，不認得的只警告。"""
    from pptx import Presentation
    from api._postgen.domain import template_tokens as tt

    try:
        prs = Presentation(path)
    except Exception:
        return {"errors": ["這不是可以開啟的 PowerPoint 檔"], "warnings": [], "slides": 0}
    found = set()
    for slide in prs.slides:
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                found |= set(tt.find_tokens(shape.text_frame.text))
    slides = len(prs.slides)
    if use == "POST_REVIEW":
        required = tt.RECAP_COVER_REQUIRED | tt.RECAP_ROLE_REQUIRED | tt.RECAP_CLOSING_REQUIRED
    else:
        required = tt.PRE_EVENT_REQUIRED
    errors = [f"缺少必要標記 {{{{{k}}}}}" for k in sorted(required - found)]
    if use == "POST_REVIEW" and slides < 3:
        errors.append("回顧模板至少要 3 頁（封面、角色頁、封底）")
    unknown = sorted(found - tt.ALL_KNOWN)
    return {"errors": errors, "warnings": [f"不認得的標記 {{{{{k}}}}}，產出時會是空白" for k in unknown],
            "slides": slides}


class PostTemplateRequest(BaseModel):
    club_id: Optional[int] = None
    use: str = "PRE_EVENT"
    name: str = ""
    style: List[str] = []
    file_url: str = ""
    role_slots_per_page: int = 4
    enabled: bool = True


def _add_post_template(cid: int, use: str, local_path: str, store, name: str, style: list,
                       slots: int, enabled: bool, username: str) -> dict:
    """
    Check a .pptx and add it to the club's template library — the one path
    for both the web upload and MCP's upload_post_template. `store()` puts
    the file where it will live and returns its URL; it runs only after the
    check passes, so a refused template leaves nothing behind.
    """
    use = (use or "").upper()
    if use not in ("PRE_EVENT", "POST_REVIEW"):
        raise HTTPException(status_code=400, detail="用途必須是 PRE_EVENT（宣傳）或 POST_REVIEW（回顧）")
    result = check_poster_template(local_path, use)
    if result["errors"]:
        raise HTTPException(status_code=400, detail="模板有問題，未存入：" + "；".join(result["errors"]))
    file_url = store()
    tid = f"club{cid}_{uuid.uuid4().hex[:10]}"
    role_pages = max(result["slides"] - 2, 1) if use == "POST_REVIEW" else None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO post_templates (id, club_id, use, name, style, file_url,"
                " role_slots_per_page, role_pages, enabled, created_by)"
                " VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s)",
                (tid, cid, use, (name or "未命名模板")[:100], json.dumps([str(x) for x in style][:10]),
                 file_url, max(1, min(int(slots or 4), 8)), role_pages, enabled, username))
            cur.execute(f"SELECT {_TEMPLATE_COLS} FROM post_templates WHERE id=%s", (tid,))
            return {**_template_row(cur.fetchone()), "warnings": result["warnings"]}


@app.post("/api/post-templates")
def create_post_template(req: PostTemplateRequest,
                         user: dict = Depends(require_club_admin_or_above)):
    cid = _prefs_scope(user, req.club_id) if req.club_id is not None else _prefs_scope(user, user["club_id"])
    # Only a file uploaded under this club (POST /upload/presign files it
    # there) — not some other club's file that happens to be in the bucket.
    if not (_store_key(req.file_url) or "").startswith(f"media/clubs/{cid}/"):
        raise HTTPException(status_code=400, detail="模板檔案必須是上傳到本分會的檔案")
    path = _download_r2(req.file_url, ".pptx")
    try:
        return _add_post_template(cid, req.use, path, lambda: req.file_url, req.name, req.style,
                                  req.role_slots_per_page, req.enabled, user["username"])
    finally:
        os.remove(path)


def _load_template(cur, template_id: str, user: dict):
    cur.execute(f"SELECT {_TEMPLATE_COLS} FROM post_templates WHERE id=%s", (template_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這個模板（內建模板不能修改）")
    if user["role"] != "system_admin" and row[1] != user["club_id"]:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
    return row


@app.get("/api/post-templates/{template_id}/file")
def download_post_template(template_id: str, club_id: Optional[int] = Query(default=None),
                           user: dict = Depends(get_current_user)):
    """The .pptx itself — so a designer can start from a built-in one."""
    from api._postgen.modules.template_selector import pptx_registry
    builtin = next((t for t in pptx_registry.list_templates([]) if t["id"] == template_id), None)
    if builtin:
        with open(pptx_registry.template_path(builtin), "rb") as fh:
            data = fh.read()
    else:
        with get_db() as conn:
            with conn.cursor() as cur:
                row = _load_template(cur, template_id, user)
        data, _ = _store_get(_store_key(row[5]) or "")
    return Response(content=data, media_type=(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"))


@app.put("/api/post-templates/{template_id}")
def update_post_template(template_id: str, payload: Dict[str, Any],
                         user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _load_template(cur, template_id, user)
            name = str(payload.get("name", row[3]) or "")[:100]
            style = payload.get("style", row[4] or [])
            enabled = bool(payload.get("enabled", row[8]))
            cur.execute("UPDATE post_templates SET name=%s, style=%s::jsonb, enabled=%s WHERE id=%s",
                        (name, json.dumps([str(s) for s in style][:10]), enabled, template_id))
            cur.execute(f"SELECT {_TEMPLATE_COLS} FROM post_templates WHERE id=%s", (template_id,))
            return _template_row(cur.fetchone())


@app.delete("/api/post-templates/{template_id}")
def delete_post_template(template_id: str, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            _load_template(cur, template_id, user)
            cur.execute("DELETE FROM post_templates WHERE id=%s", (template_id,))
    return {"ok": True}


# ------------------------------------------------------------------ AI credentials
# Users connect their own AI accounts, so their API keys live in the database
# — which means they must be encrypted at rest and must never travel back to
# the browser. Two rules hold everywhere below:
#   1. Nothing writes a key to the DB except through _seal(); nothing reads one
#      except _open(), and _open() is only ever called server-side, seconds
#      before the outbound API call that needs it.
#   2. No endpoint returns a key. The UI gets a masked hint and a boolean.
#
# CREDENTIALS_SECRET_KEY is the master secret. There is no fallback and no
# default: without it, storing a key fails loudly rather than silently landing
# in plaintext. Generate one with `openssl rand -base64 32`.
CREDENTIALS_SECRET_KEY = os.getenv("CREDENTIALS_SECRET_KEY", "")

AI_PROVIDERS = ("openai", "anthropic")


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise HTTPException(status_code=503, detail="伺服器缺少 cryptography 套件，請聯絡管理員")
    if not CREDENTIALS_SECRET_KEY:
        raise HTTPException(
            status_code=503,
            detail="伺服器尚未設定 CREDENTIALS_SECRET_KEY，為了避免金鑰以明文存放，暫時無法儲存",
        )
    import base64
    import hashlib
    # Fernet needs exactly 32 urlsafe-base64 bytes; accept any passphrase and
    # fold it down, so the operator can paste whatever `openssl rand` gave them.
    digest = hashlib.sha256(CREDENTIALS_SECRET_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _seal(api_key: str) -> str:
    return _fernet().encrypt(api_key.encode("utf-8")).decode("ascii")


def _open(cipher: str) -> str:
    try:
        return _fernet().decrypt(cipher.encode("ascii")).decode("utf-8")
    except HTTPException:
        raise
    except Exception:
        # Wrong/rotated CREDENTIALS_SECRET_KEY, or a corrupted row.
        raise HTTPException(status_code=400,
                            detail="無法解開已儲存的金鑰，請重新設定一次 API 金鑰")


def _key_hint(api_key: str) -> str:
    tail = api_key[-4:] if len(api_key) >= 4 else ""
    return f"…{tail}"


# A club's shared AI key lives in club_secrets under this name. That table is
# already a name/value store for the Meta credentials and encrypts with the
# same Fernet master key, so a shared AI account costs no migration.
def _club_ai_name(provider: str) -> str:
    return f"ai_{provider}"


def _load_api_key(username: str, provider: str,
                  club_id: Optional[int] = None) -> Optional[str]:
    """
    Whose account pays, in order: yours, then the club's, then the server's.

    Personal first is the point of allowing both. An officer who connects a
    key has said they want their own account billed, and a club key appearing
    later must not quietly take that over. The club key is the floor, so a new
    officer can write a post on their first day without registering with
    Anthropic — which for a committee that turns over every 1 July is the
    difference between a tool people use and one they re-provision each year.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key_cipher FROM user_ai_credentials"
                        " WHERE username=%s AND provider=%s", (username, provider))
            row = cur.fetchone()
    if row:
        return _open(row[0])
    if club_id is not None:
        return _get_club_secret(club_id, _club_ai_name(provider))
    return None


def _club_ai_hints(club_id: Optional[int]) -> dict:
    if club_id is None:
        return {}
    return {p: _club_secret_hint(club_id, _club_ai_name(p)) for p in AI_PROVIDERS}


class AiCredentialRequest(BaseModel):
    api_key: str


@app.get("/api/me/ai-credentials")
def list_ai_credentials(user: dict = Depends(get_current_user)):
    """Which providers this user has connected — hints only, never the keys."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT provider, key_hint, updated_at FROM user_ai_credentials"
                        " WHERE username=%s", (user["username"],))
            rows = cur.fetchall()
    have = {r[0]: {"provider": r[0], "hint": r[1],
                   "updatedAt": r[2].isoformat() if r[2] else ""} for r in rows}

    # Whether a provider still works with no key of your own. Anthropic has a
    # server-wide key to fall back on; OpenAI does not, by design — there is no
    # server OpenAI account to spend. The browser cannot see either, and without
    # being told it cannot tell "not connected but works" from "not connected
    # and will fail" — which are the same label and very different outcomes.
    fallback = {"anthropic": bool(os.getenv("ANTHROPIC_API_KEY")), "openai": False}
    club = _club_ai_hints(user.get("club_id"))
    return [
        {**have.get(p, {"provider": p, "hint": "", "updatedAt": ""}),
         "serverFallback": fallback.get(p, False),
         # What this person falls back to with no key of their own. Without it
         # the UI shows one "未連接" for three very different outcomes.
         "clubHint": club.get(p, "")}
        for p in AI_PROVIDERS
    ]


@app.put("/api/me/ai-credentials/{provider}")
def set_ai_credential(provider: str, req: AiCredentialRequest,
                      user: dict = Depends(get_current_user)):
    if provider not in AI_PROVIDERS:
        raise HTTPException(status_code=400, detail="不支援這個 AI 服務")
    key = req.api_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="API 金鑰不得為空")

    cipher = _seal(key)      # fails before touching the DB if the secret is unset
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO user_ai_credentials (username, provider, key_cipher, key_hint)"
                " VALUES (%s,%s,%s,%s)"
                " ON CONFLICT (username, provider) DO UPDATE"
                " SET key_cipher=EXCLUDED.key_cipher, key_hint=EXCLUDED.key_hint,"
                "     updated_at=NOW()",
                (user["username"], provider, cipher, _key_hint(key)),
            )
    return {"ok": True, "hint": _key_hint(key)}


@app.delete("/api/me/ai-credentials/{provider}")
def delete_ai_credential(provider: str, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_ai_credentials WHERE username=%s AND provider=%s",
                        (user["username"], provider))
    return {"ok": True}


@app.get("/api/clubs/{club_id}/ai-credentials")
def list_club_ai_credentials(club_id: int,
                             user: dict = Depends(require_club_admin_or_above)):
    """The club's shared AI accounts — masked hints only, never the keys."""
    _social_scope(user, club_id)
    return [{"provider": p, "hint": _club_secret_hint(club_id, _club_ai_name(p))}
            for p in AI_PROVIDERS]


@app.put("/api/clubs/{club_id}/ai-credentials/{provider}")
def set_club_ai_credential(club_id: int, provider: str, req: AiCredentialRequest,
                           user: dict = Depends(require_club_admin_or_above)):
    if provider not in AI_PROVIDERS:
        raise HTTPException(status_code=400, detail="不支援這個 AI 服務")
    key = req.api_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="請貼上 API 金鑰")
    # Everyone in the club spends this one, so it is the club's call to set it,
    # not any member's.
    hint = _set_club_secret(club_id, _club_ai_name(provider), key)
    return {"provider": provider, "hint": hint}


@app.delete("/api/clubs/{club_id}/ai-credentials/{provider}")
def drop_club_ai_credential(club_id: int, provider: str,
                            user: dict = Depends(require_club_admin_or_above)):
    _social_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM club_secrets WHERE club_id=%s AND name=%s",
                        (club_id, _club_ai_name(provider)))
    return {"ok": True}


# ------------------------------------------------------------------ AI jobs
# Image generation takes long enough (tens of seconds) that hanging the browser
# on one HTTP response is the wrong shape: close the laptop lid, lose a picture
# OpenAI has already charged for. So the *row* owns the result, not the
# response, and the client polls it:
#
#   POST /api/ai-jobs           → creates a 'queued' row, returns its id at once
#   POST /api/ai-jobs/{id}/run  → claims the row and does the work (fire-and-forget)
#   GET  /api/ai-jobs/{id}      → what the browser polls while it spins
#
# What this does NOT do is move the work off the request. There is no worker
# process on serverless, so /run still has to finish inside the function's
# maxDuration — the win is that the browser is no longer coupled to it, a
# dropped connection no longer loses the result, and the user can keep editing
# meanwhile. `updated_at` is what lets a poller call a job dead when its
# invocation was killed mid-flight, instead of spinning forever.

_JOB_KINDS = ("image",)
_IMAGE_SIZES = ("1024x1024", "1024x1536", "1536x1024")
_JOB_STALE_SECONDS = 300
_JOB_COLS = "id, kind, status, result, error, created_at, updated_at"


class AiJobRequest(BaseModel):
    kind:    str = "image"
    club_id: Optional[int] = None
    params:  Dict[str, Any] = {}


def _job_row(r):
    return {
        "id": r[0], "kind": r[1], "status": r[2],
        "result": r[3], "error": r[4],
        "createdAt": r[5].isoformat() if r[5] else "",
        "updatedAt": r[6].isoformat() if r[6] else "",
    }


def _generate_image(username: str, club_id: Optional[int], params: dict) -> dict:
    """One OpenAI image, uploaded to R2. Returns the stored-image shape."""
    prompt = str(params.get("prompt") or "").strip()
    size = params.get("size") or "1024x1024"
    if not prompt:
        raise HTTPException(status_code=400, detail="請先描述想要的圖片內容")
    if size not in _IMAGE_SIZES:
        raise HTTPException(status_code=400, detail="不支援這個圖片尺寸")

    model = next((m["id"] for m in IMAGE_MODELS if m["id"] == params.get("model")),
                 _default_model(IMAGE_MODELS)["id"])
    quality = params.get("quality") if params.get("quality") in IMAGE_QUALITIES \
        else IMAGE_QUALITIES[0]

    api_key = _load_api_key(username, "openai", club_id)
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="沒有可用的 OpenAI 帳號。請在「AI 帳號」填自己的金鑰，"
                   "或由分會幹部設定一組分會共用的。")
    try:
        from openai import OpenAI
    except ImportError:
        raise HTTPException(status_code=503, detail="伺服器缺少 openai 套件，請聯絡管理員")

    try:
        call = {"model": model, "prompt": prompt, "size": size, "n": 1}
        # `auto` is the API's own default; sending it explicitly is the same
        # request, so it is left off rather than risking a model that does not
        # accept the parameter at all.
        if quality != "auto":
            call["quality"] = quality
        result = OpenAI(api_key=api_key).images.generate(**call)
    except Exception as e:
        # Surface OpenAI's own wording — it is what tells the user their key is
        # wrong, their quota is spent, or their org is not verified for this
        # model (a common first-run blocker on gpt-image-1).
        detail = getattr(e, "message", None) or str(e)
        raise HTTPException(status_code=502,
                            detail=f"OpenAI 生圖失敗（{model} / {quality}）：{detail}"[:400])

    item = (result.data or [None])[0]
    if item is None:
        raise HTTPException(status_code=502, detail="OpenAI 沒有回傳圖片")

    import base64
    if getattr(item, "b64_json", None):
        raw = base64.b64decode(item.b64_json)
    elif getattr(item, "url", None):
        import urllib.request
        with urllib.request.urlopen(item.url, timeout=60) as res:
            raw = res.read(16 * 1024 * 1024)
    else:
        raise HTTPException(status_code=502, detail="OpenAI 回傳的圖片格式無法讀取")

    # Straight into R2: Instagram and Threads can only publish an image the
    # platform itself can fetch over HTTP, so a post's images have to live at a
    # public URL anyway, and publishing gets that for free.
    base = f"media/clubs/{club_id}/social" if club_id else "media/social"
    key = f"{base}/{uuid.uuid4()}.png"
    try:
        _store_put(key, raw, "image/png")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="圖片產生成功，但上傳雲端失敗")

    return {"url": _store_url(key), "name": "AI 生成圖片", "type": "image"}


_JOB_RUNNERS = {"image": _generate_image}


@app.post("/api/ai-jobs")
def create_ai_job(req: AiJobRequest, user: dict = Depends(require_club_admin_or_above)):
    if req.kind not in _JOB_KINDS:
        raise HTTPException(status_code=400, detail="不支援這種工作")
    cid = _social_scope(user, req.club_id)
    job_id = uuid.uuid4().hex
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_jobs (id, username, club_id, kind, status, params)"
                " VALUES (%s,%s,%s,%s,'queued',%s::jsonb)",
                (job_id, user["username"], cid, req.kind, json.dumps(req.params)),
            )
    return {"id": job_id, "status": "queued"}


@app.post("/api/ai-jobs/{job_id}/run")
def run_ai_job(job_id: str, user: dict = Depends(require_club_admin_or_above)):
    """Claim and execute. Safe to call twice — only the first caller wins."""
    with get_db() as conn:
        with conn.cursor() as cur:
            # Atomic claim: a duplicate fire (double click, a retry) must not
            # buy a second image from OpenAI.
            cur.execute(
                "UPDATE ai_jobs SET status='running', updated_at=NOW()"
                " WHERE id=%s AND username=%s AND status='queued'"
                " RETURNING kind, club_id, params",
                (job_id, user["username"]),
            )
            claimed = cur.fetchone()
            if claimed is None:
                cur.execute(f"SELECT {_JOB_COLS} FROM ai_jobs WHERE id=%s AND username=%s",
                            (job_id, user["username"]))
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="找不到這個工作")
                return _job_row(row)          # already running, or already finished
            kind, club_id, params = claimed[0], claimed[1], parse_jsonb(claimed[2])

    try:
        result = _JOB_RUNNERS[kind](user["username"], club_id, params)
        status, payload, err = "done", json.dumps(result), None
    except HTTPException as e:
        status, payload, err = "error", None, str(e.detail)
    except Exception:
        status, payload, err = "error", None, "產生失敗，請稍後再試"

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_jobs SET status=%s, result=%s::jsonb, error=%s, updated_at=NOW()"
                " WHERE id=%s",
                (status, payload, err, job_id),
            )
            cur.execute(f"SELECT {_JOB_COLS} FROM ai_jobs WHERE id=%s", (job_id,))
            return _job_row(cur.fetchone())


@app.get("/api/ai-jobs/{job_id}")
def get_ai_job(job_id: str, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_JOB_COLS} FROM ai_jobs WHERE id=%s AND username=%s",
                        (job_id, user["username"]))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="找不到這個工作")

            job = _job_row(row)
            # The invocation doing the work can be killed without ever writing a
            # result. Without this the browser would spin forever.
            if job["status"] == "running" and row[6] is not None:
                age = (datetime.now(timezone.utc) - row[6]).total_seconds()
                if age > _JOB_STALE_SECONDS:
                    cur.execute("UPDATE ai_jobs SET status='error', error=%s,"
                                " updated_at=NOW() WHERE id=%s",
                                ("產生逾時，請再試一次", job_id))
                    job["status"], job["error"] = "error", "產生逾時，請再試一次"
            return job


# ==================================================================
# META (Facebook / Instagram / Threads)
# ==================================================================
# Everything that talks to Meta lives in this one section on purpose: none of
# it can be exercised without a real App, a real review, and real tokens, so
# when it first meets the live API the blast radius should be one file region
# rather than the whole backend. Every failure re-raises Meta's own message
# verbatim — that is what will actually tell you which of the many setup steps
# is missing.
#
# Credentials model, and why it differs from the AI keys:
#   * AI keys are per *user* — a personal account is being billed.
#   * A Page is a *club* asset. The president connects it; the education VP
#     must be able to post to it. So App credentials and access tokens are
#     per club (club_secrets / club_social_accounts).
#
# The App ID / App Secret are per club rather than one global pair because
# App Review is granted per App: a club that registers its own App can post to
# its own Pages in development mode without any review at all, which is the
# only route that does not involve a multi-week approval. A server-wide pair is
# still honoured as a fallback for whoever does get reviewed.

META_GRAPH_VERSION = os.getenv("META_GRAPH_VERSION", "v21.0")
META_GRAPH_HOST    = "https://graph.facebook.com"
THREADS_GRAPH_HOST = "https://graph.threads.net"

# Server-wide fallback App, used only when a club has not registered its own.
META_APP_ID     = os.getenv("META_APP_ID", "")
META_APP_SECRET = os.getenv("META_APP_SECRET", "")

# Threads issues its OWN App ID/Secret under the "Access the Threads API"
# use case. They are different values from the Facebook App's pair, even
# though both live under the same App in the console.
THREADS_APP_ID     = os.getenv("THREADS_APP_ID", "")
THREADS_APP_SECRET = os.getenv("THREADS_APP_SECRET", "")

# What each connection asks Meta for. `pages_manage_posts` and
# `instagram_content_publish` are the two that require App Review before they
# work for anyone who is not a developer/tester on the App.
META_SCOPES = [
    "pages_show_list",
    "pages_read_engagement",
    "pages_manage_posts",
    "instagram_basic",
    "instagram_content_publish",
    "business_management",
]
THREADS_SCOPES = ["threads_basic", "threads_content_publish"]

SOCIAL_ACCOUNT_PLATFORMS = ("facebook", "instagram", "threads")


# ------------------------------------------------------------------ club secrets
def _set_club_secret(club_id: int, name: str, value: str) -> str:
    cipher = _seal(value)          # refuses if CREDENTIALS_SECRET_KEY is unset
    hint = _key_hint(value)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO club_secrets (club_id, name, value_cipher, hint)"
                " VALUES (%s,%s,%s,%s)"
                " ON CONFLICT (club_id, name) DO UPDATE"
                " SET value_cipher=EXCLUDED.value_cipher, hint=EXCLUDED.hint,"
                "     updated_at=NOW()",
                (club_id, name, cipher, hint),
            )
    return hint


def _get_club_secret(club_id: int, name: str) -> Optional[str]:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value_cipher FROM club_secrets"
                        " WHERE club_id=%s AND name=%s", (club_id, name))
            row = cur.fetchone()
    return _open(row[0]) if row else None


def _club_secret_hint(club_id: int, name: str) -> str:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT hint FROM club_secrets WHERE club_id=%s AND name=%s",
                        (club_id, name))
            row = cur.fetchone()
    return row[0] if row else ""


def _app_pair(club_id: Optional[int], settings_key: str, secret_name: str,
              env_id: str, env_secret: str, label: str) -> tuple:
    """(app_id, app_secret) for this club, falling back to the server-wide pair."""
    app_id = ""
    if club_id is not None:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT settings FROM clubs WHERE id=%s", (club_id,))
                row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="找不到此分會")
        app_id = (parse_jsonb(row[0]).get(settings_key) or "").strip()

    secret = _get_club_secret(club_id, secret_name) if club_id is not None else None
    if not app_id or not secret:
        app_id, secret = app_id or env_id, secret or env_secret
    if not app_id or not secret:
        raise HTTPException(
            status_code=400,
            detail=f"這個分會還沒有填 {label} App ID / App Secret，請先到分會設定填寫",
        )
    return app_id, secret


def _meta_app(club_id: Optional[int]) -> tuple:
    return _app_pair(club_id, "meta_app_id", "meta_app_secret",
                     META_APP_ID, META_APP_SECRET, "Meta")


def _threads_app(club_id: Optional[int]) -> tuple:
    """
    The Threads pair, which is NOT the Facebook App's pair.

    Deliberately no fallback to the Meta credentials: sending the Facebook
    App ID to threads.net/oauth/authorize comes back not as "wrong app" but
    as "Authorization Failed: No app ID was sent with the request" — an error
    that sends you hunting for a missing parameter which is in fact present.
    Failing here, naming the field, is the cheaper failure.
    """
    return _app_pair(club_id, "threads_app_id", "threads_app_secret",
                     THREADS_APP_ID, THREADS_APP_SECRET, "Threads")


# ------------------------------------------------------------------ graph calls
def _graph(url: str, params: dict = None, method: str = "GET") -> dict:
    """One Graph API call. Meta's own error text is what comes back on failure."""
    import urllib.error
    import urllib.parse
    import urllib.request

    payload = urllib.parse.urlencode({k: v for k, v in (params or {}).items()
                                      if v is not None})
    if method == "GET":
        req = urllib.request.Request(f"{url}?{payload}" if payload else url)
    else:
        req = urllib.request.Request(url, data=payload.encode("utf-8"), method=method)

    try:
        with urllib.request.urlopen(req, timeout=45) as res:
            return json.loads(res.read(8 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = (json.loads(e.read().decode("utf-8")).get("error") or {})
            msg = err.get("message") or f"HTTP {e.code}"
            # The code/subcode pair is the searchable half of a Meta error.
            # The prose alone is not enough to act on: "The requested
            # resource does not exist" is returned for several unrelated
            # causes, and without the code there is no way to tell which.
            tags = [str(err[k]) for k in ("code", "error_subcode") if err.get(k)]
            if tags:
                msg = f"{msg} [{'/'.join(tags)}]"
        except Exception:
            msg = f"HTTP {e.code}"
        raise HTTPException(status_code=502, detail=f"Meta 回應錯誤：{msg}"[:400])
    except Exception:
        raise HTTPException(status_code=502, detail="無法連線至 Meta，請稍後再試")


def _fb(path: str, params: dict = None, method: str = "GET") -> dict:
    return _graph(f"{META_GRAPH_HOST}/{META_GRAPH_VERSION}/{path}", params, method)


def _th(path: str, params: dict = None, method: str = "GET") -> dict:
    return _graph(f"{THREADS_GRAPH_HOST}/{path}", params, method)


# ------------------------------------------------------------------ accounts
def _save_social_account(club_id: int, platform: str, account_id: str,
                         account_name: str, token: str, expires_in: Optional[int]):
    expires_at = None
    if expires_in:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO club_social_accounts"
                " (club_id, platform, account_id, account_name, token_cipher, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (club_id, platform) DO UPDATE"
                " SET account_id=EXCLUDED.account_id, account_name=EXCLUDED.account_name,"
                "     token_cipher=EXCLUDED.token_cipher, expires_at=EXCLUDED.expires_at,"
                "     updated_at=NOW()",
                (club_id, platform, account_id, account_name, _seal(token), expires_at),
            )


def _load_social_account(club_id: int, platform: str) -> Optional[dict]:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT account_id, account_name, token_cipher, expires_at"
                        " FROM club_social_accounts WHERE club_id=%s AND platform=%s",
                        (club_id, platform))
            row = cur.fetchone()
    if row is None:
        return None
    return {"accountId": row[0], "accountName": row[1],
            "token": _open(row[2]), "expiresAt": row[3]}


class ClubSocialConfigRequest(BaseModel):
    meta_app_id:        Optional[str] = None
    meta_app_secret:    Optional[str] = None   # write-only; never returned
    threads_app_id:     Optional[str] = None
    threads_app_secret: Optional[str] = None   # write-only; never returned


@app.get("/api/clubs/{club_id}/social-config")
def get_club_social_config(club_id: int, user: dict = Depends(require_club_admin_or_above)):
    """Setup state for the club settings screen. No secrets, no tokens."""
    _social_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT settings FROM clubs WHERE id=%s", (club_id,))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="找不到此分會")
            cur.execute("SELECT platform, account_name, expires_at FROM club_social_accounts"
                        " WHERE club_id=%s", (club_id,))
            accounts = cur.fetchall()

    settings = parse_jsonb(row[0])
    connected = {a[0]: {"platform": a[0], "accountName": a[1],
                        "expiresAt": a[2].isoformat() if a[2] else ""} for a in accounts}
    return {
        "metaAppId": settings.get("meta_app_id") or "",
        "metaAppSecretHint": _club_secret_hint(club_id, "meta_app_secret"),
        "serverFallback": bool(META_APP_ID and META_APP_SECRET),
        "threadsAppId": settings.get("threads_app_id") or "",
        "threadsAppSecretHint": _club_secret_hint(club_id, "threads_app_secret"),
        "threadsServerFallback": bool(THREADS_APP_ID and THREADS_APP_SECRET),
        "accounts": [connected.get(p, {"platform": p, "accountName": "", "expiresAt": ""})
                     for p in SOCIAL_ACCOUNT_PLATFORMS],
    }


@app.put("/api/clubs/{club_id}/social-config")
def set_club_social_config(club_id: int, req: ClubSocialConfigRequest,
                           user: dict = Depends(require_club_admin_or_above)):
    _social_scope(user, club_id)
    updates = {}
    if req.meta_app_id is not None:
        updates["meta_app_id"] = req.meta_app_id.strip()
    if req.threads_app_id is not None:
        updates["threads_app_id"] = req.threads_app_id.strip()
    if updates:
        with get_db() as conn:
            with conn.cursor() as cur:
                # Merge into settings rather than replacing: other keys
                # (roles_sheet_url, template fields) live in the same JSONB.
                cur.execute(
                    "UPDATE clubs SET settings = COALESCE(settings, '{}'::jsonb)"
                    " || %s::jsonb WHERE id=%s",
                    (json.dumps(updates), club_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="找不到此分會")
    if req.meta_app_secret:
        _set_club_secret(club_id, "meta_app_secret", req.meta_app_secret.strip())
    if req.threads_app_secret:
        _set_club_secret(club_id, "threads_app_secret", req.threads_app_secret.strip())
    return {"ok": True}


@app.delete("/api/clubs/{club_id}/social-accounts/{platform}")
def disconnect_social_account(club_id: int, platform: str,
                              user: dict = Depends(require_club_admin_or_above)):
    _social_scope(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM club_social_accounts WHERE club_id=%s AND platform=%s",
                        (club_id, platform))
    return {"ok": True}


# ------------------------------------------------------------------ oauth
@app.get("/api/clubs/{club_id}/meta/oauth-url")
def meta_oauth_url(club_id: int, redirect_uri: str = Query(...),
                   provider: str = Query(default="facebook"),
                   user: dict = Depends(require_club_admin_or_above)):
    """
    The URL to send the browser to. `redirect_uri` must match one of the
    App's Valid OAuth Redirect URIs exactly, so the caller supplies it (the
    frontend knows its own origin; the API does not).
    """
    _social_scope(user, club_id)
    app_id, _ = (_threads_app if provider == "threads" else _meta_app)(club_id)
    import urllib.parse

    # `state` carries the club through the round trip so the callback knows
    # which club it is completing, and guards against a stray callback.
    state = f"{club_id}:{uuid.uuid4().hex}"
    if provider == "threads":
        # Threads is a separate authorisation surface from the Facebook Login
        # dialog, with its own host and scopes.
        qs = urllib.parse.urlencode({
            "client_id": app_id, "redirect_uri": redirect_uri,
            "scope": ",".join(THREADS_SCOPES), "response_type": "code", "state": state,
        })
        return {"url": f"https://threads.net/oauth/authorize?{qs}", "state": state}

    qs = urllib.parse.urlencode({
        "client_id": app_id, "redirect_uri": redirect_uri,
        "scope": ",".join(META_SCOPES), "response_type": "code", "state": state,
    })
    return {"url": f"https://www.facebook.com/{META_GRAPH_VERSION}/dialog/oauth?{qs}",
            "state": state}


class MetaConnectRequest(BaseModel):
    code:         str
    redirect_uri: str
    provider:     str = "facebook"


@app.post("/api/clubs/{club_id}/meta/connect")
def meta_connect(club_id: int, req: MetaConnectRequest,
                 user: dict = Depends(require_club_admin_or_above)):
    """
    Finish the OAuth round trip: short-lived code → long-lived token.

    For Facebook this stores nothing yet — it returns the Pages the user
    manages so they can pick one (a person often administers several). Threads
    has no such fan-out, so it connects in one step.
    """
    _social_scope(user, club_id)
    app_id, app_secret = (_threads_app if req.provider == "threads"
                          else _meta_app)(club_id)

    if req.provider == "threads":
        short = _th("oauth/access_token", {
            "client_id": app_id, "client_secret": app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": req.redirect_uri, "code": req.code,
        }, method="POST")
        token = short.get("access_token")
        user_id = str(short.get("user_id") or "")
        if not token:
            raise HTTPException(status_code=502, detail="Threads 沒有回傳 access token")

        # Short-lived tokens last about an hour; exchange for the 60-day one.
        long = _th("access_token", {
            "grant_type": "th_exchange_token",
            "client_secret": app_secret, "access_token": token,
        })
        token = long.get("access_token", token)

        me = _th(f"{user_id}", {"fields": "username", "access_token": token}) if user_id else {}
        _save_social_account(club_id, "threads", user_id,
                             me.get("username", "Threads"), token,
                             long.get("expires_in"))
        return {"connected": ["threads"]}

    short = _fb("oauth/access_token", {
        "client_id": app_id, "client_secret": app_secret,
        "redirect_uri": req.redirect_uri, "code": req.code,
    })
    token = short.get("access_token")
    if not token:
        raise HTTPException(status_code=502, detail="Meta 沒有回傳 access token")

    long = _fb("oauth/access_token", {
        "grant_type": "fb_exchange_token",
        "client_id": app_id, "client_secret": app_secret, "fb_exchange_token": token,
    })
    user_token = long.get("access_token", token)

    # The user token is parked server-side until a Page is chosen. Page tokens
    # are long-lived credentials, so they are fetched at selection time and go
    # straight into the encrypted store — they never travel to the browser.
    _set_club_secret(club_id, "meta_user_token", user_token)

    pages = _fb("me/accounts", {
        "fields": "id,name,instagram_business_account{id,username}",
        "access_token": user_token,
    })
    return {"pages": [
        {
            "id": p.get("id"),
            "name": p.get("name", ""),
            "instagram": (p.get("instagram_business_account") or {}).get("id", ""),
            "instagramName": (p.get("instagram_business_account") or {}).get("username", ""),
        }
        for p in (pages.get("data") or [])
    ]}


class MetaSelectPageRequest(BaseModel):
    page_id: str


@app.post("/api/clubs/{club_id}/meta/select-page")
def meta_select_page(club_id: int, req: MetaSelectPageRequest,
                     user: dict = Depends(require_club_admin_or_above)):
    """
    Commit the chosen Page (and its linked Instagram account, if any).

    Only the Page *id* comes from the browser. The token is fetched here with
    the user token parked during /meta/connect, so a long-lived Page credential
    never leaves the server — and a caller cannot smuggle in a token for a Page
    they do not actually administer.
    """
    _social_scope(user, club_id)
    if not req.page_id:
        raise HTTPException(status_code=400, detail="缺少粉專資訊")

    user_token = _get_club_secret(club_id, "meta_user_token")
    if not user_token:
        raise HTTPException(status_code=400, detail="授權已失效，請重新連接一次")

    page = _fb(req.page_id, {
        "fields": "id,name,access_token,instagram_business_account{id,username}",
        "access_token": user_token,
    })
    page_token = page.get("access_token")
    if not page_token:
        raise HTTPException(status_code=403, detail="你沒有這個粉專的管理權限")

    # Page tokens derived from a long-lived user token do not themselves
    # expire, so no expires_in is recorded here.
    _save_social_account(club_id, "facebook", page["id"], page.get("name", ""),
                         page_token, None)
    connected = ["facebook"]

    ig = page.get("instagram_business_account") or {}
    if ig.get("id"):
        # Instagram publishing is authorised by the *Page* token.
        _save_social_account(club_id, "instagram", ig["id"],
                             ig.get("username") or "Instagram", page_token, None)
        connected.append("instagram")
    return {"connected": connected}


# ------------------------------------------------------------------ publishing
# Three different shapes for "post this":
#   Facebook  — /feed for text, /photos for one image, unpublished photo ids
#               stitched onto /feed for several, /videos for a video. A Page
#               post is a video OR photos, never both.
#   Instagram — always two steps (create a container, then publish it), and it
#               refuses to post without media. Several items means a carousel:
#               a container per child, then a CAROUSEL parent. A lone video is
#               a REELS container, not a VIDEO one.
#   Threads   — same two-step container/publish idea as Instagram, on its own
#               host, but text-only is allowed. Carousels take the same shape
#               as Instagram's.
#
# All three take the file as a URL Meta fetches for itself; none of them accept
# bytes. That is why generated and uploaded files go to R2 first.
#
# Videos add a wait that images do not have: the container is accepted
# immediately but is not publishable until Meta finishes transcoding it.

# The JSONB column is still called `images` although it now holds videos too.
# Renaming it would cost a migration and buy nothing that the per-item `type`
# does not already say; `_media_kind` is the single place that decides.
_VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm")

# How long a publish job may spend waiting for Meta to transcode. This is a
# budget for the WHOLE job, not per platform: three platforms each waiting
# their own full share would run past vercel.json's maxDuration and be killed
# mid-flight, losing the record of what had already gone out. Set below that
# ceiling on purpose, so running out produces our own message instead.
_MEDIA_READY_BUDGET  = 40      # seconds
_MEDIA_POLL_INTERVAL = 3


def _media_kind(item) -> str:
    """'image' or 'video' for one attachment."""
    url = ""
    if isinstance(item, dict):
        if item.get("type") in ("image", "video"):
            return item["type"]          # what the uploader recorded
        url = item.get("url") or ""
    else:
        url = item or ""
    # Rows written before uploads recorded a type, and AI images, have none.
    return "video" if url.split("?", 1)[0].lower().endswith(_VIDEO_EXTS) else "image"


def _media_list(raw) -> list:
    return [{"url": i["url"], "kind": _media_kind(i)}
            for i in (raw or []) if isinstance(i, dict) and i.get("url")]


def _await_ready(read_state, container_id: str, what: str, deadline: float):
    """
    Block until Meta has finished processing a container.

    Called before every publish, and for every carousel child. Nothing Meta
    hands back is publishable the instant it is created — not videos, not
    images, not the CAROUSEL parent — and the errors for acting too early name
    neither the container nor the reason.
    """
    while True:
        state, err = read_state(container_id)
        if state in ("FINISHED", "PUBLISHED"):
            return
        if state in ("ERROR", "EXPIRED"):
            raise HTTPException(status_code=502,
                                detail=f"{what} 影片處理失敗：{err or state}")
        if time.monotonic() >= deadline:
            raise HTTPException(
                status_code=504,
                detail=f"{what} 的影片還在轉檔，等了 {_MEDIA_READY_BUDGET} 秒仍未完成。"
                       "影片較長時這是正常的，稍後重發一次即可——這則並未發布，"
                       "不會變成兩則。")
        time.sleep(_MEDIA_POLL_INTERVAL)


def _ig_state(token: str):
    def read(cid):
        r = _fb(cid, {"fields": "status_code,status", "access_token": token})
        return r.get("status_code") or "", r.get("status") or ""
    return read


def _th_state(token: str):
    def read(cid):
        r = _th(cid, {"fields": "status,error_message", "access_token": token})
        return r.get("status") or "", r.get("error_message") or ""
    return read


def _require_account(club_id: int, platform: str) -> dict:
    account = _load_social_account(club_id, platform)
    if account is None:
        raise HTTPException(status_code=400,
                            detail=f"這個分會還沒有連接 {platform}，請先到分會設定完成授權")
    if account["expiresAt"] and account["expiresAt"] < datetime.now(timezone.utc):
        raise HTTPException(status_code=400,
                            detail=f"{platform} 的授權已過期，請重新連接")
    return account


def _publish_facebook(account: dict, text: str, media: list, deadline: float) -> dict:
    page, token = account["accountId"], account["token"]
    videos = [m["url"] for m in media if m["kind"] == "video"]
    photos = [m["url"] for m in media if m["kind"] == "image"]

    if videos:
        # A Page post is a video or photos, never both, and /videos takes one
        # file. Splitting into two posts changes what gets published, so it is
        # the writer's call — refuse rather than silently drop the rest.
        if len(videos) > 1 or photos:
            raise HTTPException(
                status_code=400,
                detail="Facebook 一則貼文只能放一支影片，且不能同時放圖片，請分成兩則發布")
        # Facebook transcodes after accepting, and the post appears when it is
        # done. Nothing to wait for here, unlike Instagram and Threads.
        res = _fb(f"{page}/videos",
                  {"file_url": videos[0], "description": text, "access_token": token},
                  method="POST")
    elif not photos:
        res = _fb(f"{page}/feed", {"message": text, "access_token": token}, method="POST")
    elif len(photos) == 1:
        res = _fb(f"{page}/photos",
                  {"url": photos[0], "caption": text, "access_token": token}, method="POST")
    else:
        # Upload each photo unpublished, then attach them all to one feed post.
        media_ids = [
            _fb(f"{page}/photos",
                {"url": url, "published": "false", "access_token": token},
                method="POST").get("id")
            for url in photos
        ]
        params = {"message": text, "access_token": token}
        for i, mid in enumerate(m for m in media_ids if m):
            params[f"attached_media[{i}]"] = json.dumps({"media_fbid": mid})
        res = _fb(f"{page}/feed", params, method="POST")

    post_id = res.get("post_id") or res.get("id") or ""
    return {"id": post_id,
            "url": f"https://www.facebook.com/{post_id}" if post_id else ""}


# Carousel sizes the platforms enforce themselves. Checked here so the message
# names the limit instead of relaying a Meta error about `children`.
_IG_CAROUSEL_MAX = 10
_TH_CAROUSEL_MAX = 20


def _publish_instagram(account: dict, text: str, media: list, deadline: float) -> dict:
    ig, token = account["accountId"], account["token"]
    if not media:
        raise HTTPException(status_code=400, detail="Instagram 貼文一定要有圖片或影片")
    if len(media) > _IG_CAROUSEL_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Instagram 輪播最多 {_IG_CAROUSEL_MAX} 個項目")
    wait = _ig_state(token)

    if len(media) == 1:
        one = media[0]
        if one["kind"] == "video":
            # A single video is a Reel. Instagram has no one-video feed post
            # any more — asking for VIDEO here gets it filed as a Reel anyway.
            container = _fb(f"{ig}/media", {
                "media_type": "REELS", "video_url": one["url"],
                "caption": text, "access_token": token}, method="POST")
        else:
            container = _fb(f"{ig}/media", {
                "image_url": one["url"], "caption": text,
                "access_token": token}, method="POST")
    else:
        children = []
        for m in media:
            child = {"is_carousel_item": "true", "access_token": token}
            if m["kind"] == "video":
                child.update({"media_type": "VIDEO", "video_url": m["url"]})
            else:
                child["image_url"] = m["url"]
            cid = _fb(f"{ig}/media", child, method="POST").get("id")
            if not cid:
                raise HTTPException(status_code=502, detail="Instagram 沒有建立輪播項目")
            children.append((cid, m["kind"]))
        # Every child, not only the videos. A freshly created child id is not
        # usable by the parent straight away — see the note in _publish_threads.
        for cid, _kind in children:
            _await_ready(wait, cid, "Instagram", deadline)
        container = _fb(f"{ig}/media", {
            "media_type": "CAROUSEL",
            "children": ",".join(c for c, _ in children),
            "caption": text, "access_token": token,
        }, method="POST")

    creation_id = container.get("id")
    if not creation_id:
        raise HTTPException(status_code=502, detail="Instagram 沒有建立貼文容器")
    _await_ready(wait, creation_id, "Instagram", deadline)

    res = _fb(f"{ig}/media_publish",
              {"creation_id": creation_id, "access_token": token}, method="POST")
    media_id = res.get("id", "")
    permalink = ""
    if media_id:
        # Cosmetic only, and the post is already public — see the same guard
        # in _publish_threads for why this must not raise.
        try:
            permalink = _fb(media_id, {"fields": "permalink",
                                       "access_token": token}).get("permalink", "")
        except HTTPException:
            permalink = ""
    return {"id": media_id, "url": permalink}


def _publish_threads(account: dict, text: str, media: list, deadline: float) -> dict:
    th, token = account["accountId"], account["token"]
    if len(media) > _TH_CAROUSEL_MAX:
        raise HTTPException(status_code=400,
                            detail=f"Threads 輪播最多 {_TH_CAROUSEL_MAX} 個項目")
    wait = _th_state(token)

    def step(label, *args, **kwargs):
        """Publishing is several calls; the error must say which one broke."""
        try:
            return _th(*args, **kwargs)
        except HTTPException as e:
            raise HTTPException(status_code=e.status_code,
                                detail=f"{label}：{e.detail}")

    def item(m, carousel):
        p = {"access_token": token}
        if carousel:
            p["is_carousel_item"] = "true"
        else:
            p["text"] = text
        if m["kind"] == "video":
            p.update({"media_type": "VIDEO", "video_url": m["url"]})
        else:
            p.update({"media_type": "IMAGE", "image_url": m["url"]})
        return p

    if not media:
        container = step("建立貼文容器", f"{th}/threads",
                         {"media_type": "TEXT", "text": text, "access_token": token},
                         method="POST")
    elif len(media) == 1:
        container = step("建立貼文容器", f"{th}/threads",
                         item(media[0], carousel=False), method="POST")
    else:
        children = []
        for m in media:
            cid = step("建立輪播項目", f"{th}/threads",
                       item(m, carousel=True), method="POST").get("id")
            if not cid:
                raise HTTPException(status_code=502, detail="Threads 沒有建立輪播項目")
            children.append((cid, m["kind"]))
        # Every child, not only the videos. An image child is NOT ready the
        # moment it is created — one was observed reporting IN_PROGRESS on the
        # first read and FINISHED on the next — and handing the parent a child
        # that is not yet FINISHED fails as "Invalid parameter [100/4279004]",
        # which names neither the child nor the reason.
        for cid, _kind in children:
            _await_ready(wait, cid, "Threads", deadline)
        container = step("建立輪播容器", f"{th}/threads", {
            "media_type": "CAROUSEL",
            "children": ",".join(c for c, _ in children),
            "text": text, "access_token": token,
        }, method="POST")

    creation_id = container.get("id")
    if not creation_id:
        raise HTTPException(status_code=502, detail="Threads 沒有建立貼文容器")
    # Unconditionally, not just for video. A CAROUSEL parent reports
    # IN_PROGRESS the moment it is created and FINISHED about two seconds
    # later; publishing it in between fails as "The requested resource does
    # not exist [24/4279009]". A text container is ready at once, so the extra
    # read costs one round trip and removes a whole class of this bug.
    _await_ready(wait, creation_id, "Threads", deadline)

    res = step("發布容器", f"{th}/threads_publish",
               {"creation_id": creation_id, "access_token": token}, method="POST")
    post_id = res.get("id", "")
    permalink = ""
    if post_id:
        # Cosmetic: the post is already public by now. Letting a failed
        # permalink lookup raise would report a successful post as failed
        # and invite the user to publish it a second time.
        try:
            permalink = _th(post_id, {"fields": "permalink",
                                      "access_token": token}).get("permalink", "")
        except HTTPException:
            permalink = ""
    return {"id": post_id, "url": permalink}

_PUBLISHERS = {
    "facebook":  _publish_facebook,
    "instagram": _publish_instagram,
    "threads":   _publish_threads,
}


def _run_publish_job(username: str, club_id: Optional[int], params: dict) -> dict:
    """
    Publish one post to the platforms named in `params`.

    Runs as an ai_jobs job because it is several sequential Graph calls per
    platform — the browser polls it exactly like image generation does.
    Per-platform outcomes are collected rather than aborting the whole run:
    Instagram failing is no reason to un-post Facebook.
    """
    post_id   = params.get("post_id")
    platforms = [p for p in (params.get("platforms") or []) if p in _PUBLISHERS]
    if not post_id or not platforms:
        raise HTTPException(status_code=400, detail="沒有指定要發布的貼文或平台")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT club_id, body, variants, images, published, review_state"
                        " FROM social_posts WHERE id=%s", (post_id,))
            row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這則貼文")
    # The human review gate (governed posts). Here rather than in the endpoint
    # so the web page and the MCP publish_post tool are held by the same check.
    _require_approved({"reviewState": row[5] or "none"})

    # The job was authorised against `club_id`, but `post_id` arrived in the
    # job's params and has been trusted by nothing so far. Without this a club
    # admin could aim a job at another club's post and publish it with that
    # club's tokens. `club_id is None` only happens for a system_admin who did
    # not pick a club.
    if club_id is not None and row[0] != club_id:
        raise HTTPException(status_code=403, detail="無權發布其他分會的貼文")

    club     = row[0]
    variants = row[2] or {}
    media    = _media_list(row[3])
    published = dict(row[4] or {})

    # One transcoding budget for the whole job. Per-platform budgets would add
    # up past the function's maxDuration and get the invocation killed, which
    # loses the record of whatever had already gone out.
    deadline = time.monotonic() + _MEDIA_READY_BUDGET

    results = {}
    for platform in platforms:
        variant = variants.get(platform) or {}
        text = (variant.get("text") or row[1] or "").strip()
        try:
            if not text:
                raise HTTPException(status_code=400, detail="文案是空的")
            account = _require_account(club, platform)
            out = _PUBLISHERS[platform](account, text, media, deadline)
            out["at"] = datetime.now(timezone.utc).isoformat()
            results[platform] = {"ok": True, **out}
            published[platform] = out
        except HTTPException as e:
            results[platform] = {"ok": False, "error": str(e.detail)}
        except Exception:
            results[platform] = {"ok": False, "error": "發布失敗，請稍後再試"}

    any_ok = any(r.get("ok") for r in results.values())
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE social_posts SET published=%s::jsonb,"
                " status=CASE WHEN %s THEN 'posted' ELSE status END, updated_at=NOW()"
                " WHERE id=%s",
                (json.dumps(published), any_ok, post_id),
            )
    return {"results": results}


# Registered here rather than at the dict's definition so the whole Meta
# surface stays in one place.
_JOB_KINDS = _JOB_KINDS + ("publish",)
_JOB_RUNNERS["publish"] = _run_publish_job


# ==================================================================
# EMAIL（Email 行銷）
# ==================================================================
# A club's emails to its members and guests, sent from the club's own mailbox
# through Microsoft 365. What an email looks like and the call to Microsoft are
# in api/_mail.py; here are the data, the rules and the queue.
#
# - Every copy is one email_recipients row, created when someone confirms the
#   send. A background thread (_mail_worker) sends them one by one, slower than
#   Microsoft 365's 30 a minute. Only where the process stays up: on Vercel
#   emails can be written but not sent.
# - A copy is claimed in the database before it goes out, and one whose outcome
#   is not known becomes 'unknown' and is never repeated by itself: a missing
#   newsletter is better than two.
# - Sending takes a `confirm` code from the preview of that very email to those
#   very people. Change either and the code no longer fits.
from api import _mail

MAIL_GAP_SECONDS = 2.1              # < 30 messages a minute
MAIL_STALE = "10 minutes"           # a claimed copy nobody reported back on
MAIL_MAX_RECIPIENTS = 1000
_mail_client = _mail.from_env()
_mail_stop = __import__("threading").Event()
_mail_wake = __import__("threading").Event()


def _mail_sender_domain() -> str:
    return os.getenv("MAIL_SENDER_DOMAIN", "").strip().lower().lstrip("@")


def _mail_base() -> str:
    return (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")


def _mail_unavailable() -> str:
    """Why this server cannot send ('' when it can)."""
    if os.getenv("VERCEL"):
        return "這個站台只能編輯信件，請到正式站寄送"
    if _mail_client is None or not _mail_sender_domain():
        return "伺服器還沒有設定 Microsoft 365 寄信，請聯絡系統管理員"
    if not _mail_base():
        return "伺服器還沒有設定 PUBLIC_BASE_URL，無法產生退訂連結"
    return ""


def _mail_bad(fn, *args):
    try:
        return fn(*args)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _email_club(user: dict, club_id: Optional[int]) -> int:
    cid = _social_scope(user, club_id)
    if cid is None:
        raise HTTPException(status_code=400, detail="請先選擇分會")
    return cid


class EmailSettingsRequest(BaseModel):
    sender_email: Optional[str] = None       # system admins only; a club proves its own with a code
    reply_to:     Optional[str] = None
    footer:       Optional[str] = Field(None, max_length=500)


class EmailCreateRequest(BaseModel):
    club_id:   Optional[int] = None
    template:  str = "blank"                 # blank | invite | recap | newsletter
    agenda_id: Optional[int] = None
    post_id:   Optional[int] = None          # start from a social post
    copy_of:   Optional[int] = None          # start from an earlier email


class EmailUpdateRequest(BaseModel):
    subject:   Optional[str] = Field(None, max_length=200)
    preheader: Optional[str] = Field(None, max_length=200)
    agenda_id: Optional[int] = None
    blocks:    Optional[List[Any]] = None
    design:    Optional[Dict[str, Any]] = None
    audience:  Optional[Dict[str, Any]] = None


class EmailRenderRequest(BaseModel):
    club_id:   Optional[int] = None
    subject:   str = ""
    preheader: str = ""
    blocks:    List[Any] = []
    design:    Dict[str, Any] = {}


class EmailTestRequest(BaseModel):
    to: Optional[str] = None


class EmailSendRequest(BaseModel):
    confirm:      str
    scheduled_at: Optional[str] = None       # ISO 8601; no zone = Taipei


class EmailActionRequest(BaseModel):
    action: str                              # pause | resume | stop | retry_failed


class ContactItem(BaseModel):
    email: str
    name:  str = ""
    tags:  Optional[List[str]] = None


class ContactsRequest(BaseModel):
    club_id:  Optional[int] = None
    contacts: List[ContactItem] = Field(min_length=1, max_length=2000)
    source:   str = Field("", max_length=200)
    consent:  bool = False                   # these people agreed to be mailed


# ------------------------------------------------------------------ settings
def _email_settings(cur, club_id: int) -> dict:
    cur.execute("SELECT c.name, c.name_zh, c.logo_url, s.sender_email, s.reply_to, s.footer"
                " FROM clubs c LEFT JOIN club_email_settings s ON s.club_id = c.id WHERE c.id=%s", (club_id,))
    r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="找不到這個分會")
    name = r[1] or r[0]
    return {"clubId": club_id, "clubName": name, "logo": r[2] or "", "senderEmail": r[3] or "",
            "replyTo": r[4] or "", "footer": r[5] or ""}


def _require_sender(cur, club_id: int) -> None:
    """A club without a mailbox of its own does not get to use this feature."""
    if not _email_settings(cur, club_id)["senderEmail"]:
        raise HTTPException(status_code=403, detail="這個分會還沒有設定寄件信箱，設定後才能使用 Email 功能")


def _email_brand(s: dict) -> dict:
    logo = s["logo"] if re.match(r"^https?://", s["logo"]) and _mail.mail_image(s["logo"]) else ""
    return {"name": s["clubName"], "logo": logo, "footer": s["footer"]}


_email_image_sizes: dict = {}   # url -> (size or None, when a failure may be retried)


def _email_image_size(url: str):
    """(width, height) as shown, or None. Remembered, so 100 recipients cost one download."""
    hit = _email_image_sizes.get(url)
    if hit and (hit[0] or hit[1] > time.monotonic()):
        return hit[0]
    size = None
    try:
        import io
        from PIL import Image
        key = _store_key(url)
        with Image.open(io.BytesIO(_store_get(key)[0] if key else _download_image(url))) as img:
            size = img.size[::-1] if img.getexif().get(274, 1) >= 5 else img.size   # 274: turned by the camera
    except Exception as e:
        print(f"[email] cannot read the size of an image: {type(e).__name__}", flush=True)
    if len(_email_image_sizes) > 500:
        _email_image_sizes.clear()
    _email_image_sizes[url] = (size, time.monotonic() + 600)
    return size


@app.get("/api/email-settings")
def get_email_settings(club_id: Optional[int] = Query(None), user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            out = _email_settings(cur, cid)
            cur.execute("SELECT email FROM users WHERE username=%s", (user["username"],))
            out["myEmail"] = (cur.fetchone() or [None])[0] or ""
    return {**out, "senderDomain": _mail_sender_domain(), "unavailable": _mail_unavailable(),
            "canSetSender": user["role"] == "system_admin",
            "canVerifySender": bool(_account_sender() and _mail_sender_domain())}


SENDER_CODE_TRIES = 5
SENDER_CODES_PER_HOUR = 5        # for a club, and for a mailbox


class SenderRequest(BaseModel):
    email: str


class SenderCodeRequest(BaseModel):
    code: str


def _check_sender(email: str) -> None:
    domain = _mail_sender_domain()
    if email and domain and not email.endswith("@" + domain):
        raise HTTPException(status_code=400, detail=f"寄件信箱要是 @{domain} 的地址")
    if email and email == _account_sender():
        raise HTTPException(status_code=400, detail="這是系統用的信箱，不能給分會使用")


def _sender_code_hash(club_id: int, email: str, code: str) -> str:
    # Keyed: six digits alone are quickly guessed from a plain hash.
    return hmac.new(JWT_SECRET.encode(), f"sender:{club_id}:{email}:{code}".encode(), hashlib.sha256).hexdigest()


@app.post("/api/email-settings/sender")
def request_sender_code(req: SenderRequest, club_id: Optional[int] = Query(None),
                        user: dict = Depends(require_club_admin_or_above)):
    """
    A club picks the mailbox it sends from: a code goes there, and entering it
    shows the club reads that mailbox — so it cannot write as another club.
    """
    cid = _email_club(user, club_id)
    if not _account_sender() or not _mail_sender_domain():
        raise HTTPException(status_code=503, detail="目前無法寄驗證碼，請聯絡系統管理員設定寄件信箱")
    email = _normalize_email(req.email)
    if not email:
        raise HTTPException(status_code=400, detail="請輸入信箱")
    _check_sender(email)
    code = f"{secrets.randbelow(10 ** 6):06d}"
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM club_email_settings WHERE sender_email=%s AND club_id<>%s", (email, cid))
            if cur.fetchone():
                raise HTTPException(status_code=400, detail="這個寄件信箱已經給另一個分會使用")
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('email_sender_codes'))")
            cur.execute("DELETE FROM email_sender_codes WHERE created_at < NOW() - INTERVAL '2 days'")
            cur.execute("SELECT COUNT(*) FILTER (WHERE club_id=%s), COUNT(*) FILTER (WHERE email=%s),"
                        " COUNT(*) FILTER (WHERE club_id=%s AND created_at > NOW() - INTERVAL '1 minute')"
                        " FROM email_sender_codes WHERE created_at > NOW() - INTERVAL '1 hour'", (cid, email, cid))
            by_club, by_email, just_now = cur.fetchone()
            if just_now or max(by_club, by_email) >= SENDER_CODES_PER_HOUR:
                raise HTTPException(status_code=429, detail="驗證碼寄得太頻繁，請過幾分鐘再試")
            cur.execute("INSERT INTO email_sender_codes (club_id, email, code_hash) VALUES (%s,%s,%s) RETURNING id",
                        (cid, email, _sender_code_hash(cid, email, code)))
            row_id = cur.fetchone()[0]
            club = _email_settings(cur, cid)["clubName"]
    html_body, text = _mail.account_mail(
        "寄件信箱驗證碼", [f"「{club}」想用這個信箱寄 Email 給會員與來賓。請在「寄件設定」輸入這組驗證碼，15 分鐘內有效。"],
        code, "", "如果不是你們分會申請的，請不要把驗證碼告訴任何人，也不用理會這封信。")
    try:
        _mail_client.send(_account_sender(), _mail.build_mime(
            _account_sender(), "分會管理平台", email, "", "寄件信箱驗證碼", html_body, text))
    except _mail.MailError as e:
        print(f"[sender code] {e.kind}: {e.message}")
        if e.kind != "unknown":
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM email_sender_codes WHERE id=%s", (row_id,))
            raise HTTPException(status_code=502, detail="驗證碼沒有寄出，請稍後再試一次")
    return {"ok": True, "email": email}


@app.post("/api/email-settings/sender/confirm")
def confirm_sender_code(req: SenderCodeRequest, club_id: Optional[int] = Query(None),
                        user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, club_id)
    problem = None
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, email, code_hash, attempts, created_at > NOW() - INTERVAL '15 minutes'"
                            " FROM email_sender_codes WHERE club_id=%s ORDER BY id DESC LIMIT 1 FOR UPDATE", (cid,))
                row = cur.fetchone()
                if not row or not row[4] or row[3] >= SENDER_CODE_TRIES:
                    problem = "驗證碼已失效，請重新寄送"
                elif not hmac.compare_digest(row[2], _sender_code_hash(cid, row[1], req.code.strip())):
                    # Raised after the commit, or the try would not be counted.
                    cur.execute("UPDATE email_sender_codes SET attempts=attempts+1 WHERE id=%s", (row[0],))
                    problem = "驗證碼不正確"
                else:
                    _check_sender(row[1])
                    cur.execute("INSERT INTO club_email_settings (club_id, sender_email) VALUES (%s,%s)"
                                " ON CONFLICT (club_id) DO UPDATE SET sender_email=EXCLUDED.sender_email,"
                                " updated_at=NOW()", (cid, row[1]))
                    cur.execute("UPDATE email_sender_codes SET attempts=%s WHERE id=%s", (SENDER_CODE_TRIES, row[0]))
    except psycopg2.errors.UniqueViolation:
        problem = "這個寄件信箱已經給另一個分會使用"
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return {"ok": True, "senderEmail": row[1]}


@app.put("/api/email-settings")
def update_email_settings(req: EmailSettingsRequest, club_id: Optional[int] = Query(None),
                          user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, club_id)
    sent = req.model_fields_set
    with get_db() as conn:
        with conn.cursor() as cur:
            now = _email_settings(cur, cid)
            sender = now["senderEmail"]
            if "sender_email" in sent and (_normalize_email(req.sender_email) or "") != sender:
                # The app may send as any mailbox it was granted: a club picking
                # its own address could write as another club.
                if user["role"] != "system_admin":
                    raise HTTPException(status_code=403, detail="請在網站的「寄件設定」用驗證碼設定寄件信箱，或請系統管理員設定")
                sender = _normalize_email(req.sender_email) or ""
                _check_sender(sender)
            pick = lambda k, old: (getattr(req, k) or "").strip() if k in sent else old
            reply = (_normalize_email(req.reply_to) or "") if "reply_to" in sent else now["replyTo"]
            try:
                cur.execute(
                    "INSERT INTO club_email_settings (club_id, sender_email, reply_to, footer)"
                    " VALUES (%s,%s,%s,%s) ON CONFLICT (club_id) DO UPDATE SET sender_email=EXCLUDED.sender_email,"
                    " reply_to=EXCLUDED.reply_to, footer=EXCLUDED.footer,"
                    " updated_at=NOW()",
                    (cid, sender, reply, pick("footer", now["footer"])))
            except psycopg2.errors.UniqueViolation:
                raise HTTPException(status_code=400, detail="這個寄件信箱已經給另一個分會使用")
    return {"ok": True}


# ------------------------------------------------------------------ the mailing list
def _clean_tags(tags) -> list:
    out = [re.sub(r"\s+", " ", str(t)).strip()[:30] for t in (tags or [])]
    return list(dict.fromkeys(t for t in out if t))[:20]


@app.get("/api/email-contacts")
def list_email_contacts(club_id: Optional[int] = Query(None), user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT c.id, c.email, c.name, c.tags, c.source, c.consent_at, s.email IS NOT NULL"
                        " FROM email_contacts c LEFT JOIN email_suppressions s"
                        "   ON s.club_id = c.club_id AND s.email = c.email"
                        " WHERE c.club_id=%s ORDER BY c.id DESC", (cid,))
            contacts = [{"id": r[0], "email": r[1], "name": r[2], "tags": r[3] or [], "source": r[4],
                         "consentAt": _iso(r[5]), "unsubscribed": r[6]} for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*), COUNT(u.email), COUNT(s.email) FROM club_memberships m"
                        " JOIN users u USING (username)"
                        " LEFT JOIN email_suppressions s ON s.club_id = m.club_id AND s.email = lower(u.email)"
                        " WHERE m.club_id=%s AND u.status <> 'pending'", (cid,))
            total, with_email, unsubscribed = cur.fetchone()
    return {"contacts": contacts, "tags": sorted({t for c in contacts for t in c["tags"]}),
            "members": {"total": total, "withEmail": with_email, "unsubscribed": unsubscribed}}


@app.post("/api/email-contacts")
def save_email_contacts(req: ContactsRequest, user: dict = Depends(require_club_admin_or_above)):
    """
    Add people, or update those already listed (by address): a name or tags
    left out keep what is stored. Someone who unsubscribed stays unsubscribed.
    """
    cid = _email_club(user, req.club_id)
    if not req.consent:
        raise HTTPException(status_code=400, detail="請先確認這些人同意收到分會的 Email")
    rows, bad = {}, []
    for c in req.contacts:
        try:
            email = _normalize_email(c.email)
        except HTTPException:
            email = None
        if email:
            rows[email] = c
        else:
            bad.append(c.email.strip()[:100] or "（空白）")
    with get_db() as conn:
        with conn.cursor() as cur:
            _require_sender(cur, cid)
            added = 0
            for email, c in rows.items():
                tags = None if c.tags is None else json.dumps(_clean_tags(c.tags), ensure_ascii=False)
                cur.execute(
                    "INSERT INTO email_contacts AS t (club_id, email, name, tags, source, created_by)"
                    " VALUES (%s,%s,%s,COALESCE(%s::jsonb,'[]'::jsonb),%s,%s)"
                    " ON CONFLICT (club_id, email) DO UPDATE SET name=COALESCE(NULLIF(EXCLUDED.name,''), t.name),"
                    " tags=COALESCE(%s::jsonb, t.tags) RETURNING (xmax = 0)",
                    (cid, email, c.name.strip()[:100], tags, req.source.strip(), user["username"], tags))
                added += bool(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM email_suppressions WHERE club_id=%s AND email = ANY(%s)",
                        (cid, list(rows)))
            unsubscribed = cur.fetchone()[0]
    return {"added": added, "updated": len(rows) - added, "invalid": bad, "unsubscribed": unsubscribed}


@app.delete("/api/email-contacts/{contact_id}")
def delete_email_contact(contact_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM email_contacts WHERE id=%s AND (%s OR club_id=%s)",
                        (contact_id, user["role"] == "system_admin", user["club_id"]))
            if not cur.rowcount:
                raise HTTPException(status_code=404, detail="找不到這位聯絡人")
    return {"ok": True}


def _clean_audience(a) -> dict:
    """Who an email is for: members, and/or guests (all, or with any of some tags)."""
    a = a if isinstance(a, dict) else {}
    return {"members": a.get("members") is True, "contacts": a.get("contacts") is True,
            "tags": _clean_tags(a.get("tags") if isinstance(a.get("tags"), list) else [])}


def _email_audience(cur, club_id: int, audience: dict) -> list:
    """[(email, name)], one per address, without anyone who unsubscribed."""
    a, people = _clean_audience(audience), {}
    if a["members"]:
        cur.execute("SELECT lower(u.email), COALESCE(NULLIF(u.name_zh,''), u.name_en, '') FROM club_memberships m"
                    " JOIN users u USING (username) WHERE m.club_id=%s AND u.status <> 'pending'"
                    "   AND u.email IS NOT NULL ORDER BY u.username", (club_id,))
        people.update(cur.fetchall())
    if a["contacts"]:
        cur.execute("SELECT email, name FROM email_contacts WHERE club_id=%s"
                    " AND (%s OR jsonb_exists_any(tags, %s)) ORDER BY id", (club_id, not a["tags"], a["tags"]))
        for email, name in cur.fetchall():
            people.setdefault(email, name)
    cur.execute("SELECT email FROM email_suppressions WHERE club_id=%s", (club_id,))
    for (email,) in cur.fetchall():
        people.pop(email, None)
    return list(people.items())


# ------------------------------------------------------------------ emails
_EMAIL_COLS = ("c.id, c.club_id, c.agenda_id, c.subject, c.preheader, c.blocks, c.design, c.audience, c.status,"
               " c.error, c.scheduled_at, c.started_at, c.finished_at, c.created_by, c.sent_by, c.updated_at")


def _email_row(r) -> dict:
    return {"id": r[0], "clubId": r[1], "agendaId": r[2], "subject": r[3], "preheader": r[4], "blocks": r[5] or [],
            "design": _mail.clean_design(r[6]), "audience": _clean_audience(r[7]), "status": r[8], "error": r[9] or "",
            "scheduledAt": _iso(r[10]), "startedAt": _iso(r[11]), "finishedAt": _iso(r[12]),
            "createdBy": r[13] or "", "sentBy": r[14] or "", "updatedAt": _iso(r[15])}


def _load_email(cur, email_id: int, user: dict, lock: bool = False) -> dict:
    cur.execute(f"SELECT {_EMAIL_COLS} FROM email_campaigns c WHERE c.id=%s" + (" FOR UPDATE" if lock else ""),
                (email_id,))
    r = cur.fetchone()
    if r is None or (user["role"] != "system_admin" and r[1] != user["club_id"]):
        raise HTTPException(status_code=404, detail="找不到這封信")
    return _email_row(r)


def _email_counts(cur, ids: list) -> dict:
    cur.execute("SELECT campaign_id, status, COUNT(*), COUNT(*) FILTER (WHERE clicks <> '{}'::jsonb)"
                " FROM email_recipients WHERE campaign_id = ANY(%s) GROUP BY 1, 2", (ids,))
    out = {i: {"total": 0, "clicked": 0} for i in ids}
    for i, status, n, clicked in cur.fetchall():
        out[i][status] = n
        out[i]["total"] += n
        out[i]["clicked"] += clicked
    return out


@app.get("/api/emails")
def list_emails(club_id: Optional[int] = Query(None), user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_EMAIL_COLS} FROM email_campaigns c WHERE c.club_id=%s ORDER BY c.id DESC LIMIT 200",
                        (cid,))
            rows = [_email_row(r) for r in cur.fetchall()]
            counts = _email_counts(cur, [r["id"] for r in rows])
    return [{**{k: v for k, v in r.items() if k not in ("blocks", "design")}, "counts": counts[r["id"]]}
            for r in rows]


def _meeting_blocks(cur, agenda_id: int, user: dict) -> tuple:
    """(facts, the 例會資訊 block, the 講者 block) of one agenda."""
    f = _meeting_fields(cur, agenda_id, user)
    when = f["date"]
    try:
        d = datetime.strptime(f["date"][:10], "%Y-%m-%d")
        when = f"{d.year}/{d.month}/{d.day}（{'一二三四五六日'[d.weekday()]}）"
    except ValueError:
        pass
    rows = [{"label": label, "value": v} for label, v in (
        ("主題", f["theme"]), ("日期", when), ("時間", f["time"]), ("地點", f["venue"]), ("交通", f["transit"]),
        ("費用", f["fee"])) if v]
    speakers = [{"name": _person(s.get("speaker")), "title": str(s.get("title") or ""),
                 "note": str(s.get("speakerBio") or "")[:500], "photo": ""}
                for s in (f["agenda"].get("speeches") or []) if isinstance(s, dict) and _person(s.get("speaker"))]
    f["when"] = when
    return (f, {"type": "meeting", "title": "例會資訊", "rows": rows},
            {"type": "speakers", "title": "本次講者", "items": speakers[:12]})


@app.get("/api/emails/meeting-blocks")
def email_meeting_blocks(agenda_id: int = Query(...), user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            _, meeting, speakers = _meeting_blocks(cur, agenda_id, user)
    return {"meeting": meeting, "speakers": speakers}


def _email_starter(cur, req: EmailCreateRequest, club_id: int, user: dict) -> dict:
    """subject / blocks / … of a new email."""
    if req.copy_of is not None:
        src = _load_email(cur, req.copy_of, user)
        if src["clubId"] != club_id:
            raise HTTPException(status_code=400, detail="只能複製同一個分會的信")
        return {k: src[k] for k in ("subject", "preheader", "blocks", "design", "audience", "agendaId")}
    if req.template not in ("blank", "invite", "recap", "newsletter"):
        raise HTTPException(status_code=400, detail="沒有這種範本")
    cur.execute("SELECT prefs->>'register_url' FROM club_post_prefs WHERE club_id=%s", (club_id,))
    register = ((cur.fetchone() or [None])[0] or "").strip()
    if not re.match(r"^https?://\S+$", register):
        register = ""
    join = {"type": "button", "label": "我要報名", "url": register}
    hello = {"type": "text", "text": f"{_mail.NAME_TAG} 您好："}
    post, agenda_id = None, req.agenda_id
    if req.post_id is not None:
        post = _social_row(_load_social_post(cur, req.post_id, user))
        if post["clubId"] != club_id:
            raise HTTPException(status_code=400, detail="這則貼文不屬於這個分會")
        _require_approved(post)
        agenda_id = agenda_id or post["agendaId"]
    facts = meeting = speakers = None
    if agenda_id is not None:
        cur.execute("SELECT club_id FROM agendas WHERE id=%s", (agenda_id,))
        if (cur.fetchone() or [None])[0] != club_id:
            raise HTTPException(status_code=400, detail="這場例會不屬於這個分會")
        facts, meeting, speakers = _meeting_blocks(cur, agenda_id, user)
    theme = facts["theme"] if facts else ""
    meeting_part = ([meeting] if meeting and meeting["rows"] else []) + \
                   ([speakers] if speakers and speakers["items"] else [])

    if post:
        body = (post["variants"].get("facebook") or {}).get("text") or post["body"]
        images = [{"type": "image", "url": i["url"], "alt": "", "link": ""} for i in _media_list(post["images"])
                  if i.get("type") != "video" and re.match(r"^https?://", i.get("url") or "")]
        subject = re.sub(r"^(宣傳|回顧)｜", "", post["title"]) or theme
        blocks = [*images[:1], hello, {"type": "text", "text": body[:5000]}, *images[1:],
                  *([meeting] if meeting and post["kind"] == "promo" else []), *([join] if register else [])]
    elif req.template == "invite":
        subject = f"邀請你參加：{theme or '（請填寫例會主題）'}" + (f"｜{facts['when']}" if facts and facts["when"] else "")
        blocks = [{"type": "heading", "text": theme or "（請填寫例會主題）", "level": 1}, hello,
                  {"type": "text", "text": "（請填寫邀請內容：這場有什麼特別的地方、為什麼值得來）"},
                  *(meeting_part or [{"type": "meeting", "title": "例會資訊", "rows": [
                      {"label": x, "value": "（請填寫）"} for x in ("日期", "時間", "地點")]}]), join]
    elif req.template == "recap":
        subject = f"例會回顧：{theme or '（請填寫例會主題）'}"
        blocks = [{"type": "heading", "text": theme or "（請填寫例會主題）", "level": 1}, hello,
                  {"type": "text", "text": "（請填寫這場例會的精彩片段）"}, {"type": "image", "url": "", "alt": "例會合照", "link": ""},
                  *([speakers] if speakers and speakers["items"] else []),
                  {"type": "text", "text": "謝謝每一位參與的夥伴，期待下次再見！"}]
    elif req.template == "newsletter":
        subject = "（請填寫電子報標題）"
        blocks = [{"type": "heading", "text": "（請填寫電子報標題）", "level": 1}, hello,
                  {"type": "text", "text": "（請填寫開場）"}, {"type": "divider"},
                  {"type": "heading", "text": "近期消息", "level": 2}, {"type": "text", "text": "（請填寫消息內容）"},
                  {"type": "divider"}, {"type": "heading", "text": "下一場例會", "level": 2},
                  *(meeting_part or [{"type": "text", "text": "（請填寫下一場例會的時間地點）"}]),
                  *([join] if register else [])]
    else:
        subject, blocks = "", [hello, {"type": "text", "text": ""}]
    return {"subject": subject[:200], "preheader": "", "blocks": blocks, "design": {}, "agendaId": agenda_id,
            "audience": {"members": True}}


@app.post("/api/emails", status_code=201)
def create_email(req: EmailCreateRequest, user: dict = Depends(require_club_admin_or_above)):
    cid = _email_club(user, req.club_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            _require_sender(cur, cid)
            s = _email_starter(cur, req, cid, user)
            cur.execute(
                "INSERT INTO email_campaigns (club_id, agenda_id, subject, preheader, blocks, design, audience, created_by)"
                " VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s) RETURNING id",
                (cid, s["agendaId"], s["subject"], s["preheader"], json.dumps(_mail_bad(_mail.clean_blocks, s["blocks"])),
                 json.dumps(_mail_bad(_mail.clean_design, s["design"])), json.dumps(_clean_audience(s["audience"])),
                 user["username"]))
            return {"id": cur.fetchone()[0]}


@app.post("/api/emails/render")
def render_email(req: EmailRenderRequest, user: dict = Depends(require_club_admin_or_above)):
    """The editor's preview: the same HTML the recipients get."""
    cid = _email_club(user, req.club_id)
    blocks, design = _mail_bad(_mail.clean_blocks, req.blocks), _mail_bad(_mail.clean_design, req.design)
    with get_db() as conn:
        with conn.cursor() as cur:
            brand = _email_brand(_email_settings(cur, cid))
    body, _ = _mail.render(req.subject, req.preheader, blocks, design, brand, name="王小明")
    return {"html": body, "problems": _mail.problems(req.subject, blocks)}


@app.get("/api/emails/{email_id}")
def get_email(email_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            out = _load_email(cur, email_id, user)
            out["counts"] = _email_counts(cur, [email_id])[email_id]
            cur.execute("SELECT r.email, r.name, r.status, r.error, r.sent_at, r.clicks, s.email IS NOT NULL"
                        " FROM email_recipients r LEFT JOIN email_suppressions s ON s.club_id=%s AND s.email=r.email"
                        " WHERE r.campaign_id=%s ORDER BY r.id", (out["clubId"], email_id))
            people = cur.fetchall()
    urls = _mail.links(out["blocks"])
    out["recipients"] = [{"email": p[0], "name": p[1], "status": p[2], "error": p[3] or "", "sentAt": _iso(p[4]),
                          "clicked": bool(p[5]), "unsubscribed": p[6]} for p in people]
    out["links"] = [{"url": u, "people": sum(1 for p in people if str(n) in (p[5] or {}))} for n, u in enumerate(urls)]
    return out


@app.put("/api/emails/{email_id}")
def update_email(email_id: int, req: EmailUpdateRequest, user: dict = Depends(require_club_admin_or_above)):
    """Only the fields that are sent change. Drafts only."""
    sent = {k for k in req.model_fields_set if k == "agenda_id" or getattr(req, k) is not None}
    with get_db() as conn:
        with conn.cursor() as cur:
            now = _load_email(cur, email_id, user, lock=True)
            _require_sender(cur, now["clubId"])
            if now["status"] != "draft":
                raise HTTPException(status_code=409, detail="這封信已經寄出或排程，不能修改。可以複製一份再改")
            if "agenda_id" in sent and req.agenda_id is not None:
                cur.execute("SELECT 1 FROM agendas WHERE id=%s AND club_id=%s", (req.agenda_id, now["clubId"]))
                if not cur.fetchone():
                    raise HTTPException(status_code=400, detail="這場例會不屬於這個分會")
            blocks = _mail_bad(_mail.clean_blocks, req.blocks) if "blocks" in sent else now["blocks"]
            design = _mail_bad(_mail.clean_design, req.design) if "design" in sent else now["design"]
            cur.execute(
                "UPDATE email_campaigns SET subject=%s, preheader=%s, agenda_id=%s, blocks=%s::jsonb, design=%s::jsonb,"
                " audience=%s::jsonb, updated_at=NOW() WHERE id=%s",
                (req.subject.strip() if "subject" in sent else now["subject"],
                 req.preheader.strip() if "preheader" in sent else now["preheader"],
                 req.agenda_id if "agenda_id" in sent else now["agendaId"], json.dumps(blocks), json.dumps(design),
                 json.dumps(_clean_audience(req.audience) if "audience" in sent else now["audience"]), email_id))
    return {"ok": True, "problems": _mail.problems(req.subject if "subject" in sent else now["subject"], blocks)}


@app.delete("/api/emails/{email_id}")
def delete_email(email_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            _load_email(cur, email_id, user, lock=True)
            cur.execute("SELECT 1 FROM email_recipients WHERE campaign_id=%s LIMIT 1", (email_id,))
            if cur.fetchone():
                # Its copies in people's inboxes hold unsubscribe links that need these rows.
                raise HTTPException(status_code=409, detail="已經寄過或排程過的信不能刪除，信裡的退訂連結還要能用")
            cur.execute("DELETE FROM email_campaigns WHERE id=%s", (email_id,))
    return {"ok": True}


# ------------------------------------------------------------------ sending
def _email_message(mail: dict, settings: dict, email: str, name: str, token: str, test: bool = False) -> bytes:
    unsubscribe = f"{_mail_base()}/api/email/u/{token}"
    track = None if test else (lambda n: f"{_mail_base()}/api/email/c/{token}/{n}")
    body, text = _mail.render(mail["subject"], mail["preheader"], mail["blocks"], mail["design"],
                              _email_brand(settings), name, unsubscribe, track, _email_image_size)
    # Always the club's own name: a free one could be another club's.
    return _mail.build_mime(settings["senderEmail"], settings["clubName"], email, name,
                            ("[測試] " if test else "") + _mail.fill_name(mail["subject"], name), body, text,
                            settings["replyTo"], "" if test else unsubscribe)


def _email_preflight(cur, mail: dict) -> dict:
    """Who would get this email, what stands in the way, and the code that confirms exactly that."""
    settings = _email_settings(cur, mail["clubId"])
    people = _email_audience(cur, mail["clubId"], mail["audience"])
    problems = _mail.problems(mail["subject"], mail["blocks"])
    if _mail_unavailable():
        problems.append(_mail_unavailable())
    if not settings["senderEmail"]:
        problems.append("這個分會還沒有設定寄件信箱，請到「寄件設定」設定")
    if not people:
        problems.append("沒有收件人：請選擇對象，並確認他們有填 Email")
    if len(people) > MAIL_MAX_RECIPIENTS:
        problems.append(f"一次最多寄給 {MAIL_MAX_RECIPIENTS} 人")
    size = len(_mail.render(mail["subject"], mail["preheader"], mail["blocks"], mail["design"],
                            _email_brand(settings))[0].encode())
    if size > _mail.MAX_HTML_BYTES:
        problems.append("信件內容太長，Gmail 會截斷，請縮短文字")
    import hashlib
    confirm = hashlib.sha256(json.dumps([mail["id"], mail["subject"], mail["preheader"], mail["blocks"], mail["design"],
                                         settings, sorted(people)], sort_keys=True).encode()).hexdigest()[:16]
    return {"count": len(people), "recipients": [{"email": e, "name": n} for e, n in people],
            "sender": settings["senderEmail"], "senderName": settings["clubName"],
            "minutes": max(1, round(len(people) * MAIL_GAP_SECONDS / 60)), "problems": problems, "confirm": confirm}


@app.get("/api/emails/{email_id}/preflight")
def email_preflight(email_id: int, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            return _email_preflight(cur, _load_email(cur, email_id, user))


@app.post("/api/emails/{email_id}/test")
def send_test_email(email_id: int, req: EmailTestRequest, user: dict = Depends(require_club_admin_or_above)):
    """One copy to the caller, or to a member of the club: not a way to mail strangers."""
    if _mail_unavailable():
        raise HTTPException(status_code=503, detail=_mail_unavailable())
    with get_db() as conn:
        with conn.cursor() as cur:
            mail = _load_email(cur, email_id, user)
            settings = _email_settings(cur, mail["clubId"])
            to = _normalize_email(req.to)
            cur.execute("SELECT lower(u.email), COALESCE(NULLIF(u.name_zh,''), u.name_en, '') FROM users u"
                        " WHERE u.email IS NOT NULL AND CASE WHEN %s::text IS NULL THEN u.username=%s"
                        "   ELSE lower(u.email)=%s AND (u.username=%s OR EXISTS (SELECT 1 FROM club_memberships m"
                        "        WHERE m.username=u.username AND m.club_id=%s)) END",
                        (to, user["username"], to, user["username"], mail["clubId"]))
            person = cur.fetchone()
    if not settings["senderEmail"]:
        raise HTTPException(status_code=400, detail="這個分會還沒有設定寄件信箱，請到「寄件設定」設定")
    if not person:
        raise HTTPException(status_code=400, detail="測試信只能寄給自己或本分會的會員" if to
                            else "你的帳號還沒有填 Email，請先到「會員管理」補上")
    try:
        _mail_client.send(settings["senderEmail"], _email_message(mail, settings, *person, "test", test=True))
    except _mail.MailError as e:
        raise HTTPException(status_code=502, detail=e.message)
    return {"ok": True, "to": person[0]}


def _parse_when(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="排程時間格式不正確，例如 2027-01-15T09:00")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone(timedelta(hours=8)))
    now = datetime.now(timezone.utc)
    if when < now - timedelta(minutes=1):
        raise HTTPException(status_code=400, detail="排程時間已經過了")
    if when > now + timedelta(days=180):
        raise HTTPException(status_code=400, detail="排程最多半年內")
    return when


@app.post("/api/emails/{email_id}/send", status_code=202)
def send_email(email_id: int, req: EmailSendRequest, user: dict = Depends(require_club_admin_or_above)):
    import secrets
    when = _parse_when(req.scheduled_at)
    with get_db() as conn:
        with conn.cursor() as cur:
            mail = _load_email(cur, email_id, user, lock=True)
            if mail["status"] != "draft":
                raise HTTPException(status_code=409, detail="這封信已經寄出或排程了")
            check = _email_preflight(cur, mail)
            if check["problems"]:
                raise HTTPException(status_code=400, detail="還不能寄出：" + "；".join(check["problems"]))
            if not hmac.compare_digest(check["confirm"].encode(), req.confirm.encode()):
                raise HTTPException(status_code=409, detail="信件內容或收件人在確認之後有變動，請重新確認一次")
            psycopg2.extras.execute_values(
                cur, "INSERT INTO email_recipients (campaign_id, email, name, token) VALUES %s",
                [(email_id, p["email"], p["name"][:100], secrets.token_urlsafe(16)) for p in check["recipients"]],
                page_size=500)
            cur.execute("UPDATE email_campaigns SET status='scheduled', scheduled_at=COALESCE(%s, NOW()), sent_by=%s,"
                        " error=NULL, updated_at=NOW() WHERE id=%s", (when, user["username"], email_id))
    _mail_wake.set()
    return {"ok": True, "count": check["count"], "scheduledAt": _iso(when)}


@app.post("/api/emails/{email_id}/action")
def email_action(email_id: int, req: EmailActionRequest, user: dict = Depends(require_club_admin_or_above)):
    with get_db() as conn:
        with conn.cursor() as cur:
            status = _load_email(cur, email_id, user, lock=True)["status"]
            allowed = {"pause": ("sending",), "resume": ("paused",), "stop": ("scheduled", "sending", "paused"),
                       "retry_failed": ("sent", "cancelled")}
            if req.action not in allowed:
                raise HTTPException(status_code=400, detail="沒有這個動作")
            if status not in allowed[req.action]:
                raise HTTPException(status_code=409, detail="這封信目前的狀態不能這樣做，請重新整理")
            if req.action == "stop":
                cur.execute("UPDATE email_recipients SET status='cancelled' WHERE campaign_id=%s AND status='queued'",
                            (email_id,))
            if req.action == "retry_failed":
                cur.execute("UPDATE email_recipients SET status='queued', error=NULL WHERE campaign_id=%s"
                            " AND status='failed'", (email_id,))
                if not cur.rowcount:
                    raise HTTPException(status_code=409, detail="沒有寄送失敗的人")
            new = {"pause": "paused", "stop": "cancelled"}.get(req.action, "sending")
            cur.execute("UPDATE email_campaigns SET status=%s, error=NULL, updated_at=NOW(),"
                        " finished_at=CASE WHEN %s='cancelled' THEN NOW() END WHERE id=%s", (new, new, email_id))
    _mail_wake.set()
    return {"ok": True, "status": new}


def _mail_tick() -> float:
    """Send the next copy, if one is due. Returns how long to wait before the next."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE email_recipients SET status='unknown', error='伺服器在寄送途中重新啟動，不確定有沒有寄出'"
                        f" WHERE status='sending' AND claimed_at < NOW() - INTERVAL '{MAIL_STALE}'")
            cur.execute("UPDATE email_campaigns SET status='sending', started_at=COALESCE(started_at, NOW())"
                        " WHERE status='scheduled' AND scheduled_at <= NOW()")
            cur.execute("UPDATE email_recipients SET status='sending', claimed_at=NOW() WHERE id = ("
                        "  SELECT r.id FROM email_recipients r JOIN email_campaigns c ON c.id = r.campaign_id"
                        "  WHERE c.status='sending' AND r.status='queued' ORDER BY c.started_at, r.id LIMIT 1"
                        "  FOR UPDATE OF r SKIP LOCKED) RETURNING id, campaign_id, email, name, token")
            copy = cur.fetchone()
            if copy is None:
                cur.execute("UPDATE email_campaigns c SET status='sent', finished_at=NOW() WHERE c.status='sending'"
                            " AND NOT EXISTS (SELECT 1 FROM email_recipients r WHERE r.campaign_id=c.id"
                            "                 AND r.status IN ('queued','sending'))")
                return 5
            rid, campaign_id, email, name, token = copy
            cur.execute(f"SELECT {_EMAIL_COLS} FROM email_campaigns c WHERE c.id=%s", (campaign_id,))
            mail = _email_row(cur.fetchone())
            settings = _email_settings(cur, mail["clubId"])
            # Asked again at the last moment: they may have unsubscribed since.
            cur.execute("SELECT 1 FROM email_suppressions WHERE club_id=%s AND email=%s", (mail["clubId"], email))
            if cur.fetchone():
                cur.execute("UPDATE email_recipients SET status='skipped', error='已取消訂閱' WHERE id=%s", (rid,))
                return 0
    status, error, paused, wait = "sent", None, None, MAIL_GAP_SECONDS
    try:
        if not settings["senderEmail"]:
            raise _mail.MailError("config", "這個分會的寄件信箱被移除了")
        _mail_client.send(settings["senderEmail"], _email_message(mail, settings, email, name, token))
    except _mail.MailError as e:
        error = e.message
        status = {"failed": "failed", "unknown": "unknown"}.get(e.kind, "queued")
        paused = error if e.kind == "config" else None
        wait = e.retry_after if e.kind == "retry" else wait
    except Exception as e:
        # Building the message failed: nothing went out.
        print(f"[mail] email {campaign_id}: {type(e).__name__}: {e}")
        status, error = "failed", "這封信無法產生"
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE email_recipients SET status=CASE WHEN %s='queued' AND (SELECT status FROM email_campaigns"
                        "   WHERE id=%s)='cancelled' THEN 'cancelled' ELSE %s END, error=%s,"
                        " sent_at=CASE WHEN %s='sent' THEN NOW() END WHERE id=%s",
                        (status, campaign_id, status, error, status, rid))
            cur.execute("UPDATE email_campaigns SET error=%s,"
                        " status=CASE WHEN %s AND status='sending' THEN 'paused' ELSE status END WHERE id=%s",
                        (error if status == "queued" else None, paused is not None, campaign_id))
    return wait


def _mail_worker():
    while not _mail_stop.is_set():
        _mail_wake.clear()
        try:
            wait = _mail_tick()
        except Exception as e:
            print(f"[mail] {type(e).__name__}: {e}")
            wait = 15
        # Idle: a new send wakes it. Between copies: the gap is the rate limit.
        (_mail_wake if wait == 5 else _mail_stop).wait(wait)


def _mail_start():
    if not _mail_unavailable():
        __import__("threading").Thread(target=_mail_worker, name="mail", daemon=True).start()


# ------------------------------------------------------------------ links in the emails (no login)
def _email_page(title: str, body: str, status: int = 200) -> Response:
    return Response(status_code=status, media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    }, content=f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{{margin:0;background:#efedeb;color:#2d3138;font:16px/1.75 "PingFang TC","Microsoft JhengHei",sans-serif}}
main{{max-width:440px;margin:12vh auto 0;background:#fff;padding:36px 32px;border-top:6px solid #772432}}
h1{{font-size:22px;margin:0 0 12px}}p{{margin:0 0 20px}}
button{{font:inherit;font-weight:bold;padding:10px 22px;border:0;border-radius:6px;background:#772432;color:#fff;cursor:pointer}}
button.quiet{{background:none;color:#772432;text-decoration:underline;padding:0;font-weight:normal}}
button:focus-visible{{outline:3px solid #004165;outline-offset:2px}}</style></head>
<body><main><h1>{title}</h1>{body}</main></body></html>""")


def _email_copy(cur, token: str):
    cur.execute("SELECT r.id, r.email, c.club_id, COALESCE(NULLIF(cl.name_zh,''), cl.name), c.blocks"
                " FROM email_recipients r JOIN email_campaigns c ON c.id = r.campaign_id"
                " JOIN clubs cl ON cl.id = c.club_id WHERE r.token=%s", (token,))
    return cur.fetchone()


_EMAIL_GONE = ("連結無效", "<p>這個連結不正確或已經失效。請直接回信告訴我們。</p>", 404)


@app.get("/api/email/u/{token}")
def unsubscribe_page(token: str):
    """Asks first: mail scanners open every link, and must not unsubscribe anyone."""
    import html
    if token == "test":
        return _email_page("這是測試信", "<p>正式寄出的信，收件人會在這裡取消訂閱。</p>")
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _email_copy(cur, token)
    if not row:
        return _email_page(*_EMAIL_GONE)
    return _email_page("取消訂閱", f"<p>{html.escape(row[1])} 將不再收到「{html.escape(row[3])}」的 Email。</p>"
                                   '<form method="post"><button>確定取消訂閱</button></form>')


@app.post("/api/email/u/{token}")
async def unsubscribe(token: str, request: Request):
    """The button on that page, and the mail app's own unsubscribe button (RFC 8058)."""
    undo = (await request.form()).get("undo") == "1"
    return await run_in_threadpool(_unsubscribe, token, undo)


def _unsubscribe(token: str, undo: bool) -> Response:
    import html
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _email_copy(cur, token)
            if not row:
                return _email_page(*_EMAIL_GONE)
            if undo:
                cur.execute("DELETE FROM email_suppressions WHERE club_id=%s AND email=%s", (row[2], row[1]))
            else:
                cur.execute("INSERT INTO email_suppressions (club_id, email) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                            (row[2], row[1]))
    club = html.escape(row[3])
    if undo:
        return _email_page("已恢復訂閱", f"<p>你會繼續收到「{club}」的 Email。</p>")
    return _email_page("已取消訂閱", f"<p>你不會再收到「{club}」的 Email。</p><form method=\"post\">"
                                     '<button class="quiet" name="undo" value="1">按錯了，恢復訂閱</button></form>')


@app.get("/api/email/c/{token}/{n}")
def email_click(token: str, n: int):
    """A link in an email: count it, then go where that email's link n goes — nowhere else."""
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _email_copy(cur, token)
            urls = _mail.links(row[4] or []) if row else []
            if not 0 <= n < len(urls):
                return _email_page(*_EMAIL_GONE)
            cur.execute("UPDATE email_recipients SET clicks = jsonb_set(clicks, ARRAY[%s],"
                        " to_jsonb(COALESCE((clicks->>%s)::int, 0) + 1)) WHERE id=%s", (str(n), str(n), row[0]))
    return Response(status_code=302, headers={"Location": urls[n], "Cache-Control": "no-store",
                                              "Referrer-Policy": "no-referrer"})


# ==================================================================
# MCP — OAUTH 2.1 RESOURCE SERVER
# ==================================================================
# This app can be driven by an MCP client (Claude and friends), which means it
# has to act as an OAuth 2.1 resource server: tokens come from the
# authorization half below, and every MCP request carries one.
#
# The scopes exist to make one particular thing a user decision rather than a
# line of code: publishing is public and cannot be taken back, so `publish` is
# offered on the consent screen but arrives UNTICKED — a person has to turn it
# on by hand. It is advertised (scopes_supported, the 401 challenge) like the
# others: a scope a client never hears of is one it never asks for, and then
# the consent screen never gets to put the question at all.
#
# A scope never widens what a person may do. It narrows what a token may do on
# their behalf — the role checks (`require_club_admin_or_above`, `_social_scope`)
# still run underneath, unchanged.

# Signed separately from JWT_SECRET on purpose: a login cookie and a
# machine-to-machine token have different lifetimes and blast radii, and
# sharing one key means a leak of either compromises both.
MCP_TOKEN_SECRET = os.getenv("MCP_TOKEN_SECRET", "")
MCP_ACCESS_TTL   = timedelta(hours=1)
MCP_REFRESH_TTL  = timedelta(days=60)
MCP_CODE_TTL     = timedelta(minutes=5)

MCP_SCOPES = {
    "posts:read":    "讀取分會、例會議程與貼文，並匯出議程 PDF／JPG",
    "posts:write":   "建立與修改貼文草稿、加入或移除貼文圖片",
    "agendas:write": "建立與修改議程、安排角色（含從角色試算表帶入）",
    "clubs:write":   "修改分會設定與圖片（名稱、版型、地點、QR code、Word 範本；分會管理員只能改自己的分會），以及管理電子名牌與活動抽人",
    "ai:generate":   "用你的 AI 帳號產生文案與圖片（會消耗你的 API 額度）",
    "email:write":   "查看與編輯 Email 行銷的信件、來賓名單與寄送結果（含 Email 地址），不含寄出",
    "members:write": "查看會員的帳號與 Email，並建立、核准、修改或移除會員",
    "email:send":    "用分會信箱寄出 Email 給會員與來賓（寄出後無法收回）",
    "publish":       "代表分會公開發文到 Facebook／Instagram／Threads，以及核可受控貼文（核可後才能發布）",
}
# Start unticked on the consent screen: what these do reaches other people or
# their accounts. A new tool that does goes under a scope of its own, never an
# old one — clients already authorised would gain it without anyone agreeing.
MCP_SENSITIVE_SCOPES = ("members:write", "email:send", "publish")
# What a client gets when it asks for nothing in particular: none of those.
MCP_DEFAULT_SCOPES = ("posts:read", "posts:write", "agendas:write", "clubs:write",
                      "ai:generate", "email:write")

def _public_origin(request: Request) -> str:
    """
    The origin a client actually reached us on.

    Taken from the forwarded headers rather than hardcoded: the canonical
    resource URI has to match what the client sends in `resource`, and that is
    whatever host they typed — production, a preview deployment, or localhost.

    The forwarded headers are trustworthy on Vercel, which overwrites them.
    Elsewhere PUBLIC_BASE_URL pins it and the headers are not consulted at
    all: on the Docker deployment the /svc proxy reaches us as
    http://api:8001, and the app lives under a sub-path
    (https://host/club-management). MCP_PUBLIC_ORIGIN is an older name for
    the same setting.
    """
    pinned = (os.getenv("PUBLIC_BASE_URL") or os.getenv("MCP_PUBLIC_ORIGIN") or "").rstrip("/")
    if pinned:
        return pinned
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    return f"{proto}://{host}"


def _mcp_resource(request: Request) -> str:
    """The canonical URI of this MCP server (RFC 8707 resource indicator)."""
    return f"{_public_origin(request)}/api/mcp"


def _prm_url(request: Request) -> str:
    return f"{_public_origin(request)}/.well-known/oauth-protected-resource"


def _mcp_secret() -> str:
    if not MCP_TOKEN_SECRET:
        raise HTTPException(
            status_code=503,
            detail="伺服器尚未設定 MCP_TOKEN_SECRET，無法簽發或驗證 MCP token",
        )
    return MCP_TOKEN_SECRET


def _mint_access_token(username: str, client_id: str, scope: str,
                       resource: str, grant: str) -> tuple:
    """
    `grant` is the `grant_id` of the authorization this access token descends
    from. It ties a self-contained JWT back to a row that can be revoked —
    without it, revoking a grant would leave its access tokens working until
    expiry. It stays fixed while the refresh token under it rotates, and it is
    not a credential: knowing it lets nobody mint or refresh anything.
    """
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "aud": resource,          # audience binding — see _verify_access_token
        "iss": resource.rsplit("/api/mcp", 1)[0],
        "client_id": client_id,
        "grant": grant,
        "scope": scope,
        "iat": now,
        "exp": now + MCP_ACCESS_TTL,
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(payload, _mcp_secret(), algorithm=JWT_ALGORITHM)
    return token, int(MCP_ACCESS_TTL.total_seconds())


def _unauthorized(request: Request, scope: str = "", error: str = ""):
    """401 that tells the client where to go, as RFC 6750/9728 require."""
    parts = [f'Bearer resource_metadata="{_prm_url(request)}"']
    if scope:
        parts.append(f'scope="{scope}"')
    if error:
        parts.append(f'error="{error}"')
    return HTTPException(status_code=401, detail="需要授權",
                         headers={"WWW-Authenticate": ", ".join(parts)})


def _verify_access_token(request: Request, token: str) -> dict:
    resource = _mcp_resource(request)
    try:
        claims = jwt.decode(token, _mcp_secret(), algorithms=[JWT_ALGORITHM],
                            audience=resource)
    except jwt.ExpiredSignatureError:
        raise _unauthorized(request, error="invalid_token")
    except jwt.InvalidAudienceError:
        # The token was issued for somebody else's server. Accepting it is the
        # confused-deputy hole the spec calls out, so this is a hard no.
        raise _unauthorized(request, error="invalid_token")
    except jwt.InvalidTokenError:
        raise _unauthorized(request, error="invalid_token")
    return claims


def mcp_caller(request: Request) -> dict:
    """
    Who is calling, and what this token is allowed to do on their behalf.

    Returns the same shape `get_current_user` does, plus `scopes`, so the
    existing role checks can be reused verbatim rather than reimplemented.
    """
    auth = request.headers.get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        raise _unauthorized(request, scope=" ".join(MCP_SCOPES))
    claims = _verify_access_token(request, auth[7:].strip())

    # The grant has to still be live, checked on every call. This is what makes
    # revocation immediate: an access token outlives nothing it came from. A
    # token without a `grant` claim predates this check and is refused, which
    # just sends the client through a refresh.
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.username, u.role, u.club_id, u.status, t.active_club_id"
                " FROM users u JOIN oauth_refresh_tokens t"
                "   ON t.grant_id=%s AND t.username=u.username"
                "  AND t.revoked_at IS NULL"
                "  AND (t.expires_at IS NULL OR t.expires_at > NOW())"
                " WHERE u.username=%s",
                (claims.get("grant") or "", claims.get("sub")))
            row = cur.fetchone()
            ms = _memberships(cur, row[0]) if row else {}
    if not row or row[3] == "pending":
        raise _unauthorized(request, error="invalid_token")
    # The club this grant acts in: the one switch_club picked, if the person
    # still belongs to it, else their primary club — same rule as the web.
    role, club_id = _acting_as(row[1], row[2], ms, row[4])

    return {"username": row[0], "role": role, "club_id": club_id, "memberships": ms,
            "scopes": set((claims.get("scope") or "").split()),
            "client_id": claims.get("client_id", ""),
            "grant": claims.get("grant") or "",
            # Tools that call back into this deployment (export_agenda) need
            # to know where it is; handlers do not otherwise see the request.
            "origin": _public_origin(request)}


def require_scope(caller: dict, scope: str, request: Request):
    """
    403 + a challenge for step-up authorization (RFC 6750 §3.1).

    The challenge names what the token already has *plus* what is missing.
    Clients re-authorize with exactly the scope in the challenge, so naming
    only the missing one would trade the old token for one that can publish
    but no longer read.
    """
    if scope in caller["scopes"]:
        return
    want = [s for s in MCP_SCOPES if s in caller["scopes"] or s == scope]
    raise HTTPException(
        status_code=403,
        detail=f"這個授權沒有包含「{MCP_SCOPES.get(scope, scope)}」",
        headers={"WWW-Authenticate":
                 f'Bearer error="insufficient_scope", scope="{" ".join(want)}", '
                 f'resource_metadata="{_prm_url(request)}"'},
    )


@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/api/mcp")
def protected_resource_metadata(request: Request):
    """
    RFC 9728. The first thing an MCP client fetches, before it has a token —
    so this endpoint must stay unauthenticated, and middleware.js excludes
    /.well-known for that reason.

    `scopes_supported` lists every scope, `publish` included — see the note
    at the top of this section on why hiding it defeated its own purpose.
    """
    origin = _public_origin(request)
    return {
        "resource": f"{origin}/api/mcp",
        "authorization_servers": [origin],
        "scopes_supported": list(MCP_SCOPES),
        "bearer_methods_supported": ["header"],
    }


# ------------------------------------------------------------------ AS: clients
# Client ID Metadata Documents: the client_id *is* an HTTPS URL, and the
# document it points at says who the client is and where it may be redirected.
# Chosen over Dynamic Client Registration because DCR is deprecated in the MCP
# spec and needs a registration table and endpoint this app would then own.

_CIMD_MAX_BYTES = 64 * 1024
_CIMD_TIMEOUT   = 8


def _host_is_internal(host: str) -> bool:
    """
    Whether any address `host` resolves to is one we must not fetch from.

    Checked on the resolved addresses rather than the spelling, so a public
    name pointing at 10.0.0.5 — or a decimal/IPv6 spelling of 127.0.0.1 — is
    caught too. An unresolvable host counts as internal: refusing it costs
    nothing, since the fetch would fail anyway.
    """
    import ipaddress
    import socket
    if not host or host.lower() == "localhost":
        return True
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return True
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return True
    return False


def _fetch_client_metadata(client_id: str) -> dict:
    """
    Resolve a CIMD client_id, or refuse.

    This fetches a URL supplied by whoever started the authorization request,
    which is an SSRF primitive if left open. Hence: https only, a path
    component required, internal addresses refused after DNS resolution,
    redirects not followed (a public URL answering 302 → 169.254.169.254 is
    the classic way round a host check), a byte cap, and a timeout.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    if client_id.startswith(_DCR_PREFIX):
        return _dcr_client_metadata(client_id)

    u = urllib.parse.urlparse(client_id)
    if u.scheme != "https" or not u.netloc or u.path in ("", "/"):
        raise HTTPException(status_code=400,
                            detail="client_id 必須是帶路徑的 https 網址")
    if _host_is_internal(u.hostname or ""):
        raise HTTPException(status_code=400, detail="client_id 指向內部位址")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        # A CIMD document lives at the URL that is its own id (the client_id
        # check below would reject a moved one anyway), so a redirect is never
        # legitimate here — and following one would skip the host check.
        def redirect_request(self, *a, **kw):
            return None

    try:
        # A User-Agent is required in practice: Claude's document sits behind
        # Cloudflare, which answers urllib's default ("Python-urllib/3.x")
        # with a 403 challenge.
        req = urllib.request.Request(client_id, headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; entrepreneur-agenda-mcp/1.0)",
        })
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(req, timeout=_CIMD_TIMEOUT) as res:
            raw = res.read(_CIMD_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=400,
                            detail=f"無法讀取 client_id 的中繼資料（HTTP {e.code}）")
    except Exception:
        raise HTTPException(status_code=400, detail="無法讀取 client_id 的中繼資料（連線失敗）")
    if len(raw) > _CIMD_MAX_BYTES:
        raise HTTPException(status_code=400, detail="client_id 的中繼資料過大")

    try:
        meta = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="client_id 的中繼資料不是有效的 JSON")

    # The document must claim the exact URL it was fetched from, or anyone
    # could host a document impersonating another client.
    if meta.get("client_id") != client_id:
        raise HTTPException(status_code=400, detail="中繼資料裡的 client_id 與網址不符")
    if not isinstance(meta.get("redirect_uris"), list) or not meta["redirect_uris"]:
        raise HTTPException(status_code=400, detail="中繼資料缺少 redirect_uris")
    if not meta.get("client_name"):
        raise HTTPException(status_code=400, detail="中繼資料缺少 client_name")
    return meta


# Dynamic Client Registration (RFC 7591), for clients that predate CIMD —
# Claude Desktop's connectors among them. The current MCP revision deprecates
# DCR, but a server that refuses it simply cannot be added by those clients.
#
# Stateless: the client_id *is* the registration — the redirect URIs and name,
# signed with MCP_TOKEN_SECRET. Nothing to store, nothing to clean up, and a
# client_id cannot be edited to add a redirect URI without breaking the
# signature. The cost is that a registration cannot be deleted, which matters
# little for public clients: what can be revoked is a user's grant.
#
# Anyone may register (that is what DCR is), with any name. The consent screen
# therefore shows where the code will be sent, not just the self-chosen name.

_DCR_PREFIX = "dcr:"


def _host_of(url: str) -> str:
    import urllib.parse
    try:
        return urllib.parse.urlparse(url).netloc or url
    except Exception:
        return url


def _client_host(client_id: str) -> str:
    """Something a person can recognise: the CIMD URL's host, or for a DCR
    client (whose id is a long signed blob) the host it redirects to."""
    if client_id.startswith(_DCR_PREFIX):
        try:
            uris = _dcr_client_metadata(client_id)["redirect_uris"]
            return _host_of(uris[0]) if uris else "MCP 客戶端"
        except HTTPException:
            return "MCP 客戶端"
    return _host_of(client_id)


def _redirect_registered(uri: str, registered: list) -> bool:
    """
    Whether `uri` is one of the client's redirect URIs.

    Exact match, except that a loopback http URI matches regardless of port
    (RFC 8252 §7.3). A desktop or CLI client opens whatever port is free at
    login time, so the port it registered with is rarely the one it is
    listening on now — Codex's login fails without this. The loopback names
    are also treated as one: clients register "localhost" and then listen on
    127.0.0.1 (or the reverse), and either way the code never leaves the
    machine the person is sitting at.
    """
    import urllib.parse
    if uri in registered:
        return True
    u = urllib.parse.urlparse(uri)
    if u.scheme != "http" or u.hostname not in ("localhost", "127.0.0.1", "::1"):
        return False
    for r in registered:
        v = urllib.parse.urlparse(r) if isinstance(r, str) else None
        if (v and v.scheme == "http"
                and v.hostname in ("localhost", "127.0.0.1", "::1")
                and v.path == u.path and v.query == u.query):
            return True
    return False


def _dcr_redirect_ok(uri: str) -> bool:
    import urllib.parse
    if not isinstance(uri, str) or len(uri) > 2000 or "#" in uri:
        return False
    u = urllib.parse.urlparse(uri)
    if u.scheme == "https" and u.netloc:
        return True
    # Native clients (CLIs, desktop apps) receive the code on a loopback port.
    return u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")


def _dcr_client_metadata(client_id: str) -> dict:
    try:
        meta = jwt.decode(client_id[len(_DCR_PREFIX):], _mcp_secret(),
                          algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=400, detail="client_id 無效")
    if meta.get("typ") != "dcr":
        raise HTTPException(status_code=400, detail="client_id 無效")
    return {"client_id": client_id, "client_name": meta.get("client_name") or "MCP 客戶端",
            "redirect_uris": meta.get("redirect_uris") or [],
            "client_uri": meta.get("client_uri") or ""}


@app.post("/api/oauth/register")
async def oauth_register(request: Request):
    def err(code, desc):
        return Response(content=json.dumps({"error": code, "error_description": desc},
                                           ensure_ascii=False),
                        status_code=400, media_type="application/json")
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        return err("invalid_client_metadata", "請求內容不是有效的 JSON")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10:
        return err("invalid_redirect_uri", "需要 1 到 10 個 redirect_uris")
    if not all(_dcr_redirect_ok(u) for u in uris):
        return err("invalid_redirect_uri", "redirect_uri 必須是 https，或 localhost 的 http")
    name = str(body.get("client_name") or "")[:200]
    client_uri = str(body.get("client_uri") or "")[:500]

    now = int(time.time())
    token = jwt.encode({"typ": "dcr", "redirect_uris": uris, "client_name": name,
                        "client_uri": client_uri, "iat": now},
                       _mcp_secret(), algorithm=JWT_ALGORITHM)
    out = {
        "client_id": _DCR_PREFIX + token,
        "client_id_issued_at": now,
        "redirect_uris": uris,
        "client_name": name,
        # Public client: PKCE is the proof, there is no secret to issue.
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if client_uri:
        out["client_uri"] = client_uri
    return Response(content=json.dumps(out, ensure_ascii=False), status_code=201,
                    media_type="application/json", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ AS: discovery
@app.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata(request: Request):
    """RFC 8414. Unauthenticated, like the protected-resource document."""
    origin = _public_origin(request)
    return {
        "issuer": origin,
        "authorization_endpoint": f"{origin}/oauth/authorize",
        "token_endpoint": f"{origin}/api/oauth/token",
        "revocation_endpoint": f"{origin}/api/oauth/revoke",
        "registration_endpoint": f"{origin}/api/oauth/register",
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(MCP_SCOPES),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        # OAuth 2.1: PKCE is required, and plain is not a method we accept.
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        # Not advertised: some clients host their CIMD document behind bot
        # protection that answers our server's fetch with 403 (ChatGPT was
        # reported failing this way), and the failure cannot be fixed from
        # here. Without the flag clients fall back to DCR above, which needs no
        # fetch. A client that sends a URL client_id anyway is still served.
        "client_id_metadata_document_supported": False,
        "authorization_response_iss_parameter_supported": True,
    }


# ------------------------------------------------------------------ AS: authorize
def _check_authorize(request: Request, client_id: str, redirect_uri: str,
                     code_challenge: str, code_challenge_method: str,
                     resource: str, scope: str) -> tuple:
    """Returns (client metadata, granted scopes, canonical resource)."""
    if code_challenge_method != "S256" or not code_challenge:
        raise HTTPException(status_code=400, detail="需要 PKCE（S256）")
    # RFC 8707: the token must be minted for the server the client named, and
    # that has to be this one. A client that names none (several OAuth
    # libraries predate resource indicators) gets this one — the only resource
    # this server issues tokens for, so there is nothing to confuse it with.
    resource = resource or _mcp_resource(request)
    if resource.rstrip("/") != _mcp_resource(request):
        raise HTTPException(status_code=400, detail="resource 與本伺服器不符")
    resource = _mcp_resource(request)

    meta = _fetch_client_metadata(client_id)
    if not _redirect_registered(redirect_uri, meta["redirect_uris"]):
        # Both values are the client's own, public by nature, and the only way
        # to tell which side has it wrong.
        raise HTTPException(
            status_code=400,
            detail=f"redirect_uri 不在這個 client 的允許清單中（收到 {redirect_uri}，"
                   f"允許 {'、'.join(map(str, meta['redirect_uris'][:5]))}）")

    asked = (scope or "").split()
    wanted = [x for x in asked if x in MCP_SCOPES]
    # Generic OIDC-flavoured scopes some clients add by habit. Not ours, but
    # not a reason to fail either; anything else unrecognised is.
    harmless = {"openid", "profile", "email", "offline_access"}
    if asked and not wanted and any(x not in harmless for x in asked):
        raise HTTPException(status_code=400,
                            detail="請求的 scope 都不是本伺服器提供的："
                                   + " ".join(asked))
    return meta, (wanted or list(MCP_DEFAULT_SCOPES)), resource


class AuthorizeRequest(BaseModel):
    client_id:             str
    redirect_uri:          str
    code_challenge:        str
    code_challenge_method: str = "S256"
    resource:              str = ""
    scope:                 str = ""
    state:                 str = ""


@app.get("/api/oauth/authorize-info")
def authorize_info(request: Request,
                   client_id: str = Query(...), redirect_uri: str = Query(...),
                   code_challenge: str = Query(...), resource: str = Query(default=""),
                   code_challenge_method: str = Query(default="S256"),
                   scope: str = Query(default=""),
                   user: dict = Depends(get_current_user)):
    """What the consent screen needs to show. Validates before anything is drawn."""
    meta, wanted, _ = _check_authorize(request, client_id, redirect_uri, code_challenge,
                                       code_challenge_method, resource, scope)
    return {
        "clientName": meta["client_name"],
        "clientUri":  meta.get("client_uri", ""),
        # Where the code goes. The name is whatever the client says it is (with
        # DCR, anyone can register as "Claude"); the redirect host is not.
        "redirectHost": _host_of(redirect_uri),
        "username":   user["username"],
        "role":       user["role"],
        "scopes":     [{"key": k, "label": MCP_SCOPES[k],
                        "sensitive": k in MCP_SENSITIVE_SCOPES} for k in wanted],
    }


@app.post("/api/oauth/authorize")
def authorize_grant(request: Request, req: AuthorizeRequest,
                    user: dict = Depends(get_current_user)):
    """
    The user pressed Allow. Mint a code and hand back where to send them.

    Only the hash is stored, and the redirect is returned rather than issued
    as a 302 so the consent page can navigate itself.
    """
    meta, wanted, resource = _check_authorize(
        request, req.client_id, req.redirect_uri, req.code_challenge,
        req.code_challenge_method, req.resource, req.scope)
    import hashlib
    import urllib.parse
    code = uuid.uuid4().hex + uuid.uuid4().hex
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO oauth_codes (code_hash, client_id, client_name, username,"
                " redirect_uri, code_challenge, resource, scope, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (code_hash, req.client_id, str(meta["client_name"])[:200],
                 user["username"], req.redirect_uri,
                 req.code_challenge, resource, " ".join(wanted),
                 datetime.now(timezone.utc) + MCP_CODE_TTL),
            )
    params = {"code": code, "iss": _public_origin(request)}
    if req.state:
        params["state"] = req.state
    sep = "&" if "?" in req.redirect_uri else "?"
    return {"redirect": f"{req.redirect_uri}{sep}{urllib.parse.urlencode(params)}"}


# ------------------------------------------------------------------ AS: token
def _token_error(code: str, desc: str):
    # OAuth error bodies are a defined shape; FastAPI's {"detail": ...} is not
    # one a client will understand.
    return Response(content=json.dumps({"error": code, "error_description": desc}),
                    status_code=400, media_type="application/json")


def _issue_refresh(username: str, client_id: str, client_name: str, scope: str,
                   resource: str) -> tuple:
    """
    Start a grant. Returns (refresh_token, grant_id).

    The grant_id is fixed for the grant's life; the refresh token under it is
    replaced on every use (see the refresh branch of oauth_token).
    """
    import hashlib
    token = uuid.uuid4().hex + uuid.uuid4().hex
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    grant_id = uuid.uuid4().hex
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO oauth_refresh_tokens (token_hash, grant_id, client_id,"
                " client_name, username, scope, resource, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (token_hash, grant_id, client_id, client_name, username,
                 scope, resource, datetime.now(timezone.utc) + MCP_REFRESH_TTL),
            )
    return token, grant_id


@app.post("/api/oauth/token")
async def oauth_token(request: Request):
    """
    Code → token, and refresh → token.

    Reads form-encoded input because that is what OAuth clients send; this is
    the one endpoint in the app that is not JSON.
    """
    import hashlib
    import base64
    form = await request.form()
    grant = form.get("grant_type")

    if grant == "authorization_code":
        code = form.get("code") or ""
        verifier = form.get("code_verifier") or ""
        client_id = form.get("client_id") or ""
        redirect_uri = form.get("redirect_uri") or ""
        if not (code and verifier and client_id):
            return _token_error("invalid_request", "缺少必要參數")

        # Deleting and returning in one statement is what makes a code
        # single-use: a replay finds nothing, even if it arrives concurrently.
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM oauth_codes WHERE code_hash=%s"
                    " RETURNING client_id, username, redirect_uri, code_challenge,"
                    " resource, scope, expires_at, client_name",
                    (hashlib.sha256(code.encode()).hexdigest(),),
                )
                row = cur.fetchone()
        if row is None:
            return _token_error("invalid_grant", "授權碼無效或已使用")
        if row[6] < datetime.now(timezone.utc):
            return _token_error("invalid_grant", "授權碼已過期")
        if not hmac.compare_digest(row[0], client_id):
            return _token_error("invalid_grant", "client_id 與授權碼不符")
        if not hmac.compare_digest(row[2], redirect_uri):
            return _token_error("invalid_grant", "redirect_uri 與授權碼不符")

        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        if not hmac.compare_digest(expected, row[3]):
            return _token_error("invalid_grant", "PKCE 驗證失敗")

        username, resource, scope, client_name = row[1], row[4], row[5], row[7]
        grant_id = refresh = None   # minted below, after the account check

    elif grant == "refresh_token":
        rt = form.get("refresh_token") or ""
        client_id = form.get("client_id") or ""
        old_hash = hashlib.sha256(rt.encode()).hexdigest()
        # Rotation (OAuth 2.1 §4.3.1, required for public clients): the token
        # presented is retired and a new one takes its place. Done as a single
        # UPDATE on the old hash so two concurrent uses cannot both succeed.
        # The expiry slides with it — a grant in regular use stays alive; one
        # left idle for MCP_REFRESH_TTL does not.
        refresh = uuid.uuid4().hex + uuid.uuid4().hex
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE oauth_refresh_tokens SET token_hash=%s, prev_token_hash=%s,"
                    " last_used_at=NOW(), expires_at=%s"
                    " WHERE token_hash=%s AND revoked_at IS NULL"
                    " AND (expires_at IS NULL OR expires_at > NOW())"
                    " AND (%s='' OR client_id=%s)"
                    " RETURNING grant_id, client_id, username, scope, resource",
                    (hashlib.sha256(refresh.encode()).hexdigest(), old_hash,
                     datetime.now(timezone.utc) + MCP_REFRESH_TTL,
                     old_hash, client_id, client_id),
                )
                row = cur.fetchone()
                if row is None:
                    # A token that was already rotated away, presented again:
                    # someone besides the client holds it. Which copy is the
                    # thief's cannot be told, so the whole grant goes.
                    cur.execute(
                        "UPDATE oauth_refresh_tokens SET revoked_at=NOW()"
                        " WHERE prev_token_hash=%s AND revoked_at IS NULL", (old_hash,))
        if row is None:
            return _token_error("invalid_grant", "refresh token 無效、已過期或已撤銷")
        grant_id, client_id, username, scope, resource = row
    else:
        return _token_error("unsupported_grant_type", "只支援 authorization_code 與 refresh_token")

    # The account may have been suspended or deleted since the grant.
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM users WHERE username=%s", (username,))
            u = cur.fetchone()
    if not u or u[0] == "pending":
        return _token_error("invalid_grant", "帳號已停用")

    if grant == "authorization_code":
        refresh, grant_id = _issue_refresh(username, client_id, client_name,
                                           scope, resource)
    access, ttl = _mint_access_token(username, client_id, scope, resource, grant_id)
    body = {"access_token": access, "token_type": "Bearer",
            "expires_in": ttl, "scope": scope}
    if refresh:
        body["refresh_token"] = refresh
    return Response(content=json.dumps(body), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ AS: revocation
def _revoke_grant(grant_id: str, username: Optional[str] = None) -> bool:
    """Mark one grant revoked. Returns whether a live grant was found."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at=NOW()"
                " WHERE grant_id=%s AND revoked_at IS NULL"
                " AND (%s::text IS NULL OR username=%s)",
                (grant_id, username, username))
            return cur.rowcount > 0


@app.post("/api/oauth/revoke")
async def oauth_revoke(request: Request):
    """
    RFC 7009, for a client signing itself out.

    Takes either token. A refresh token is looked up by hash; an access token
    is decoded and its `grant` claim followed — revoking the grant either way,
    since an access token on its own cannot be revoked (it is a JWT).

    Always 200, whether or not anything matched: the spec says so, and a
    different answer would let a caller probe which tokens exist.
    """
    import hashlib
    form = await request.form()
    token = form.get("token") or ""
    client_id = form.get("client_id") or ""

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT client_id, grant_id FROM oauth_refresh_tokens"
                        " WHERE token_hash=%s",
                        (hashlib.sha256(token.encode()).hexdigest(),))
            row = cur.fetchone()
    grant_id = row[1] if row else ""
    if row is None:
        try:
            claims = jwt.decode(token, _mcp_secret(), algorithms=[JWT_ALGORITHM],
                                audience=_mcp_resource(request))
            grant_id = claims.get("grant") or ""
            row = (claims.get("client_id", ""),)
        except jwt.InvalidTokenError:
            row = None

    # A public client authenticates only by naming itself; when it does, it may
    # only revoke its own tokens.
    if row is not None and (not client_id or hmac.compare_digest(row[0], client_id)):
        _revoke_grant(grant_id)
    return Response(status_code=200, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ AS: my grants
# The user-facing half of revocation: "which apps can act as me, and cut one
# off". Scoped to the caller's own grants only — an officer who leaves is cut
# off by deleting or suspending the account, which already kills every grant
# (FK cascade / the status check in mcp_caller).

@app.get("/api/me/oauth-grants")
def list_my_grants(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT grant_id, client_id, client_name, scope, created_at,"
                " last_used_at, expires_at FROM oauth_refresh_tokens"
                " WHERE username=%s AND revoked_at IS NULL"
                " AND (expires_at IS NULL OR expires_at > NOW())"
                " ORDER BY created_at DESC",
                (user["username"],))
            rows = cur.fetchall()
    iso = lambda d: d.isoformat() if d else None
    return [{
        "id": r[0],
        "clientId": r[1],
        "clientHost": _client_host(r[1]),
        "clientName": r[2] or "",
        "scopes": [{"key": s, "label": MCP_SCOPES.get(s, s),
                    "sensitive": s in MCP_SENSITIVE_SCOPES} for s in (r[3] or "").split()],
        "createdAt": iso(r[4]),
        "lastUsedAt": iso(r[5]),
        "expiresAt": iso(r[6]),
    } for r in rows]


@app.delete("/api/me/oauth-grants/{grant_id}")
def revoke_my_grant(grant_id: str, user: dict = Depends(get_current_user)):
    if not _revoke_grant(grant_id, user["username"]):
        raise HTTPException(status_code=404, detail="找不到這個授權，可能已經撤銷或過期")
    return {"ok": True}


@app.delete("/api/me/oauth-grants")
def revoke_all_my_grants(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE oauth_refresh_tokens SET revoked_at=NOW()"
                        " WHERE username=%s AND revoked_at IS NULL",
                        (user["username"],))
            n = cur.rowcount
    return {"ok": True, "revoked": n}


# ==================================================================
# MCP — THE ENDPOINT AND ITS TOOLS
# ==================================================================
# Streamable HTTP, in its current shape: one POST endpoint, no sessions, no
# initialize handshake. Every request carries its own protocol version and
# capabilities in `_meta`, so nothing is remembered between calls — which is
# exactly what a serverless function can offer.
#
# Tools are thin wrappers over the same helpers the web UI uses. That is the
# whole safety argument: there is no second code path with its own idea of who
# may do what. `_social_scope` and the role checks run underneath every tool,
# and the OAuth scope only ever narrows what the token may ask for.

MCP_PROTOCOL_VERSIONS = ("2026-07-28",)
# Earlier revisions, still spoken by shipping clients (Claude Desktop among
# them): an `initialize` handshake, then the version in the
# MCP-Protocol-Version header. Served statelessly — no Mcp-Session-Id is ever
# issued, which those revisions allow — so the same serverless shape works.
MCP_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MCP_SERVER_INFO = {"name": "entrepreneur-agenda", "version": "1.0.0"}


def _rpc_error(req_id, code, message, status=200, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    body = {"jsonrpc": "2.0", "error": err}
    if req_id is not None:
        body["id"] = req_id
    return Response(content=json.dumps(body, ensure_ascii=False),
                    status_code=status, media_type="application/json")


def _rpc_ok(req_id, result, legacy: bool = False):
    if not legacy:
        result = {"resultType": "complete", **result}
        result.setdefault("_meta", {})["io.modelcontextprotocol/serverInfo"] = MCP_SERVER_INFO
    return Response(
        content=json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result},
                           ensure_ascii=False),
        media_type="application/json")


def _tool_text(text: str, structured=None, is_error: bool = False) -> dict:
    """
    A tool result.

    Failures a model can act on come back here with isError, not as JSON-RPC
    errors: the spec reserves protocol errors for malformed requests, and a
    model cannot correct itself from one.
    """
    out = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if structured is not None:
        out["structuredContent"] = structured
    return out


# ------------------------------------------------------------------ tool bodies
def _officer_only(caller: dict):
    if caller["role"] not in ("system_admin", "club_admin"):
        raise HTTPException(status_code=403, detail="需要分會管理員以上權限")


def _club_label(name, name_zh, name_en):
    """Every name a person might call the club by, so a model can match any."""
    names = [n for n in (name_zh, name, name_en) if n]
    return " / ".join(dict.fromkeys(names)) or "（未命名）"


def _club_labels(cur) -> dict:
    cur.execute("SELECT id, name, name_zh, name_en FROM clubs")
    return {r[0]: _club_label(r[1], r[2], r[3]) for r in cur.fetchall()}


def _tool_list_clubs(caller, args):
    # A system admin sees every club; anyone else the clubs they belong to,
    # with their role in each and which one this grant is acting in.
    with get_db() as conn:
        with conn.cursor() as cur:
            labels = _club_labels(cur)
    ms = caller.get("memberships") or {}
    if caller["role"] != "system_admin":
        labels = {k: v for k, v in labels.items() if k in ms}
    items = [{"clubId": k, "name": labels[k],
              **({"role": ms[k], "current": k == caller["club_id"]}
                 if caller["role"] != "system_admin" else {})}
             for k in sorted(labels, key=lambda k: labels[k].lower())]
    lines = [f"club_id={i['clubId']} · {i['name']}"
             + (f"｜{_ROLE_NAMES.get(i['role'], i['role'])}" if "role" in i else "")
             + ("（目前操作中）" if i.get("current") else "")
             for i in items] or ["（沒有分會）"]
    if caller["role"] == "system_admin":
        lines.append("\n你是系統管理員：其他工具不帶 club_id 時會混合所有分會，"
                     "請帶上要操作的分會的 club_id。")
    elif len(items) > 1:
        lines.append("\n你屬於多個分會，一次操作一個；要換分會請用 switch_club。")
    return _tool_text("\n".join(lines), {"clubs": items})


def _tool_switch_club(caller, args):
    """
    The web's club switcher, for an MCP grant: which of the caller's clubs
    this grant acts in from now on, and so the role it acts with.
    """
    cid = int(args["club_id"])
    if caller["role"] == "system_admin":
        return _tool_text("系統管理員可以在各工具直接帶 club_id 操作任何分會，不需要切換。",
                          is_error=True)
    ms = caller.get("memberships") or {}
    with get_db() as conn:
        with conn.cursor() as cur:
            labels = _club_labels(cur)
            if cid not in ms:
                mine = "、".join(f"{labels.get(k, k)}（club_id={k}）" for k in ms) or "沒有"
                return _tool_text(f"你不是這個分會的會員。你所屬的分會：{mine}", is_error=True)
            cur.execute("UPDATE oauth_refresh_tokens SET active_club_id=%s WHERE grant_id=%s",
                        (cid, caller.get("grant") or ""))
    return _tool_text(f"已切換到「{labels.get(cid, cid)}」，你在這個分會的角色是"
                      f"{_ROLE_NAMES.get(ms[cid], ms[cid])}。之後的操作都會在這個分會進行。",
                      {"clubId": cid, "role": ms[cid]})


def _tool_list_meetings(caller, args):
    cid = _social_scope(caller, args.get("club_id"))
    limit = min(int(args.get("limit") or 10), 50)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, data->>'meetingDate', data->>'meetingNo',"
                " data->>'meetingTheme', club_id FROM agendas"
                " WHERE (%s::int IS NULL OR club_id=%s)"
                " ORDER BY data->>'meetingDate' DESC NULLS LAST LIMIT %s",
                (cid, cid, limit))
            rows = cur.fetchall()
            labels = _club_labels(cur)
    # The club rides on every row: for a system admin with no club_id this
    # list spans clubs, and unlabelled it reads as if it were all one club.
    items = [{"agendaId": r[0], "date": r[1] or "", "meetingNo": r[2] or "",
              "theme": r[3] or "", "clubId": r[4], "club": labels.get(r[4], "")}
             for r in rows]
    lines = [f"{i['date']} 第{i['meetingNo']}次 · {i['theme']}"
             f"（agendaId={i['agendaId']}，{i['club']}，club_id={i['clubId']}）"
             for i in items] or ["（沒有例會）"]
    return _tool_text("\n".join(lines), {"meetings": items})


def _tool_get_meeting(caller, args):
    with get_db() as conn:
        with conn.cursor() as cur:
            f = _meeting_fields(cur, int(args["agenda_id"]), caller)
    f.pop("agenda", None)
    missing = [lb for k, lb in _KIND_REQUIRED["promo"] if not f.get(k)]
    text = "\n".join(f"{k}: {v}" for k, v in f.items() if v)
    if missing:
        text += "\n\n⚠️ 作為例會宣傳還缺：" + "、".join(missing)
    return _tool_text(text, {**f, "missingForPromo": missing})


def _tool_list_posts(caller, args):
    cid = _social_scope(caller, args.get("club_id"))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_SOCIAL_COLS} FROM social_posts"
                        " WHERE (%s::int IS NULL OR club_id=%s)"
                        " ORDER BY created_at DESC LIMIT 50", (cid, cid))
            rows = [_social_row(r) for r in cur.fetchall()]
            labels = _club_labels(cur)
    items = [{"id": r["id"], "title": r["title"], "kind": r["kind"],
              "status": r["status"], "agendaId": r["agendaId"],
              "clubId": r["clubId"], "club": labels.get(r["clubId"], ""),
              "images": len(r["images"]), "published": sorted(r["published"])}
             for r in rows]
    lines = [f"#{i['id']} [{i['kind']}/{i['status']}] {i['title'] or '(無標題)'}"
             f" · {i['club']} · 圖 {i['images']}"
             + (f" · 已發布 {'、'.join(i['published'])}" if i["published"] else "")
             for i in items] or ["（沒有貼文）"]
    return _tool_text("\n".join(lines), {"posts": items})


def _tool_get_post(caller, args):
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, int(args["post_id"]), caller))
    return _tool_text(json.dumps(row, ensure_ascii=False, indent=1), row)


def _tool_create_post(caller, args):
    _officer_only(caller)
    cid = _social_scope(caller, args.get("club_id"))
    kind = args.get("kind") if args.get("kind") in _POST_KINDS else "promo"
    # One empty slot per platform, the shape the browser creates a post with
    # (app/social/page.js). Code downstream fills slots that exist.
    variants = {p: {"text": "", "enabled": True} for p in SOCIAL_PLATFORMS}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO social_posts (club_id, agenda_id, kind, title, status,"
                " body, variants, images) VALUES (%s,%s,%s,%s,'draft',%s,%s::jsonb,"
                "'[]'::jsonb) RETURNING id",
                (cid, args.get("agenda_id"), kind, (args.get("title") or "")[:200],
                 args.get("body") or "", json.dumps(variants)))
            new_id = cur.fetchone()[0]
    return _tool_text(f"已建立草稿 #{new_id}（{kind}）", {"postId": new_id, "kind": kind})


def _tool_update_post(caller, args):
    _officer_only(caller)
    post_id = int(args["post_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
            variants = row["variants"]
            for k, v in (args.get("variants") or {}).items():
                if k in SOCIAL_PLATFORMS:
                    variants[k] = {"text": v if isinstance(v, str) else v.get("text", ""),
                                   "enabled": True}
            # A key sent as null means "not changing it", same as leaving it
            # out — models send nulls for optional fields routinely.
            def given(k, current):
                return current if args.get(k) is None else args[k]
            cur.execute(
                "UPDATE social_posts SET title=%s, body=%s, kind=%s, status=%s,"
                " agenda_id=%s, variants=%s::jsonb, updated_at=NOW() WHERE id=%s",
                (str(given("title", row["title"]) or "")[:200],
                 str(given("body", row["body"]) or ""),
                 args.get("kind") if args.get("kind") in _POST_KINDS else row["kind"],
                 args.get("status") if args.get("status") in _STATUSES else row["status"],
                 given("agenda_id", row["agendaId"]),
                 json.dumps(variants), post_id))
    return _tool_text(f"已更新貼文 #{post_id}", {"postId": post_id})


def _tool_generate_copy(caller, args):
    _officer_only(caller)
    post_id = int(args["post_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
    provider = args.get("provider") or "anthropic"
    model = args.get("model") or ""
    if model and model not in {m["id"] for m in COPY_MODELS.get(provider) or []}:
        # _copy_model would quietly fall back to the default — and bill a
        # different model than the one asked for.
        return _tool_text(f"{provider} 沒有模型 {model}。可用：" + "、".join(
            m["id"] for m in COPY_MODELS.get(provider) or []), is_error=True)
    req = SocialGenerateRequest(
        club_id=row["clubId"], agenda_id=row["agendaId"], kind=row["kind"],
        brief=args.get("brief") or "",
        platforms=[p for p in (args.get("platforms") or []) if p in SOCIAL_PLATFORMS],
        provider=provider,
        model=model,
        post_id=post_id,
        options={"host_highlight": args.get("host_highlight") or "",
                 "role_notes": args.get("role_notes") or {},
                 "tuning": args.get("tuning") or {}})
    out = generate_social_copy(req, caller)      # same path the browser takes

    if "post" in out:
        # Promo / recap about a meeting: the governed engine already saved it,
        # pending review. Nothing to write back here.
        saved = out["post"]
        gov = saved["governance"]
        text = (f"已用受控流程為貼文 #{post_id} 產生文案（{'品質檢查有紅線未過' if gov.get('blocked') else '待核可'}）。"
                "日期、地點、人名由系統從議程帶入。請使用者到網頁的社群發文頁檢查並核可，核可後才能發布。")
        crit = [n["text"] for n in gov.get("complianceNotes") or [] if n["severity"] == "crit"]
        if crit:
            text += "\n未過的項目：\n" + "\n".join(f"- {c}" for c in crit)
        fb = (saved["variants"].get("facebook") or {}).get("text", "")
        return _tool_text(f"{text}\n\nFacebook 版：\n{fb}", {"post": saved})

    with get_db() as conn:
        with conn.cursor() as cur:
            variants = row["variants"]
            # Every platform that came back is kept, slot or no slot — a post
            # whose variants are missing a platform would otherwise drop that
            # platform's copy and quietly publish the generic body instead.
            for k, v in (out.get("variants") or {}).items():
                if k in SOCIAL_PLATFORMS:
                    variants[k] = {"text": v.get("text", ""),
                                   "enabled": v.get("enabled", True)}
            cur.execute("UPDATE social_posts SET title=COALESCE(NULLIF(title,''),%s),"
                        " body=%s, variants=%s::jsonb, updated_at=NOW() WHERE id=%s",
                        (out.get("title", ""), out.get("body", ""),
                         json.dumps(variants), post_id))
    return _tool_text(
        f"已為貼文 #{post_id} 產生文案並存檔。\n\n主文案：\n{out.get('body','')}",
        {"postId": post_id, "title": out.get("title", ""),
         "body": out.get("body", ""), "variants": out.get("variants", {})})


def _tool_publish_post(caller, args):
    _officer_only(caller)
    post_id = int(args["post_id"])
    platforms = [p for p in (args.get("platforms") or []) if p in _PUBLISHERS]
    if not platforms:
        return _tool_text("請指定至少一個平台（facebook / instagram / threads）",
                          is_error=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
    cid = _social_scope(caller, row["clubId"])

    # A model retries; a person says "post it again" meaning the one that
    # failed. Neither should put a second public copy on a platform that
    # already has one, so those are skipped unless asked for by name.
    done = [p for p in platforms if p in row["published"]]
    if done and not args.get("republish"):
        platforms = [p for p in platforms if p not in done]
        if not platforms:
            return _tool_text(
                "這則貼文已經發布到 " + "、".join(done) + "，沒有重複發布。"
                "若確定要再發一次（會出現第二則公開貼文），請帶 republish: true。",
                {"skipped": done}, is_error=True)
    out = _run_publish_job(caller["username"], cid,
                           {"post_id": post_id, "platforms": platforms})
    results = out.get("results", {})
    if done and not args.get("republish"):
        results.update({p: {"ok": True, "skipped": True,
                            "url": (row["published"].get(p) or {}).get("url", "")}
                        for p in done})
    lines = [f"{p}: " + ("先前已發布，略過 " + (r.get("url") or "") if r.get("skipped")
                         else "已發布 " + (r.get("url") or "") if r.get("ok")
                         else "失敗 — " + (r.get("error") or ""))
             for p, r in results.items()]
    return _tool_text("\n".join(lines), {"results": results},
                      is_error=not any(r.get("ok") for r in results.values()))


# ------------------------------------------------------------------ agendas
# The schema the editor writes (app/agenda/page.js collectData) and the roles
# matrix reads and writes (app/roles/page.js). A tool sets only the fields it
# is given and leaves the rest of `data` alone, so whatever else the editor
# stores — signals, time overrides, theme image — survives an MCP edit.

# The role catalog shared with the frontend (lib/meetingRoles.json; bundled
# with this function via vercel.json `includeFiles`): every meeting role and
# per-meeting text field, and which agenda templates print each.
with open(os.path.join(os.path.dirname(__file__), "..", "lib", "meetingRoles.json"), encoding="utf-8") as _f:
    _ROLE_CATALOG = json.load(_f)
_TEMPLATE_NAMES = {"standard": "標準版", "entrepreneur": "企業家", "chillhihigh": "Chill Hi High", "china": "CHINA"}


def _catalog_desc(entry: dict) -> str:
    tmpls = entry.get("templates")
    if entry.get("hint"):
        return f"{entry['zh']}（{entry['hint']}）"
    if not tmpls:
        return entry["zh"]
    return f"{entry['zh']}（{'、'.join(_TEMPLATE_NAMES.get(t, t) for t in tmpls)} 版型的議程會印出）"


# Free-text agenda fields update_agenda accepts: date / time / venue plus
# every catalog role and meta field. (The variety host lives in varietySession.)
_AGENDA_TEXT_FIELDS = {
    "meetingDate": "例會日期，YYYY-MM-DD",
    "timeRange":   "例會時間，例如 19:10 ~ 21:00",
    "venueInfo":   "地點，可多行",
    "upcomingDates": "之後的例會日期，例如 1/19 (二)、2/2 (二)；空白則不印（企業家版型的議程會印出）",
    **{m["key"]: _catalog_desc(m) for m in _ROLE_CATALOG["meta"]},
    **{r["key"]: _catalog_desc(r) for r in _ROLE_CATALOG["roles"] if r.get("kind") != "variety"},
}
_SPEECH_KEYS = ("speaker", "title", "duration", "speechLang", "sessionType", "sessionLabel", "introduction", "speakerBio", "speakerBold",
                "pathwayCode", "pathwayLevel", "pathwayProject")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _blank_speech() -> dict:
    """The shape app/agenda/page.js and app/roles/page.js both create."""
    return {"title": "", "speaker": "", "duration": "5'-7'", "speechLang": "en",
            "pathwayCode": "", "pathwayLevel": "", "pathwayProject": ""}


def _merge_slots(current, given, blank):
    """Index-wise merge: an entry given as null leaves that slot as it was."""
    out = list(current) if isinstance(current, list) else []
    for i, v in enumerate(given):
        while len(out) <= i:
            out.append(blank())
        if v is not None:
            out[i] = v
    return out


_DEFAULT_SPEECH_DURATION = "5'-7'"


def _suggested_duration(current: str, prev_suggested: str, suggested: str):
    """
    suggestedDuration in lib/pathways.js: the length to switch to when a
    speech's project changes, or None to leave it. Only a length nobody chose
    is replaced — blank, the 5'-7' default, or the previous project's
    suggestion; a project without one puts such a length back to the default.
    """
    cur = (current or "").strip()
    if cur and cur != _DEFAULT_SPEECH_DURATION and not (prev_suggested and cur == prev_suggested):
        return None
    nxt = suggested or _DEFAULT_SPEECH_DURATION
    return None if nxt == cur else nxt


def _speech_projects(data: dict) -> list:
    """Each speech's pathwayProject — taken before an edit, for _fill_suggested_durations."""
    return [(sp or {}).get("pathwayProject") or "" if isinstance(sp, dict) else ""
            for sp in (data.get("speeches") or [])]


def _fill_suggested_durations(data: dict, before: list, explicit: set = frozenset()):
    """
    Speeches whose project changed since `before` take the new project's
    suggested length (pathway_projects.duration), as the agenda editor does.
    `explicit` holds speech indexes whose duration the same call set itself.
    """
    sps = data.get("speeches") or []
    changed = [i for i, sp in enumerate(sps)
               if isinstance(sp, dict) and i not in explicit
               and (sp.get("pathwayProject") or "") != (before[i] if i < len(before) else "")]
    if not changed:
        return
    with get_db() as conn:
        with conn.cursor() as cur:
            # A list (several parts / options) is only a hint in the editor, never filled in.
            cur.execute("SELECT name_en, name_zh, duration FROM pathway_projects"
                        " WHERE duration <> '' AND strpos(duration, chr(10)) = 0"
                        " AND left(btrim(duration), 1) <> '•'")
            durs = {}
            for en, zh, d in cur.fetchall():
                for name in (en, zh):
                    if name:
                        durs[_clean_name(name).lower()] = d
    look = lambda name: durs.get(_clean_name(name).lower(), "")
    for i in changed:
        sp = sps[i]
        prev = before[i] if i < len(before) else ""
        nxt = _suggested_duration(sp.get("duration"), look(prev), look(sp.get("pathwayProject")))
        if nxt is not None:
            sp["duration"] = nxt


def _explicit_durations(fields: dict) -> set:
    """Speech indexes an update_agenda / create_agenda call gave a duration for."""
    sps = fields.get("speeches") if isinstance(fields.get("speeches"), list) else []
    return {i for i, sp in enumerate(sps) if isinstance(sp, dict) and sp.get("duration") is not None}


# app/agenda/page.js `durationOverrides`: per-meeting block lengths in minutes.
_DURATION_OVERRIDE_KEYS = {
    "receptionMins": "報到", "openingMins": "開場", "speechMins": "備稿演講（整段）",
    "photoMins": "拍照", "intermissionMins": "中場休息", "topicsMins": "即席問答",
    "evalMins": "講評（整段）", "closingMins": "結尾", "sharingMins": "會後分享", "awardsMins": "贈感謝狀（包含在結尾內）",
}


def _duration_minutes(v, name: str) -> str:
    """A minutes value as stored: "" (auto) or a non-negative whole number string."""
    if v is None or str(v).strip() == "":
        return ""
    try:
        n = int(str(v).strip())
    except ValueError:
        n = -1
    if n < 0 or n > 240:
        raise HTTPException(status_code=400, detail=f"{name} 要是 0–240 的整數分鐘數")
    return str(n)


def _apply_agenda_fields(data: dict, fields: dict) -> list:
    """Merge MCP-supplied fields into `data`. Returns the keys it changed."""
    lists = ("speeches", "evaluators", "evalEvaluators", "varietySession", "lang", "durationOverrides")
    unknown = [k for k in fields if k not in _AGENDA_TEXT_FIELDS and k not in lists]
    if unknown:
        raise HTTPException(status_code=400, detail="不認得的議程欄位：" + "、".join(unknown))

    touched = []
    for k, v in fields.items():
        if v is None:
            continue
        if k in _AGENDA_TEXT_FIELDS:
            v = str(v)
            if k == "meetingDate" and not _DATE_RE.match(v):
                raise HTTPException(status_code=400, detail="meetingDate 格式要是 YYYY-MM-DD")
            data[k] = v
        elif k == "lang":
            if v not in ("zh", "en"):
                raise HTTPException(status_code=400, detail="lang 只能是 zh 或 en")
            data[k] = v
        elif k == "speeches":
            if not isinstance(v, list):
                raise HTTPException(status_code=400, detail="speeches 要是陣列")
            cur = data.get("speeches") if isinstance(data.get("speeches"), list) else []
            merged = _merge_slots(cur, [None] * len(v), _blank_speech)
            for i, item in enumerate(v):
                if item is None:
                    continue
                if not isinstance(item, dict):
                    raise HTTPException(status_code=400, detail="speeches 的每一項要是物件")
                for sk, sv in item.items():
                    if sk in _SPEECH_KEYS and sv is not None:
                        if sk == "sessionType" and sv not in ("speech", "workshop"):
                            raise HTTPException(status_code=400, detail="sessionType 只能是 speech 或 workshop")
                        if sk == "speakerBold":
                            if not isinstance(sv, bool):
                                raise HTTPException(status_code=400, detail="speakerBold 只能是 true 或 false")
                            merged[i][sk] = sv
                            continue
                        merged[i][sk] = str(sv)
            data["speeches"] = merged
        elif k in ("evaluators", "evalEvaluators"):
            if not isinstance(v, list):
                raise HTTPException(status_code=400, detail=f"{k} 要是陣列")
            data[k] = _merge_slots(data.get(k), [None if x is None else str(x) for x in v],
                                   lambda: "")
        elif k == "varietySession":
            if not isinstance(v, dict):
                raise HTTPException(status_code=400, detail="varietySession 要是物件")
            vs = dict(data.get("varietySession") or {"enabled": False, "duration": 15, "host": ""})
            if v.get("enabled") is not None:
                vs["enabled"] = bool(v["enabled"])
            if v.get("duration") is not None:
                vs["duration"] = int(v["duration"])
            if v.get("host") is not None:
                vs["host"] = str(v["host"])
            data[k] = vs
        elif k == "durationOverrides":
            if not isinstance(v, dict):
                raise HTTPException(status_code=400, detail="durationOverrides 要是物件")
            bad = [dk for dk in v if dk not in _DURATION_OVERRIDE_KEYS]
            if bad:
                raise HTTPException(status_code=400, detail="不認得的時長欄位：" + "、".join(bad))
            # Stored as strings, the way the editor's ⏱ 時間設定 saves them;
            # "" = back to auto (the club default, else the built-in value).
            do = {dk: "" for dk in _DURATION_OVERRIDE_KEYS}
            do.update({dk: str(dv) for dk, dv in (data.get(k) or {}).items() if dk in do})
            for dk, dv in v.items():
                do[dk] = _duration_minutes(dv, _DURATION_OVERRIDE_KEYS[dk])
            data[k] = do
        touched.append(k)
    return touched


def _trim_slots(data: dict, args: dict) -> list:
    """`speech_count` / `evaluator_count`: the one way to remove a slot."""
    touched = []
    for arg, key, blank in (("speech_count", "speeches", _blank_speech),
                            ("evaluator_count", "evaluators", lambda: "")):
        n = args.get(arg)
        if n is None:
            continue
        n = max(0, min(int(n), 10))
        cur = data.get(key) if isinstance(data.get(key), list) else []
        data[key] = (cur + [blank() for _ in range(n)])[:n]
        touched.append(key)
    return touched


# --- the club's Google Sheet role plan --------------------------------------
# A port of lib/rolesSheet.js + the import half of app/roles/page.js, so an
# MCP import lands exactly what the 角色 page's 匯入 would. Kept as a port
# rather than shared code because the two run in different languages; the
# tables below are copied verbatim and must change together with those files.

_SHEET_DATE_ROW = "會議時間"
_SHEET_PERSON_ROWS = {
    "總主持人": "tme", "計時員": "timer", "計時員幫手": "timerAssistant",
    "贅字/笑聲記錄員": "ahCounter", "白板記錄員": "boardWriter", "攝影師": "photographer",
    "暖場活動主持人": "varietyHost", "即席問答主持人": "tableTopicsMaster",
    "總講評員": "generalEvaluator", "語言/幽默講評員": "langEvaluator",
    "講評員講評": "evalEvaluator1",
}
_SHEET_META_ROWS = {"會議編號": "meetingNo", "會議主題": "meetingTheme", "主題題目": "themeQuestion",
                    "即席題目": "tableTopicsQuestion", "即席問答題目": "tableTopicsQuestion",
                    "公告": "announcement", "公告欄": "announcement",
                    "上一場最佳": "lastBest", "來賓": "guests"}
# English labels (生橋's sheet), keyed by _sheet_label_key.
_SHEET_EN_ROWS = {
    "toastmaster of the day": "tme", "toastmasters of the day": "tme", "tme": "tme",
    "timer": "timer", "ah counter": "ahCounter",
    "variety session": "varietyHost", "variety session host": "varietyHost",
    "table topics session": "tableTopicsMaster", "table topics master": "tableTopicsMaster",
    "language evaluator": "langEvaluator", "general evaluator": "generalEvaluator",
    "evaluator's evaluator": "evalEvaluator1",
    "meeting no.": "meetingNo", "meeting no": "meetingNo",
    "meeting theme": "meetingTheme", "theme question": "themeQuestion",
    "table topics question": "tableTopicsQuestion",
    "announcement": "announcement", "announcements": "announcement",
    "the best on": "lastBest", "best of last meeting": "lastBest",
    "guests": "guests", "the guests on": "guests",
}
_SHEET_DATE_LABELS = {_SHEET_DATE_ROW, "date", "meeting date", "日期"}
_SHEET_IGNORED_ROWS = {"特別單元", "無法參加的成員"}
_SHEET_INDEXED_ROWS = [
    (re.compile(r"^演講者\s*(\d+)$"),     "speech{}",          True),
    (re.compile(r"^speaker\s*#?\s*(\d+)$", re.I),              "speech{}",    True),
    (re.compile(r"^個別講評員\s*(\d+)$"), "evaluator{}",       True),
    (re.compile(r"^individual evaluator\s*#?\s*(\d+)$", re.I), "evaluator{}", True),
    (re.compile(r"^講評員講評\s*(\d+)$"), "evalEvaluator{}",   True),
    (re.compile(r"^標題\s*(\d+)$"),       "speech{}_title",    False),
    (re.compile(r"^單元號\s*(\d+)$"),     "speech{}_pathway",  False),
    (re.compile(r"^單元\s*(\d+)$"),       "speech{}_project",  False),
]
_SHEET_BLANKS = {"na", "n/a", "-", "--", "—", "–", "tbd", "待定", "未定", "?", "？"}
# Roles only some agenda templates print (the catalog's `templates`). They're
# still saved on any club — Word templates and other outputs may use them —
# but import reports note that this club's agenda won't print them.
_ROLE_TEMPLATES = {e["key"]: set(e["templates"])
                   for e in _ROLE_CATALOG["roles"] + _ROLE_CATALOG["meta"] if e.get("templates")}
# A club's own roles (clubs.settings.custom_roles) are `custom_<id>`, valued
# at agendas.data.customRoles[id].
_CUSTOM_RE = re.compile(r"^custom_([A-Za-z0-9]+)$")
_SPEECH_SUBFIELDS = {"title": "title", "pwcode": "pathwayCode",
                     "pwlevel": "pathwayLevel", "project": "pathwayProject"}
_SLOT_RE = re.compile(r"^(speech|evaluator|evalEvaluator)(\d+)(?:_(title|pwcode|pwlevel|project))?$")


def _sheet_clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _sheet_clean_text(v) -> str:
    """_sheet_clean keeping line breaks — a two-line 主題 stays two lines."""
    lines = (_sheet_clean(x) for x in re.split(r"\r\n?|\n", str(v or "")))
    return "\n".join(x for x in lines if x)


def _sheet_label_key(label: str) -> str:
    return re.sub(r"\s+", " ", label.lower().replace("-", " ")).strip()


def _sheet_iso_date(raw: str) -> str:
    m = re.match(r"^(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})$", _sheet_clean(raw))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def _sheet_row_dates(cells: list, today) -> list:
    """
    rowDates in lib/rolesSheet.js: a sheet without years (`07/11 … 06/26`) is
    one season left to right — the first date takes the year nearest `today`,
    and each later date that goes backwards rolls into the next year.
    """
    from datetime import date as _date
    out, year, prev = [], None, ""
    for raw in cells:
        full = _sheet_iso_date(raw)
        if full:
            year, prev = int(full[:4]), full
            out.append(full)
            continue
        m = re.match(r"^(\d{1,2})[/.\-](\d{1,2})$", _sheet_clean(raw))
        mo, d = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            out.append("")
            continue
        iso = lambda y: f"{y}-{mo:02d}-{d:02d}"
        if year is None:
            def dist(y):
                try:
                    return abs((_date(y, mo, d) - today).days)
                except ValueError:      # 2/29 in a non-leap year
                    return 10 ** 6
            year = min((today.year - 1, today.year, today.year + 1), key=dist)
        elif iso(year) < prev:
            year += 1
        prev = iso(year)
        out.append(prev)
    return out


def _sheet_find_date_row(grid: list, today):
    """findDateRow: the row labelled 會議時間 / Date, else the first mostly-dates row."""
    for r in grid:
        if r and _sheet_label_key(_sheet_clean(r[0])) in _SHEET_DATE_LABELS:
            return r
    for r in grid:
        cells = [v for v in r[1:] if _sheet_clean(v)]
        if cells and sum(1 for d in _sheet_row_dates(cells, today) if d) * 2 > len(cells):
            return r
    return None


def _sheet_is_person(rid: str) -> bool:
    return rid not in _SHEET_META_ROWS.values() and \
        not re.search(r"_(title|pwcode|pwlevel|project)$", rid)


def _parse_roles_sheet(csv_text: str, pathway_codes: set, today=None,
                       customs: list = None, unknown: list = None) -> dict:
    """
    CSV → {iso date: {role id: value}}, as parseRolesSheet does. `customs`
    ([{id, zh, en}], _club_custom_role_list) lets rows named after the club's
    own roles land on `custom_<id>`; labels nothing matched are appended to
    `unknown` (when given) if their row holds data.
    """
    import csv
    import io
    from datetime import date as _date
    today = today or _date.today()
    grid = list(csv.reader(io.StringIO(csv_text.lstrip("﻿"))))
    date_row = _sheet_find_date_row(grid, today)
    if date_row is None:
        raise HTTPException(status_code=400,
                            detail=f"試算表找不到日期列（第一欄寫「{_SHEET_DATE_ROW}」，或一整列都是"
                                   " 2026/07/03、07/03 這類日期），請確認分頁與欄位格式")
    cols = {c: d for c, d in enumerate([""] + _sheet_row_dates(date_row[1:], today)) if c and d}
    out = {d: {} for d in cols.values()}
    # After the built-in rows, so a club role can't shadow a built-in one.
    custom_by_label = {}
    for r in customs or []:
        for name in (r.get("zh"), r.get("en")):
            k = _sheet_label_key(_sheet_clean(name)) if name else ""
            if k:
                custom_by_label.setdefault(k, f"custom_{r['id']}")

    for row in grid:
        label = _sheet_clean(row[0]) if row else ""
        if not label or row is date_row or label in _SHEET_IGNORED_ROWS:
            continue
        rid = (_SHEET_PERSON_ROWS.get(label) or _SHEET_META_ROWS.get(label)
               or _SHEET_EN_ROWS.get(_sheet_label_key(label))
               or custom_by_label.get(_sheet_label_key(label)))
        person = _sheet_is_person(rid) if rid else False
        if not rid:
            for rx, fmt, is_person in _SHEET_INDEXED_ROWS:
                m = rx.match(label)
                if m:
                    rid, person = fmt.format(m.group(1)), is_person
                    break
        if not rid:
            if unknown is not None and any(_sheet_clean(v) for v in row[1:]):
                unknown.append(label)
            continue
        for c, date in cols.items():
            cell = row[c] if c < len(row) else ""
            raw = _sheet_clean(cell) if person else _sheet_clean_text(cell)
            if not raw or (person and raw.lower() in _SHEET_BLANKS):
                continue
            if rid.endswith("_pathway"):
                # One cell (`PM 4-1`) feeds two fields, as splitPathway does.
                m = re.match(r"^([A-Za-z]{2,4})\b[\s-]*(.*)$", raw)
                code, level = ("", raw)
                if m and m.group(1).upper() in pathway_codes:
                    code, level = m.group(1).upper(), _sheet_clean(m.group(2))
                base = rid[: -len("_pathway")]
                if code:
                    out[date][f"{base}_pwcode"] = code
                if level:
                    out[date][f"{base}_pwlevel"] = level
            else:
                out[date][rid] = raw
    return out


def _role_get(data: dict, rid: str) -> str:
    m = _SLOT_RE.match(rid)
    if m:
        kind, idx, sub = m.group(1), int(m.group(2)) - 1, m.group(3)
        if kind == "speech":
            sp = (data.get("speeches") or [])[idx:idx + 1]
            return (sp[0] or {}).get(_SPEECH_SUBFIELDS[sub] if sub else "speaker", "") if sp else ""
        lst = data.get(kind + "s") or []
        return lst[idx] if idx < len(lst) else ""
    if rid == "varietyHost":
        return (data.get("varietySession") or {}).get("host", "")
    c = _CUSTOM_RE.match(rid)
    if c:
        return (data.get("customRoles") or {}).get(c.group(1), "")
    return data.get(rid) or ""


def _role_set(data: dict, rid: str, value: str):
    """roleSet in app/roles/page.js — including its slot growth."""
    m = _SLOT_RE.match(rid)
    if m:
        kind, idx, sub = m.group(1), int(m.group(2)) - 1, m.group(3)
        if kind == "speech":
            data["speeches"] = _merge_slots(data.get("speeches"), [None] * (idx + 1), _blank_speech)
            data["speeches"][idx][_SPEECH_SUBFIELDS[sub] if sub else "speaker"] = value
        else:
            key = kind + "s"
            data[key] = _merge_slots(data.get(key), [None] * (idx + 1), lambda: "")
            data[key][idx] = value
    elif rid == "varietyHost":
        vs = dict(data.get("varietySession") or {"enabled": False, "duration": 15, "host": ""})
        vs["host"] = value
        if value:
            vs["enabled"] = True
        data["varietySession"] = vs
    elif _CUSTOM_RE.match(rid):
        data["customRoles"] = {**(data.get("customRoles") or {}), _CUSTOM_RE.match(rid).group(1): value}
    else:
        data[rid] = value


def _role_label(rid: str, customs: dict = None) -> str:
    """`tme` → 總主持人, `speech2_title` → 第 2 篇演講的講題 — for messages.
    `customs` ({id: name}) names the club's own roles."""
    c = _CUSTOM_RE.match(rid)
    if c:
        return (customs or {}).get(c.group(1), "自訂角色")
    m = _SLOT_RE.match(rid)
    if m:
        noun = {"speech": "演講者", "evaluator": "個別講評員", "evalEvaluator": "講評員講評"}[m.group(1)]
        sub = {"title": "講題", "pwcode": "學習路徑", "pwlevel": "等級", "project": "專案"}
        return f"{noun} #{m.group(2)}" + (f" {sub[m.group(3)]}" if m.group(3) else "")
    if rid == "varietyHost":
        return "多元單元主持人"
    return _AGENDA_TEXT_FIELDS.get(rid, rid).split("，")[0].split("（")[0]


def _resolve_member(raw: str, roster, lang: str):
    """
    resolveMemberName in lib/rolesSheet.js: a name in any of the forms people
    write it (`Leah Kao 高莉雅`, `高莉雅`, `Leah Kao, DTM`) → the roster's
    canonical `Name, LEVEL` in the agenda's language. Returns (value, matched);
    a name not on the roster — a guest — is kept as written.
    """
    v = _sheet_clean(raw)
    key = v.lower()
    eq = lambda s: _sheet_clean(s).lower() == key
    for en, zh, level in roster:
        if (eq(en) or eq(zh) or eq(f"{en} {zh}") or eq(f"{zh} {en}")
                or (level and (eq(f"{en}, {level}") or eq(f"{zh}, {level}")))):
            name = (zh if lang == "zh" else en) or en or zh or ""
            return (f"{name}, {level}" if level else name), True
    return v, False


def _club_role_context(club_id: int) -> dict:
    """What placing a role on this club's agendas depends on."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT code FROM pathways")
            codes = {r[0].upper() for r in cur.fetchall()}
            cur.execute("SELECT template_key, settings FROM clubs WHERE id=%s", (club_id,))
            row = cur.fetchone() or (None, None)
            tmpl = row[0] or "standard"
            settings = parse_jsonb(row[1]) if row[1] else {}
            customs = _club_custom_roles(settings)
            custom_list = _club_custom_role_list(settings)
            extra_templates = {t["id"]: t.get("template_key") or "standard"
                               for t in _extra_agenda_templates(settings)}
            cur.execute("SELECT u.name_en, u.name_zh, u.level FROM club_memberships m"
                        " JOIN users u ON u.username = m.username WHERE m.club_id=%s", (club_id,))
            roster = cur.fetchall()
    return {"codes": codes, "template": tmpl, "roster": roster, "customs": customs,
            "custom_list": custom_list, "extra_templates": extra_templates}


def _club_custom_role_list(settings: dict) -> list:
    """clubCustomRoles in lib/meetingRoles.js: [{id, zh, en}], blank names dropped."""
    return [{"id": str(r["id"]), "zh": str(r["zh"]).strip(), "en": str(r.get("en") or "").strip()}
            for r in (settings or {}).get("custom_roles") or []
            if isinstance(r, dict) and r.get("id") and str(r.get("zh") or "").strip()]


def _club_custom_roles(settings: dict) -> dict:
    """A club's own roles as {id: name}, in its order (blank names dropped)."""
    out = {}
    for r in (settings or {}).get("custom_roles") or []:
        if isinstance(r, dict) and r.get("id") and str(r.get("zh") or "").strip():
            out[str(r["id"])] = str(r["zh"]).strip()
    return out


def _apply_role_values(data: dict, values: dict, ctx: dict, overwrite: bool) -> dict:
    """
    Put {role id: value} onto one agenda's data, the way the 角色 page does:
    person cells are resolved against the roster, and — without `overwrite` —
    a cell already holding a different value is left alone and reported.
    Roles the club's agenda template doesn't print are saved too (Word
    templates may use them) and listed as such. That last rule is the
    distinction the page's import preview draws between filling a blank and
    undoing someone's edit.
    """
    lang = "zh" if data.get("lang") == "zh" else "en"
    # The agenda may use one of the club's extra templates (data.templateId).
    template = (ctx.get("extra_templates") or {}).get(data.get("templateId") or "") or ctx["template"]
    out = {"applied": 0, "kept": [], "unmatched": [], "offTemplate": []}
    for rid, raw in values.items():
        allow = _ROLE_TEMPLATES.get(rid)
        if allow and template not in allow and raw:
            out["offTemplate"].append(_role_label(rid))
        value = str(raw or "")
        if value and _sheet_is_person(rid):
            value, hit = _resolve_member(value, ctx["roster"], lang)
            if not hit:
                out["unmatched"].append(value)
        before = str(_role_get(data, rid) or "")
        if before == value:
            continue
        if before and not overwrite:
            out["kept"].append(f"{_role_label(rid, ctx.get('customs'))}：保留「{before}」（新的是「{value}」）")
            continue
        _role_set(data, rid, value)
        out["applied"] += 1
    return out


def _role_report(r: dict, what: str, overwrite_hint: str) -> list:
    lines = [f"{what} {r['applied']} 個欄位"]
    if r["kept"]:
        lines.append(f"已有內容、沒有覆蓋（要覆蓋請帶 {overwrite_hint}: true）：\n  "
                     + "\n  ".join(r["kept"]))
    if r["unmatched"]:
        lines.append("不在會員名單、照原文填入：" + "、".join(dict.fromkeys(r["unmatched"])))
    if r["offTemplate"]:
        lines.append("已存入，但這個分會的議程版型不會印出（Word 範本等仍可使用）："
                     + "、".join(dict.fromkeys(r["offTemplate"])))
    return lines


def _sheet_values(caller: dict, club_id: int, ctx: dict) -> dict:
    """The club's role sheet as {iso date: {role id: value}}."""
    csv_text = fetch_roles_sheet(club_id, caller)["csv"]    # raises with the reason
    ctx["unknown"] = []
    return _parse_roles_sheet(csv_text, ctx["codes"], customs=ctx.get("custom_list"),
                              unknown=ctx["unknown"])


def _unknown_rows_line(ctx: dict) -> list:
    """The sheet rows nothing matched, for import reports."""
    rows = list(dict.fromkeys(ctx.get("unknown") or []))
    return ["試算表裡這些列沒有對應的角色，沒有匯入（如果是分會自訂角色，請確認名稱跟分會設定一致）："
            + "、".join(rows)] if rows else []


def _import_sheet_roles(caller: dict, club_id: int, data: dict, overwrite: bool) -> list:
    """Fill one agenda from the sheet column for its date. Returns report lines."""
    date = data.get("meetingDate") or ""
    if not date:
        return ["沒有例會日期，無法對應試算表的欄位"]
    ctx = _club_role_context(club_id)
    values = _sheet_values(caller, club_id, ctx).get(date)
    if values is None:
        return [f"角色試算表裡沒有 {date} 這一欄，角色沒有匯入"]
    return _role_report(_apply_role_values(data, values, ctx, overwrite),
                        "從角色試算表匯入", "overwrite_roles") + _unknown_rows_line(ctx)


def _agenda_for(cur, agenda_id: int, caller: dict):
    cur.execute("SELECT data, club_id FROM agendas WHERE id=%s", (agenda_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到這份議程")
    if caller["role"] != "system_admin" and row[1] != caller["club_id"]:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
    return parse_jsonb(row[0]), row[1]


def _agenda_summary(agenda_id: int, data: dict) -> str:
    sp = [s.get("speaker") or "（未定）" for s in (data.get("speeches") or [])]
    return (f"議程 #{agenda_id}：{data.get('meetingDate', '')} 第{data.get('meetingNo', '')}次"
            f"「{data.get('meetingTheme', '')}」｜總主持 {data.get('tme') or '（未定）'}"
            f"｜演講 {'、'.join(sp) or '無'}")


def _choose_agenda_template(cur, cid: int, data: dict, ref) -> str:
    """Point an agenda at one of its club's templates, by name or id. Returns its name."""
    cur.execute("SELECT template_key, settings FROM clubs WHERE id=%s", (cid,))
    row = cur.fetchone() or (None, None)
    t = _find_agenda_template(_agenda_templates(row[0], parse_jsonb(row[1])), ref)
    data["templateId"] = t["id"]
    return t["name"]


def _tool_get_agenda(caller, args):
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, int(args["agenda_id"]), caller)
    return _tool_text(json.dumps(data, ensure_ascii=False, indent=1),
                      {"agendaId": int(args["agenda_id"]), "clubId": cid, "data": data})


def _tool_create_agenda(caller, args):
    _officer_only(caller)
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        return _tool_text("系統管理員建立議程時請指定 club_id（用 list_clubs 查）", is_error=True)
    fields = dict(args.get("fields") or {})
    date = fields.get("meetingDate")
    if not date:
        return _tool_text("請在 fields 裡給 meetingDate（YYYY-MM-DD）", is_error=True)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM agendas WHERE club_id=%s AND meeting_date=%s",
                        (cid, date))
            dup = cur.fetchone()
            # Time and venue rarely change between meetings: take them from the
            # club's latest agenda, then its standing settings — what the
            # editor's own new-agenda defaults would show.
            cur.execute("SELECT data FROM agendas WHERE club_id=%s"
                        " ORDER BY meeting_date DESC NULLS LAST, id DESC LIMIT 1", (cid,))
            prev = parse_jsonb((cur.fetchone() or [None])[0])
            cur.execute("SELECT settings FROM clubs WHERE id=%s", (cid,))
            st = parse_jsonb((cur.fetchone() or [None])[0])
    if dup and not args.get("allow_duplicate"):
        return _tool_text(f"這個分會 {date} 已經有議程 #{dup[0]}。要修改請用 update_agenda；"
                          "確定要另建一份請帶 allow_duplicate: true。",
                          {"existingAgendaId": dup[0]}, is_error=True)

    data = {
        "meetingDate": date,
        "timeRange": prev.get("timeRange") or st.get("timeRange") or "",
        "venueInfo": prev.get("venueInfo") or st.get("venue") or "",
        "speeches": [_blank_speech() for _ in range(3)],
        "evaluators": ["", "", ""],
        "evalEvaluators": [],
    }
    if prev.get("lang"):
        data["lang"] = prev["lang"]
    template = None
    if args.get("template") is not None:
        with get_db() as conn:
            with conn.cursor() as cur:
                template = _choose_agenda_template(cur, cid, data, args["template"])
    before = _speech_projects(data)
    _apply_agenda_fields(data, fields)
    _trim_slots(data, args)
    notes = _import_sheet_roles(caller, cid, data, overwrite=bool(args.get("overwrite_roles"))) \
        if args.get("import_roles") else []
    _fill_suggested_durations(data, before, _explicit_durations(fields))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agendas (username, data, meeting_date, club_id)"
                " VALUES (%s, %s::jsonb, %s, %s) RETURNING id",
                (caller["username"], json.dumps(data), data["meetingDate"], cid))
            new_id = cur.fetchone()[0]
    if template:
        notes = [f"議程版型：{template}"] + notes
    return _tool_text("\n".join([f"已建立{_agenda_summary(new_id, data)}"] + notes),
                      {"agendaId": new_id, "clubId": cid})


def _tool_update_agenda(caller, args):
    _officer_only(caller)
    aid = int(args["agenda_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, aid, caller)
            template = (_choose_agenda_template(cur, cid, data, args["template"])
                        if args.get("template") is not None else None)
    before = _speech_projects(data)
    touched = _apply_agenda_fields(data, args.get("fields") or {}) + _trim_slots(data, args)
    notes = _import_sheet_roles(caller, cid, data, overwrite=bool(args.get("overwrite_roles"))) \
        if args.get("import_roles") else []
    _fill_suggested_durations(data, before, _explicit_durations(args.get("fields") or {}))
    if template:
        touched.append("templateId")
        notes = [f"議程版型：{template}"] + notes
    if not touched and not args.get("import_roles"):
        return _tool_text("沒有要修改的欄位", is_error=True)

    # The sheet fetch above is a network call; the row is re-read nowhere in
    # between, so the write is a plain replace — the same last-writer-wins the
    # editor's own 儲存 has.
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE agendas SET data=%s::jsonb, meeting_date=%s, updated_at=NOW()"
                        " WHERE id=%s", (json.dumps(data), data.get("meetingDate") or None, aid))
    return _tool_text("\n".join([f"已更新{_agenda_summary(aid, data)}"] + notes),
                      {"agendaId": aid, "changed": touched})


def _render_origin(caller: dict) -> str:
    """
    Where app/svc/agenda-export lives. Production uses its stable domain
    rather than the request's Host — the call carries a login token, so it
    goes only to a host this deployment names itself.
    """
    if os.getenv("AGENDA_RENDER_URL"):
        return os.getenv("AGENDA_RENDER_URL").rstrip("/")
    prod = os.getenv("VERCEL_PROJECT_PRODUCTION_URL")
    if os.getenv("VERCEL_ENV") == "production" and prod:
        return f"https://{prod}"
    return caller["origin"]


_EXPORT_MAX_PAGES = 4
# export_agenda only starts the render: on the 1 GB VM one with a club's Word
# template takes minutes, longer than an MCP client waits on a call. The page
# writes its outcome next to the files, and get_agenda_export reads it there —
# no table, so it works the same on Vercel.
_EXPORT_STATUS_NAME = "status.json"
_EXPORT_JOB_RE = re.compile(r"^(\d+)-([0-9a-f]{12})-(\d+)$")
_EXPORT_LOGIN_TTL = timedelta(minutes=20)
# No outcome after this long: the render died. Also how long the upload URLs live.
_EXPORT_STALE = timedelta(minutes=30)


def _tool_export_agenda(caller, args):
    import urllib.error
    import urllib.request
    aid = int(args["agenda_id"])
    formats = [f for f in (args.get("formats") or ["pdf", "jpg"]) if f in ("pdf", "jpg", "docx")]
    if not formats:
        return _tool_text("formats 要包含 pdf、jpg 或 docx", is_error=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, aid, caller)

    # Unguessable names: these URLs are public (the bucket serves anyone who
    # has the link), like every other image this app publishes.
    stem = f"Agenda_{data.get('meetingDate') or 'agenda'}_No{data.get('meetingNo') or ''}"
    folder = uuid.uuid4().hex[:12]
    base = f"media/clubs/{cid}/agendas/{folder}/{stem}"

    def presign(key, ctype):
        return _store_presign_put(key, ctype, int(_EXPORT_STALE.total_seconds()))

    keys = {"pdf": f"{base}.pdf", "docx": f"{base}.docx",
            "jpg": [f"{base}_p{i + 1}.jpg" for i in range(_EXPORT_MAX_PAGES)]}
    uploads = {}
    if "pdf" in formats:
        uploads["pdf"] = presign(keys["pdf"], "application/pdf")
    if "docx" in formats:
        uploads["docx"] = presign(keys["docx"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    if "jpg" in formats:
        uploads["jpg"] = [presign(k, "image/jpeg") for k in keys["jpg"]]
    # Where the render leaves its outcome; get_agenda_export reads it.
    uploads["status"] = presign(f"media/clubs/{cid}/agendas/{folder}/{_EXPORT_STATUS_NAME}",
                                "application/json")

    # A short-lived login token for this one render: the page is opened as the
    # caller, so it can show only what they could open themselves.
    token = jwt.encode({"sub": caller["username"],
                        "exp": datetime.now(timezone.utc) + _EXPORT_LOGIN_TTL},
                       JWT_SECRET, algorithm=JWT_ALGORITHM)
    req = urllib.request.Request(
        f"{_render_origin(caller)}/svc/agenda-export",
        # clubId: the page is opened acting in the agenda's club (the caller
        # was just checked to have access there via _agenda_for).
        data=json.dumps({"token": token, "agendaId": aid, "clubId": cid, "formats": formats,
                         "uploads": uploads, "async": True}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            res.read()
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail")
        except Exception:
            detail = None
        return _tool_text(detail or f"議程輸出失敗（HTTP {e.code}）", is_error=True)
    except Exception:
        return _tool_text("議程輸出服務沒有回應，請稍後再試", is_error=True)

    job = f"{cid}-{folder}-{int(time.time())}"
    return _tool_text(f"議程輸出已開始（工作代碼 {job}）。通常要 1～5 分鐘，"
                      f"分會有上傳 Word 範本時會更久。請稍候再用 get_agenda_export 查詢，"
                      f"完成後會拿到下載連結。",
                      {"agendaId": aid, "job": job, "status": "pending"})


def _export_job(caller, job: str):
    """(club id, folder, started) of an export_agenda job the caller may read."""
    m = _EXPORT_JOB_RE.match(str(job or ""))
    if not m:
        raise HTTPException(status_code=400, detail="工作代碼格式不對，請用 export_agenda 回傳的代碼")
    cid, folder, started = int(m.group(1)), m.group(2), int(m.group(3))
    if caller["role"] != "system_admin" and cid != caller["club_id"]:
        raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
    return cid, folder, started


def _tool_get_agenda_export(caller, args):
    cid, folder, started = _export_job(caller, args.get("job"))
    prefix = f"media/clubs/{cid}/agendas/{folder}/"
    try:
        status = json.loads(_store_get(prefix + _EXPORT_STATUS_NAME)[0])
    except StoreMissing:
        status = None
    if status is None:
        waited = int(time.time()) - started
        if waited > _EXPORT_STALE.total_seconds():
            return _tool_text(f"這次輸出開始已超過 {waited // 60} 分鐘仍沒有結果，"
                              "可能中途失敗了，請重新用 export_agenda 輸出。",
                              {"job": args.get("job"), "status": "stale"}, is_error=True)
        return _tool_text(f"還在輸出中（已過 {waited} 秒），請再等一下後查詢。",
                          {"job": args.get("job"), "status": "pending", "waitedSeconds": waited})
    if not status.get("ok"):
        return _tool_text(status.get("detail") or "議程輸出失敗",
                          {"job": args.get("job"), "status": "failed"}, is_error=True)

    # The file names come from the listing: the job id does not carry them.
    names = sorted(k[len(prefix):] for k in _store_list(prefix))
    url = lambda n: _store_url(prefix + n)
    jpgs = sorted((n for n in names if n.endswith(".jpg")),
                  key=lambda n: int(n[:-4].rsplit("_p", 1)[-1] or 0))
    files = ([{"format": "pdf", "url": url(n)} for n in names if n.endswith(".pdf")]
             + [{"format": "jpg", "page": i + 1, "url": url(n)} for i, n in enumerate(jpgs)]
             + [{"format": "docx", "url": url(n)} for n in names if n.endswith(".docx")])
    labels = {"pdf": "PDF", "jpg": "JPG", "docx": "Word"}
    lines = [f"{labels[f['format']]}{'（第 %d 頁）' % f['page'] if 'page' in f else ''}：{f['url']}"
             for f in files]
    return _tool_text("議程檔案（任何拿到連結的人都能開啟）：\n" + "\n".join(lines),
                      {"job": args.get("job"), "status": "done", "files": files})


# ------------------------------------------------------------------ post images
_IMAGE_MAX_BYTES = 15 * 1024 * 1024
_IMAGE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _sniff_image(raw: bytes) -> str:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def _download_image(url: str) -> bytes:
    """
    Fetch an image a client points us at. Same SSRF rules as the CIMD fetch,
    except that redirects are followed — file hosts (ChatGPT's among them)
    hand out a link that redirects to blob storage — with every hop's host
    checked again, so a redirect cannot walk us into the internal network.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    class _Manual(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(_Manual)
    for _ in range(4):
        u = urllib.parse.urlparse(url)
        if u.scheme != "https" or _host_is_internal(u.hostname or ""):
            raise HTTPException(status_code=400, detail="圖片網址必須是公開的 https 網址")
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; entrepreneur-agenda-mcp/1.0)"})
        try:
            with opener.open(req, timeout=20) as res:
                raw = res.read(_IMAGE_MAX_BYTES + 1)
            break
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            raise HTTPException(status_code=400, detail=f"下載圖片失敗（HTTP {e.code}）")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="下載圖片失敗（連線失敗）")
    else:
        raise HTTPException(status_code=400, detail="圖片網址轉址次數過多")
    if len(raw) > _IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="圖片超過 15 MB")
    return raw


def _attach_post_image(post_row: dict, item: dict) -> int:
    """Append one stored image to a post. Returns its 1-based position."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE social_posts SET images = COALESCE(images,'[]'::jsonb) || %s::jsonb,"
                        " updated_at=NOW() WHERE id=%s"
                        " RETURNING jsonb_array_length(images)",
                        (json.dumps([item]), post_row["id"]))
            return cur.fetchone()[0]


def _tool_add_post_image(caller, args):
    import base64
    _officer_only(caller)
    post_id = int(args["post_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))

    # Three ways in, whichever the client can manage: a ChatGPT file
    # parameter ({download_url}), any public URL, or the bytes themselves.
    f = args.get("image") if isinstance(args.get("image"), dict) else {}
    url = f.get("download_url") or args.get("image_url")
    if url:
        raw = _download_image(str(url))
    elif args.get("image_base64"):
        b64 = str(args["image_base64"])
        try:
            raw = base64.b64decode(b64[b64.find(",") + 1:] if b64.startswith("data:") else b64,
                                   validate=False)
        except Exception:
            return _tool_text("image_base64 不是有效的 base64", is_error=True)
        if len(raw) > _IMAGE_MAX_BYTES:
            return _tool_text("圖片超過 15 MB", is_error=True)
    else:
        return _tool_text("請提供 image（檔案）、image_url 或 image_base64 其中一個", is_error=True)

    ctype = _sniff_image(raw)
    if not ctype:
        return _tool_text("這不是支援的圖片格式（JPG、PNG、WebP、GIF）", is_error=True)

    cid = row["clubId"]
    base = f"media/clubs/{cid}/social" if cid else "media/social"
    key = f"{base}/{uuid.uuid4()}.{_IMAGE_EXT[ctype]}"
    try:
        _store_put(key, raw, ctype)
    except Exception:
        return _tool_text("圖片上傳雲端失敗，請稍後再試", is_error=True)
    item = {"url": _store_url(key), "type": "image",
            "name": str(args.get("name") or f.get("name") or "MCP 上傳圖片")[:200]}
    n = _attach_post_image(row, item)
    note = "" if ctype == "image/jpeg" else \
        "（提醒：Instagram 只接受 JPG，這張若要發 IG 可能會失敗）"
    return _tool_text(f"已加到貼文 #{post_id}，目前第 {n} 張{note}：{item['url']}",
                      {"postId": post_id, "position": n, "image": item})


def _tool_remove_post_image(caller, args):
    _officer_only(caller)
    post_id, pos = int(args["post_id"]), int(args["position"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
            imgs = list(row["images"])
            if not 1 <= pos <= len(imgs):
                return _tool_text(f"貼文 #{post_id} 只有 {len(imgs)} 張圖", is_error=True)
            gone = imgs.pop(pos - 1)
            cur.execute("UPDATE social_posts SET images=%s::jsonb, updated_at=NOW() WHERE id=%s",
                        (json.dumps(imgs), post_id))
    return _tool_text(f"已從貼文 #{post_id} 移除第 {pos} 張圖（剩 {len(imgs)} 張）",
                      {"postId": post_id, "removed": gone, "remaining": len(imgs)})


def _tool_generate_post_image(caller, args):
    _officer_only(caller)
    post_id = int(args["post_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
    # The same generator the 生圖 button uses, billed to the same account.
    item = _generate_image(caller["username"], row["clubId"], {
        "prompt": args.get("prompt") or "",
        "size": args.get("size") or "1024x1024",
        "quality": args.get("quality"),
        "model": args.get("model"),
    })
    n = _attach_post_image(row, item)
    return _tool_text(f"已產生圖片並加到貼文 #{post_id}，目前第 {n} 張：{item['url']}",
                      {"postId": post_id, "position": n, "image": item})


# ------------------------------------------------------------------ roles (角色安排)
# The 角色安排 page is a view over agendas.data — there is no separate role
# store — so these tools read and write the same fields, with the same role
# ids (lib/meetingRoles.json, plus custom_<id> for a club's own roles) and the
# same rules as the page.

_ROLE_IDS_DOC = (
    "角色 id：receptionHost 報到接待、callingToOrder 宣布例會開始、welcomeTME 會長致歡迎詞、"
    "tme 總主持人、timer 計時員、timerAssistant 計時員幫手、ahCounter 贅語記錄員、"
    "boardWriter 板書、photographer 攝影、voteCounter 計票員、varietyHost 多元單元主持人、"
    "tableTopicsMaster 即席問答主持人、wordOfTheDay 每日一字、quizHost 問答遊戲主持、"
    "langEvaluator 語言講評、generalEvaluator 總講評、awardsPresenter 贈感謝狀、"
    "sharingFeedback 會後分享、meetingNo 場次、meetingTheme 主題、themeQuestion 主題題目、"
    "tableTopicsQuestion 即席題目、announcement 公告、lastBest 上一場最佳、guests 來賓；"
    "第 N 篇演講：speechN（演講者）、speechN_title、speechN_pwcode、speechN_pwlevel、"
    "speechN_project；evaluatorN 第 N 位個別講評員；evalEvaluatorN 講評員講評；"
    "分會自訂角色為 custom_<id>（get_roles 的 customRoles 列出該分會有哪些）")

# Rows of the matrix, in the catalog's order, for get_roles' summary.
_ROLE_ROWS = tuple(r["key"] for r in _ROLE_CATALOG["roles"])


def _meeting_roles(data: dict, customs: dict) -> dict:
    """Every filled role on one agenda as {role id: value}, slots expanded."""
    out = {}
    for rid in _ROLE_ROWS + tuple(f"custom_{i}" for i in customs):
        v = _role_get(data, rid)
        if v:
            out[rid] = v
    for i, sp in enumerate(data.get("speeches") or []):
        for sub, field in (("", "speaker"), ("_title", "title"),
                           ("_pwcode", "pathwayCode"), ("_pwlevel", "pathwayLevel"),
                           ("_project", "pathwayProject")):
            if (sp or {}).get(field):
                out[f"speech{i + 1}{sub}"] = sp[field]
    for key, pre in (("evaluators", "evaluator"), ("evalEvaluators", "evalEvaluator")):
        for i, v in enumerate(data.get(key) or []):
            if v:
                out[f"{pre}{i + 1}"] = v
    return out


def _tool_get_roles(caller, args):
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        return _tool_text("系統管理員請指定 club_id（用 list_clubs 查）", is_error=True)
    date_from = args.get("date_from") or datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    date_to = args.get("date_to")
    limit = min(int(args.get("limit") or 8), 30)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT template_key, settings FROM clubs WHERE id=%s", (cid,))
            row = cur.fetchone() or (None, None)
            tmpl = row[0] or "standard"
            customs = _club_custom_roles(parse_jsonb(row[1]) if row[1] else {})
            cur.execute(
                "SELECT id, meeting_date, data FROM agendas WHERE club_id=%s"
                " AND meeting_date >= %s AND (%s::date IS NULL OR meeting_date <= %s)"
                " ORDER BY meeting_date LIMIT %s",
                (cid, date_from, date_to, date_to, limit))
            rows = cur.fetchall()
    meetings = []
    lines = []
    for aid, date, raw in rows:
        data = parse_jsonb(raw)
        roles = _meeting_roles(data, customs)
        meetings.append({"agendaId": aid, "date": str(date), "meetingNo": data.get("meetingNo", ""),
                         "theme": data.get("meetingTheme", ""), "roles": roles})
        filled = "、".join(f"{_role_label(k, customs)}={v}" for k, v in roles.items()) or "（尚未安排）"
        lines.append(f"{date} 第{data.get('meetingNo', '')}次（agendaId={aid}）：{filled}")
    return _tool_text("\n".join(lines) or f"{date_from} 之後沒有議程",
                      {"clubId": cid, "template": tmpl, "meetings": meetings,
                       "customRoles": [{"id": f"custom_{i}", "name": n} for i, n in customs.items()]})


def _tool_assign_roles(caller, args):
    _officer_only(caller)
    aid = int(args["agenda_id"])
    roles = args.get("roles") or {}
    if not isinstance(roles, dict) or not roles:
        return _tool_text("roles 要是 {角色 id: 人名} 的物件", is_error=True)
    # Role cells and the matrix's column-header fields only — a date or venue
    # changed here would skip update_agenda's handling of them.
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, aid, caller)
    ctx = _club_role_context(cid)
    bad = [k for k in roles if not (k in _ROLE_ROWS or k in _SHEET_META_ROWS.values()
                                    or _SLOT_RE.match(k)
                                    or (_CUSTOM_RE.match(k) and _CUSTOM_RE.match(k).group(1) in ctx["customs"]))]
    if bad:
        return _tool_text("不認得的角色 id：" + "、".join(bad) + "。" + _ROLE_IDS_DOC, is_error=True)
    before = _speech_projects(data)
    report = _apply_role_values(data, {k: ("" if v is None else str(v)) for k, v in roles.items()},
                                ctx, overwrite=args.get("overwrite", True))
    _fill_suggested_durations(data, before)
    if report["applied"]:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE agendas SET data=%s::jsonb, updated_at=NOW() WHERE id=%s",
                            (json.dumps(data), aid))
    return _tool_text("\n".join([_agenda_summary(aid, data)]
                                + _role_report(report, "已安排", "overwrite")),
                      {"agendaId": aid, "applied": report["applied"],
                       "unmatched": report["unmatched"], "offTemplate": report["offTemplate"]})


def _tool_import_roles_sheet(caller, args):
    """The 角色 page's 從 Google Sheet 匯入, for a whole date range at once."""
    _officer_only(caller)
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        return _tool_text("系統管理員請指定 club_id（用 list_clubs 查）", is_error=True)
    ctx = _club_role_context(cid)
    sheet = _sheet_values(caller, cid, ctx)
    lo, hi = args.get("date_from") or "", args.get("date_to") or "9999-12-31"
    dates = sorted(d for d in sheet if lo <= d <= hi)
    if not dates:
        return _tool_text("試算表在這個日期範圍沒有任何例會欄", is_error=True)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, meeting_date, data FROM agendas"
                        " WHERE club_id=%s AND meeting_date = ANY(%s::date[])", (cid, dates))
            existing = {str(r[1]): (r[0], parse_jsonb(r[2])) for r in cur.fetchall()}

    overwrite = bool(args.get("overwrite"))
    lines, changed, created, skipped_new = [], [], 0, []
    for d in dates:
        values = sheet[d]
        if d in existing:
            aid, data = existing[d]
        elif not any(k not in _SHEET_META_ROWS.values() for k in values):
            # Columns holding only the season's pre-filled 會議編號 are empty
            # slots, not planned meetings — the page's importer skips them too.
            continue
        elif args.get("create_missing"):
            aid, data = None, {"meetingDate": d}
        else:
            skipped_new.append(d)
            continue
        before = _speech_projects(data)
        report = _apply_role_values(data, values, ctx, overwrite)
        _fill_suggested_durations(data, before)
        if aid is None or report["applied"]:
            changed.append((aid, d, data))
        tag = "新建" if aid is None else f"#{aid}"
        line = f"{d}（{tag}）：填入 {report['applied']} 個欄位"
        if report["kept"]:
            line += f"，{len(report['kept'])} 個已有內容沒覆蓋"
        if report["unmatched"]:
            line += "，不在名單：" + "、".join(dict.fromkeys(report["unmatched"]))
        lines.append(line)

    with get_db() as conn:
        with conn.cursor() as cur:
            for aid, d, data in changed:
                if aid is None:
                    cur.execute("INSERT INTO agendas (username, data, meeting_date, club_id)"
                                " VALUES (%s, %s::jsonb, %s, %s)",
                                (caller["username"], json.dumps(data), d, cid))
                    created += 1
                else:
                    cur.execute("UPDATE agendas SET data=%s::jsonb, updated_at=NOW()"
                                " WHERE id=%s", (json.dumps(data), aid))
    if skipped_new:
        lines.append("系統裡還沒有議程、沒有建立（要建立請帶 create_missing: true）："
                     + "、".join(skipped_new))
    if not overwrite and any("沒覆蓋" in l for l in lines):
        lines.append("要以試算表為準覆蓋已填的角色，請帶 overwrite: true")
    lines += _unknown_rows_line(ctx)
    return _tool_text("\n".join([f"已更新 {len(changed) - created} 份、新建 {created} 份議程"]
                                + lines),
                      {"clubId": cid, "updated": len(changed) - created, "created": created})


def _tool_list_members(caller, args):
    """The roster role names should be written from — names only."""
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        return _tool_text("系統管理員請指定 club_id（用 list_clubs 查）", is_error=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT u.name_en, u.name_zh, u.level,"
                        " CASE WHEN u.role = 'system_admin' THEN u.role ELSE m.role END, u.username"
                        " FROM club_memberships m JOIN users u ON u.username = m.username"
                        " WHERE m.club_id=%s AND u.status <> 'pending'"
                        " ORDER BY u.name_en", (cid,))
            rows = cur.fetchall()
    items = [{"nameEn": r[0] or "", "nameZh": r[1] or "", "level": r[2] or "",
              "role": r[3],
              # What pair_machine and the activity tools take. Officers only.
              **({"username": r[4]} if caller["role"] != "club_member" else {})} for r in rows]
    lines = [f"{i['nameEn']} {i['nameZh']}" + (f", {i['level']}" if i["level"] else "")
             + (f"｜{i['username']}" if "username" in i else "")
             for i in items] or ["（沒有會員）"]
    return _tool_text("\n".join(lines), {"clubId": cid, "members": items})


# ------------------------------------------------------------------ clubs (分會管理)
# Same rule as PUT /api/clubs/{id}: system admins only. What can be edited is
# what the 分會管理 page edits — the club's own columns plus the template
# fields each template declares (lib/agendaTemplates.js `settings` manifests).
# Other keys in clubs.settings (the Meta / Threads app ids) belong to other
# screens and are neither shown nor writable here.

_CLUB_COLUMNS = {
    "name": "分會名稱（必填、不可重複）", "name_zh": "中文名稱", "name_en": "英文名稱",
    "charter_no": "章程編號 / Club No.", "founded_date": "成立日", "fee": "入場費",
    "template_key": "議程版型：standard、entrepreneur、chillhihigh、china",
}
_CLUB_IMAGE_COLUMNS = {"logo_url": "Logo", "fb_qr_url": "Facebook QR", "line_qr_url": "LINE QR"}
_CLUB_SETTINGS = {
    "timeRange": "預設時間（議程可覆寫）", "venue": "預設地點（議程可覆寫）",
    "scheduleZh": "會議日期行（中文）", "scheduleEn": "會議日期行（English）",
    "scheduleText": "會議時間（China）", "slogan": "標語", "transit": "交通",
    "closingLine": "結尾句", "upcomingMeetings": "近期例會", "specialEvent": "特別活動",
    "membershipFee": "入會費用", "admissionFeeText": "入場費文字（China）",
    "contactEmail": "聯絡 Email", "officerTeamYear": "幹部任期年度",
    "officerTeam": "幹部名單（每行：職稱|Lead|Deputy）",
    "upcomingEvents": "近期活動（每行：日期|活動）",
    "roles_sheet_url": "角色表 Google Sheet 網址（需含 #gid=）",
    # standard template (lib/agendaTemplates.js `standard.settings`)
    "website": "分會網站（標準版）", "theme_color": "主色，例如 #772432（標準版）",
    "officer_president": "會長（標準版左欄）", "officer_vpe": "教育副會長（標準版左欄）",
    "officer_vpm": "會員副會長（標準版左欄）", "officer_vppr": "公關副會長（標準版左欄）",
    "officer_secretary": "秘書（標準版左欄）", "officer_treasurer": "財務長（標準版左欄）",
    "officer_saa": "事務長（標準版左欄）",
    # 預設時長 (standard / entrepreneur / chillhihigh); a meeting can still override.
    "defaultReceptionMins": "預設報到時長（分鐘；空白＝自動 20）",
    "defaultIntermissionMins": "預設中場休息時長（分鐘；空白＝自動吸收空檔，填了就固定）",
    "defaultTopicsMins": "預設即席問答時長（分鐘；空白＝自動吸收空檔，填了就固定）",
}
# Minutes; validated as whole numbers (standard / entrepreneur / chillhihigh).
_CLUB_DURATION_SETTINGS = ("defaultReceptionMins", "defaultIntermissionMins", "defaultTopicsMins")
_CLUB_IMAGE_SETTINGS = {
    "ig_qr_url": "Instagram QR", "threads_qr_url": "Threads QR",
    "evoting_qr_url": "E-Voting QR", "membership_qr_url": "入會登記 QR",
    "page2_hero_url": "第二頁 圖1（我們是誰）", "page2_img2_url": "第二頁 圖2（招生／入會流程）",
    "banner_url": "橫幅背景圖（標準版）",
}
# On/off settings (the standard template's 顯示項目). Booleans, not strings.
_CLUB_FLAG_SETTINGS = {
    "show_logo": "橫幅顯示 Logo（標準版）", "show_officers": "左欄顯示幹部名單（標準版）",
    "show_info": "左欄顯示例會時間地點（標準版）", "show_mission": "左欄顯示分會使命（標準版）",
}
# Shown by get_club but set through their own tools.
_CLUB_TOOL_SETTINGS = {"word_template_url": "set_word_template", "word_template_url_en": "set_word_template",
                       "custom_roles": "set_custom_roles"}
_TEMPLATE_KEYS = ("standard", "entrepreneur", "chillhihigh", "china")


def _system_admin_only(caller: dict):
    if caller["role"] != "system_admin":
        raise HTTPException(status_code=403, detail="只有系統管理員可以建立分會")


def _club_view(cur, club_id: int) -> dict:
    cur.execute(f"SELECT {_CLUB_COLS} FROM clubs WHERE id=%s", (club_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到此分會")
    c = _club_row_to_dict(row)
    st = c.pop("settings") or {}
    visible = {**_CLUB_SETTINGS, **_CLUB_IMAGE_SETTINGS, **_CLUB_FLAG_SETTINGS, **_CLUB_TOOL_SETTINGS}
    c["settings"] = {k: v for k, v in st.items() if k in visible}
    return c


def _tool_get_club(caller, args):
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        return _tool_text("系統管理員請指定 club_id（用 list_clubs 查）", is_error=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            c = _club_view(cur, cid)
    return _tool_text(json.dumps(c, ensure_ascii=False, indent=1, default=str), c)


def _club_write(cur, club_id, columns: dict, settings: dict):
    """Partial update: given columns replace, settings merge (null deletes)."""
    if columns:
        sets = ", ".join(f"{k}=%s" for k in columns)
        cur.execute(f"UPDATE clubs SET {sets} WHERE id=%s", (*columns.values(), club_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到此分會")
    if settings:
        drop = [k for k, v in settings.items() if v is None]
        keep = {k: v for k, v in settings.items() if v is not None}
        cur.execute("UPDATE clubs SET settings = (COALESCE(settings,'{}'::jsonb) - %s::text[])"
                    " || %s::jsonb WHERE id=%s", (drop, json.dumps(keep), club_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到此分會")


def _club_changes(args: dict):
    cols = {k: v for k, v in (args.get("fields") or {}).items()}
    sets = dict(args.get("settings") or {})
    bad = [k for k in cols if k not in _CLUB_COLUMNS and k not in _CLUB_IMAGE_COLUMNS] + \
          [k for k in sets if k not in _CLUB_SETTINGS and k not in _CLUB_IMAGE_SETTINGS
           and k not in _CLUB_FLAG_SETTINGS]
    if bad:
        raise HTTPException(status_code=400, detail="不能修改的欄位：" + "、".join(bad))
    if "name" in cols and not str(cols["name"] or "").strip():
        raise HTTPException(status_code=400, detail="分會名稱不得為空")
    if cols.get("template_key") is not None and cols["template_key"] not in _TEMPLATE_KEYS:
        raise HTTPException(status_code=400, detail="template_key 只能是 " + "、".join(_TEMPLATE_KEYS))
    for k in _CLUB_DURATION_SETTINGS:
        if k in sets:
            sets[k] = _duration_minutes(sets[k], _CLUB_SETTINGS[k].split("（")[0]) or None
    cols = {k: (None if v is None else str(v).strip() if k == "name" else str(v))
            for k, v in cols.items()}
    return cols, {k: (None if v is None else bool(v) if k in _CLUB_FLAG_SETTINGS else str(v))
                  for k, v in sets.items()}


def _tool_update_club(caller, args):
    _officer_only(caller)
    cid = _social_scope(caller, int(args["club_id"]))   # a club admin: their own club only
    cols, sets = _club_changes(args)
    if not cols and not sets:
        return _tool_text("沒有要修改的欄位", is_error=True)
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                _club_write(cur, cid, cols, sets)
                c = _club_view(cur, cid)
    except psycopg2.errors.UniqueViolation:
        return _tool_text("分會名稱已存在", is_error=True)
    return _tool_text(f"已更新分會 #{cid}：" + "、".join(list(cols) + list(sets)), c)


def _tool_create_club(caller, args):
    _system_admin_only(caller)
    cols, sets = _club_changes(args)
    if not (cols.get("name") or "").strip():
        return _tool_text("請在 fields 裡給 name", is_error=True)
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO clubs (name, template_key, settings)"
                            " VALUES (%s, %s, '{}'::jsonb) RETURNING id",
                            (cols.pop("name"), cols.pop("template_key", None) or "standard"))
                cid = cur.fetchone()[0]
                _club_write(cur, cid, cols, sets)
                c = _club_view(cur, cid)
    except psycopg2.errors.UniqueViolation:
        return _tool_text("分會名稱已存在", is_error=True)
    return _tool_text(f"已建立分會 #{cid}「{c['name']}」", c)


def _image_from_args(args: dict) -> tuple:
    """(bytes, content type) from image / image_url / image_base64 — or raise."""
    import base64
    f = args.get("image") if isinstance(args.get("image"), dict) else {}
    url = f.get("download_url") or args.get("image_url")
    if url:
        raw = _download_image(str(url))
    elif args.get("image_base64"):
        b64 = str(args["image_base64"])
        try:
            raw = base64.b64decode(b64[b64.find(",") + 1:] if b64.startswith("data:") else b64)
        except Exception:
            raise HTTPException(status_code=400, detail="image_base64 不是有效的 base64")
        if len(raw) > _IMAGE_MAX_BYTES:
            raise HTTPException(status_code=400, detail="圖片超過 15 MB")
    else:
        raise HTTPException(status_code=400,
                            detail="請提供 image（檔案）、image_url 或 image_base64 其中一個")
    ctype = _sniff_image(raw)
    if not ctype:
        raise HTTPException(status_code=400, detail="這不是支援的圖片格式（JPG、PNG、WebP、GIF）")
    return raw, ctype


def _store_image(raw: bytes, ctype: str, prefix: str) -> str:
    key = f"{prefix}/{uuid.uuid4().hex}.{_IMAGE_EXT[ctype]}"
    try:
        _store_put(key, raw, ctype)
    except Exception:
        raise HTTPException(status_code=502, detail="圖片上傳雲端失敗，請稍後再試")
    return _store_url(key)


def _tool_set_club_image(caller, args):
    _officer_only(caller)
    cid = _social_scope(caller, int(args["club_id"]))   # a club admin: their own club only
    slot = args.get("slot") or ""
    if slot not in _CLUB_IMAGE_COLUMNS and slot not in _CLUB_IMAGE_SETTINGS:
        return _tool_text("slot 只能是 " + "、".join(list(_CLUB_IMAGE_COLUMNS)
                                                     + list(_CLUB_IMAGE_SETTINGS)), is_error=True)
    raw, ctype = _image_from_args(args)
    url = _store_image(raw, ctype, f"media/clubs/{cid}")
    with get_db() as conn:
        with conn.cursor() as cur:
            if slot in _CLUB_IMAGE_COLUMNS:
                _club_write(cur, cid, {slot: url}, {})
            else:
                _club_write(cur, cid, {}, {slot: url})
    label = _CLUB_IMAGE_COLUMNS.get(slot) or _CLUB_IMAGE_SETTINGS[slot]
    return _tool_text(f"已更新分會 #{cid} 的「{label}」：{url}",
                      {"clubId": cid, "slot": slot, "url": url})


# ---- Word export template (clubs.settings.word_template_url) ----

_DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def check_word_template(raw: bytes) -> list:
    """
    Structural check of an uploaded .docx before it becomes a club's template:
    it opens as Word, and its {{marks}} and {{#loop}}…{{/loop}} pairs close.
    The browser runs docxtemplater's own compile for the same purpose
    (app/club/page.js); this is the server-side version for MCP uploads, so a
    broken template is refused here too rather than failing every download.
    Unknown marks are not checked — they print blank, as in the browser.
    """
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
    except Exception:
        return ["這不是可以開啟的 Word（.docx）檔"]
    text = "".join(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", xml))
    errors, stack, pos = [], [], 0
    while True:
        start = text.find("{{", pos)
        stray = text.find("}}", pos)
        if stray != -1 and (start == -1 or stray < start):
            errors.append(f"標記 {text[max(0, stray - 10):stray + 2]} 缺少開頭的 {{{{")
            pos = stray + 2
            continue
        if start == -1:
            break
        end = text.find("}}", start + 2)
        nxt = text.find("{{", start + 2)
        if end == -1 or (nxt != -1 and nxt < end):
            errors.append(f"標記 {text[start:start + 12]} 缺少結尾的 }}}}")
            pos = start + 2
            continue
        tag = text[start + 2:end].strip()
        if tag[:1] in "#^":
            stack.append(tag[1:].strip())
        elif tag[:1] == "/":
            name = tag[1:].strip()
            if not stack:
                errors.append(f"{{{{/{name}}}}} 前面沒有對應的 {{{{#{name}}}}}")
            elif stack[-1] != name:
                errors.append(f"迴圈的開頭與結尾標記不一致（{stack[-1]} / {name}）")
                stack.pop()
            else:
                stack.pop()
        pos = end + 2
    errors += [f"迴圈 {{{{#{n}}}}} 沒有對應的 {{{{/{n}}}}}" for n in stack]
    return errors


def _file_from_args(args: dict, max_bytes: int = 15 * 1024 * 1024) -> bytes:
    """Raw bytes from file / file_url / file_base64 (the image helper's twin)."""
    import base64
    f = args.get("file") if isinstance(args.get("file"), dict) else {}
    url = f.get("download_url") or args.get("file_url")
    if url:
        return _download_image(str(url))
    if args.get("file_base64"):
        b64 = str(args["file_base64"])
        try:
            raw = base64.b64decode(b64[b64.find(",") + 1:] if b64.startswith("data:") else b64)
        except Exception:
            raise HTTPException(status_code=400, detail="file_base64 不是有效的 base64")
        if len(raw) > max_bytes:
            raise HTTPException(status_code=400, detail="檔案太大")
        return raw
    raise HTTPException(status_code=400, detail="請提供 file（檔案）、file_url 或 file_base64 其中一個")


def _tool_set_word_template(caller, args):
    _officer_only(caller)
    cid = _social_scope(caller, int(args["club_id"]))   # a club admin: their own club only
    lang = args.get("lang") or "zh"
    if lang not in ("zh", "en"):
        return _tool_text("lang 只能是 zh（中文場）或 en（英文場）", is_error=True)
    key = "word_template_url_en" if lang == "en" else "word_template_url"
    label = "英文場" if lang == "en" else "中文場"
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT settings->>%s FROM clubs WHERE id=%s", (key, cid))
            row = cur.fetchone()
    if row is None:
        return _tool_text("找不到此分會", is_error=True)
    old_url = row[0]
    if args.get("clear"):
        with get_db() as conn:
            with conn.cursor() as cur:
                _club_write(cur, cid, {}, {key: None})
        _delete_club_file(cid, old_url)
        return _tool_text(f"分會 #{cid} 已移除{label} Word 範本：下載 Word 改用系統預設範本，"
                          f"{label}的 PDF／JPG 改回網頁版型", {"clubId": cid, "lang": lang, "url": None})
    raw = _file_from_args(args)
    errors = check_word_template(raw)
    if errors:
        return _tool_text("範本有錯，沒有存入：\n" + "\n".join(errors), {"errors": errors}, is_error=True)
    obj_key = f"media/clubs/{cid}/{uuid.uuid4().hex}.docx"
    try:
        _store_put(obj_key, raw, _DOCX_TYPE)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="範本上傳雲端失敗，請稍後再試")
    url = _store_url(obj_key)
    with get_db() as conn:
        with conn.cursor() as cur:
            _club_write(cur, cid, {}, {key: url})
    _delete_club_file(cid, old_url)
    return _tool_text(f"已設定分會 #{cid} 的{label} Word 範本：{url}。之後{label}下載 Word、PDF、JPG"
                      "（網頁或 export_agenda）都會用這個版型。", {"clubId": cid, "lang": lang, "url": url})


# ---- the club's agenda templates (議程版型) ----
# Everything is written through save_agenda_templates, the web dialog's own
# endpoint, so names, limits and file clean-up follow one set of rules.

def _agenda_templates(club_key: Optional[str], settings: Optional[dict]) -> list:
    """Every template of a club, the default (id '') first — clubTemplates in lib/clubTemplates.js."""
    st = settings or {}
    return [{"id": "", "name": st.get("agenda_template_name") or "預設版型",
             "template_key": club_key or "standard",
             "word_template_url": st.get("word_template_url"),
             "word_template_url_en": st.get("word_template_url_en")},
            *_extra_agenda_templates(st)]


def _find_agenda_template(templates: list, ref) -> dict:
    ref = str(ref).strip()
    if ref.lower() == "default":
        ref = ""
    for key in ("id", "name"):
        for t in templates:
            if t[key] == ref:
                return t
    raise HTTPException(status_code=400, detail=f"找不到版型「{ref}」，這個分會有："
                                                + "、".join(t["name"] for t in templates))


def _load_agenda_templates(caller: dict, args: dict) -> tuple:
    """(club id, its templates) for the club the call names."""
    cid = _social_scope(caller, args.get("club_id"))
    if cid is None:
        raise HTTPException(status_code=400, detail="系統管理員請指定 club_id（用 list_clubs 查）")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT template_key, settings FROM clubs WHERE id=%s", (cid,))
            row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="找不到此分會")
    return cid, _agenda_templates(row[0], parse_jsonb(row[1]))


def _store_agenda_templates(caller: dict, cid: int, templates: list):
    save_agenda_templates(cid, AgendaTemplatesRequest(default=templates[0], templates=templates[1:]), caller)


def _tool_list_agenda_templates(caller, args):
    cid, templates = _load_agenda_templates(caller, args)
    lines = [f"{t['name']}（id：{t['id'] or 'default'}{'，預設' if not t['id'] else ''}）｜網頁版型 {t['template_key']}｜"
             + ("有 Word 範本" if t.get("word_template_url") or t.get("word_template_url_en") else "沒有 Word 範本")
             for t in templates]
    return _tool_text("\n".join(lines), {"clubId": cid, "templates": [
        {**t, "id": t["id"] or "default", "isDefault": not t["id"]} for t in templates]})


def _tool_save_agenda_template(caller, args):
    _officer_only(caller)
    cid, templates = _load_agenda_templates(caller, args)
    has_file = any(args.get(k) for k in ("file", "file_url", "file_base64"))
    if args.get("template") is not None:
        t = _find_agenda_template(templates, args["template"])
        if not t["id"] and (has_file or args.get("clear_word")):
            return _tool_text("預設版型的 Word 範本分中文場與英文場，請用 set_word_template 設定", is_error=True)
    else:
        if not str(args.get("name") or "").strip():
            return _tool_text("新增版型請給 name；要改現有的版型請給 template（名稱或 id）", is_error=True)
        t = {"id": "t" + uuid.uuid4().hex[:10], "name": "", "template_key": templates[0]["template_key"],
             "word_template_url": None}
        templates.append(t)
    if args.get("name") is not None:
        t["name"] = str(args["name"])
    if args.get("template_key") is not None:
        t["template_key"] = str(args["template_key"])
    if args.get("clear_word"):
        t["word_template_url"] = None
    uploaded = None
    if has_file:
        raw = _file_from_args(args)
        errors = check_word_template(raw)
        if errors:
            return _tool_text("範本有錯，沒有存入：\n" + "\n".join(errors), {"errors": errors}, is_error=True)
        key = f"media/clubs/{cid}/{uuid.uuid4().hex}.docx"
        try:
            _store_put(key, raw, _DOCX_TYPE)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=502, detail="範本上傳雲端失敗，請稍後再試")
        uploaded = t["word_template_url"] = _store_url(key)
    try:
        _store_agenda_templates(caller, cid, templates)
    except Exception:
        _delete_club_file(cid, uploaded)      # refused: don't leave the file behind
        raise
    name = t["name"].strip()
    return _tool_text(f"已儲存版型「{name}」。建立或修改議程時用 template 指定它。",
                      {"clubId": cid, "template": {**t, "name": name, "id": t["id"] or "default"}})


def _tool_delete_agenda_template(caller, args):
    _officer_only(caller)
    cid, templates = _load_agenda_templates(caller, args)
    t = _find_agenda_template(templates, args["template"])
    if not t["id"]:
        return _tool_text("預設版型不能刪除", is_error=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM agendas WHERE club_id=%s AND data->>'templateId'=%s", (cid, t["id"]))
            used = cur.fetchone()[0]
    _store_agenda_templates(caller, cid, [x for x in templates if x is not t])
    return _tool_text(f"已刪除版型「{t['name']}」" + (f"，原本使用它的 {used} 份議程改用預設版型" if used else ""),
                      {"clubId": cid, "deleted": t["id"], "agendasAffected": used})


# ---- the club's own meeting roles (clubs.settings.custom_roles) ----

def _tool_set_custom_roles(caller, args):
    """
    Replace the club's own roles. Ids are kept for roles given with one —
    a meeting's assignment lives at agendas.data.customRoles[id], so keeping
    the id is what keeps who was assigned when a role is renamed.
    """
    _officer_only(caller)
    cid = _social_scope(caller, int(args["club_id"]))   # a club admin: their own club only
    roles, seen = [], set()
    for r in args.get("roles") or []:
        zh = str(r.get("zh") or "").strip()[:30]
        if not zh:
            continue
        rid = str(r.get("id") or "").strip()
        if not re.fullmatch(r"r[a-z0-9]{3,20}", rid) or rid in seen:
            rid = "r" + uuid.uuid4().hex[:10]
        seen.add(rid)
        roles.append({"id": rid, "zh": zh, "en": str(r.get("en") or "").strip()[:60]})
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE clubs SET settings = COALESCE(settings,'{}'::jsonb)"
                        " || jsonb_build_object('custom_roles', %s::jsonb) WHERE id=%s",
                        (json.dumps(roles), cid))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="找不到此分會")
    names = "、".join(r["zh"] for r in roles) or "（無）"
    return _tool_text(f"分會 #{cid} 的自訂角色：{names}。在 assign_roles 用 custom_<id> 排人。",
                      {"clubId": cid, "roles": roles})


# ---- governed posts (PostGenerator engine) ----

def _governed_target(caller, args):
    """(post or None, agenda_id, kind, options) for start_post / submit_post / generate_copy."""
    post = None
    if args.get("post_id"):
        with get_db() as conn:
            with conn.cursor() as cur:
                post = _social_row(_load_social_post(cur, int(args["post_id"]), caller))
    kind = args.get("kind") or (post or {}).get("kind")
    agenda_id = args.get("agenda_id") or (post or {}).get("agendaId")
    if kind not in _GOVERNED_KINDS or not agenda_id:
        raise HTTPException(status_code=400,
                            detail="受控生成只用在例會宣傳（promo）與例會回顧（recap），而且要綁定一場例會")
    try:
        opts = GovernedOptions.model_validate({
            "host_highlight": args.get("host_highlight") or "",
            "role_notes": args.get("role_notes") or {},
            "tuning": {k: v for k, v in (args.get("tuning") or {}).items() if isinstance(v, str)},
            "poster": args.get("poster", True) is not False,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"選項不正確：{e}")
    return post, int(agenda_id), kind, opts


def _governed_context(caller, agenda_id, kind, opts, brief=""):
    from api._postgen.service import GenerationService
    with get_db() as conn:
        with conn.cursor() as cur:
            club_id, preq = _governed_request(cur, agenda_id, caller, kind, brief, opts)
            if caller["role"] != "system_admin" and club_id != caller["club_id"]:
                raise HTTPException(status_code=403, detail="無權存取其他分會的資料")
            profile = _post_profile(cur, club_id)
    svc = GenerationService(None, profile, key_source="mcp", model="（你的 AI）")
    return svc, svc.begin(preq)


def _tool_start_post(caller, args):
    _officer_only(caller)
    _post, agenda_id, kind, opts = _governed_target(caller, args)
    svc, ctx = _governed_context(caller, agenda_id, kind, opts, args.get("brief") or "")
    prompt = svc.story_prompt(ctx)
    notes = [n.text for n in ctx.input_notes if n.severity in ("crit", "warn")]
    text = ("請你（AI 助理）依下面的寫作規則與資料，寫出這則貼文的「可變段落」，"
            "然後呼叫 submit_post，把結果放在 content（格式見 content_schema）。\n"
            "日期、地點、費用、人名、連結由系統照資料印出，你只寫文案段落；寫了也不會被採用。\n\n"
            f"=== 寫作規則（system）===\n{prompt.system}\n\n=== 本次資料與任務（user）===\n{prompt.user}")
    if notes:
        text += "\n\n=== 系統註記（請一併告訴使用者）===\n" + "\n".join(f"- {n}" for n in notes)
    return _tool_text(text, {"agendaId": agenda_id, "kind": kind,
                             "content_schema": prompt.tool["input_schema"], "notes": notes})


def _tool_submit_post(caller, args):
    _officer_only(caller)
    post, agenda_id, kind, opts = _governed_target(caller, args)
    content = args.get("content")
    if not isinstance(content, dict):
        return _tool_text("content 必須是依 start_post 的 content_schema 寫成的物件", is_error=True)
    svc, ctx = _governed_context(caller, agenda_id, kind, opts, args.get("brief") or "")
    cc = svc.parse(ctx, content)
    fb_text, checks = svc.render_and_check(ctx, cc)
    resp = svc.finish(ctx, cc, fb_text, checks)
    if resp.blocked:
        crit = [n.text for n in resp.compliance_notes if n.severity == "crit"]
        return _tool_text("品質檢查沒過，沒有存檔。請依下列原因修改後再交（若是資料缺漏，"
                          "請使用者先補議程或貼文品牌設定）：\n" + "\n".join(f"- {c}" for c in crit),
                          {"blocked": True, "reasons": crit}, is_error=True)
    platforms = list(SOCIAL_PLATFORMS)
    saved = _store_governed_result(svc, ctx, cc, resp, caller, (post or {}).get("id"),
                                   agenda_id, kind, platforms, "mcp")
    ai = saved["governance"].get("aiWrittenHighlights") or []
    text = (f"已存成貼文 #{saved['id']}（待核可）。請使用者到網頁的社群發文頁檢查並按「核可」，"
            "核可後才能發布或下載海報。")
    if ai:
        text += "\n這些角色的描述是 AI 依職責補寫的，核可時要逐一確認：" + "、".join(ai)
    return _tool_text(text + "\n\nFacebook 版：\n" + (saved["variants"].get("facebook") or {}).get("text", ""),
                      {"post": saved})


def _tool_get_post_prefs(caller, args):
    cid = _prefs_scope(caller, args.get("club_id") or caller["club_id"])
    out = get_post_prefs(cid, caller)
    return _tool_text(json.dumps(out, ensure_ascii=False, indent=1), out)


def _tool_update_post_prefs(caller, args):
    _officer_only(caller)
    cid = _prefs_scope(caller, args.get("club_id") or caller["club_id"])
    out = update_post_prefs(cid, dict(args.get("prefs") or {}), caller)
    return _tool_text("已更新貼文品牌設定：" + "、".join((args.get("prefs") or {}).keys()), out)


def _tool_list_post_templates(caller, args):
    rows = list_post_templates(args.get("club_id") or caller["club_id"], caller)
    lines = [f"{t['id']}｜{t['name']}｜{'回顧' if t['use'] == 'POST_REVIEW' else '宣傳'}"
             f"｜{'內建' if t['source'] == 'builtin' else ('分會上傳' + ('' if t['enabled'] else '（停用）'))}"
             for t in rows]
    return _tool_text("\n".join(lines) or "沒有模板", {"templates": rows})


def _tool_review_post(caller, args):
    """
    The human review gate, from an assistant. Same rules as the web panel
    (review_social_post): a blocked draft cannot be approved, and every role
    the AI wrote without notes must be named in `confirmed`. Behind the
    `publish` scope — approving is what lets a post go out.
    """
    _officer_only(caller)
    req = ReviewRequest(action=args.get("action") or "", confirmed=args.get("confirmed") or [],
                        note=args.get("note") or "")
    post = review_social_post(int(args["post_id"]), req, caller)
    label = {"approved": "已核可，可以發布了", "rejected": "已退回", "pending": "已改回待核可"}
    return _tool_text(f"貼文 #{post['id']} {label.get(post['reviewState'], post['reviewState'])}",
                      {"post": post})


def _tool_upload_post_template(caller, args):
    _officer_only(caller)
    import tempfile
    cid = _prefs_scope(caller, args.get("club_id") or caller["club_id"])
    raw = _file_from_args(args, max_bytes=30 * 1024 * 1024)
    fd, path = tempfile.mkstemp(suffix=".pptx")
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)

    def store():
        key = f"media/clubs/{cid}/{uuid.uuid4().hex}.pptx"
        _store_put(key, raw, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        return _store_url(key)

    try:
        row = _add_post_template(cid, args.get("use") or "", path, store, args.get("name") or "",
                                 args.get("style") or [], args.get("role_slots_per_page") or 4,
                                 args.get("enabled", True) is not False, caller["username"])
    finally:
        os.remove(path)
    warn = f"（注意：{'；'.join(row['warnings'])}）" if row["warnings"] else ""
    return _tool_text(f"已加入海報模板「{row['name']}」（{row['id']}）{warn}", row)


def _tool_update_post_template(caller, args):
    _officer_only(caller)
    fields = {k: args[k] for k in ("name", "style", "enabled") if k in args}
    row = update_post_template(str(args["template_id"]), fields, caller)
    return _tool_text(f"已更新模板「{row['name']}」（{'啟用' if row['enabled'] else '停用'}）", row)


def _tool_delete_post_template(caller, args):
    _officer_only(caller)
    delete_post_template(str(args["template_id"]), caller)
    return _tool_text(f"已刪除模板 {args['template_id']}", {"ok": True})


def _tool_make_post_poster(caller, args):
    _officer_only(caller)
    with get_db() as conn:
        with conn.cursor() as cur:
            post = _social_row(_load_social_post(cur, int(args["post_id"]), caller))
    out = _build_poster(post, post["clubId"], PosterRequest(
        template_id=args.get("template_id") or "",
        photos=args.get("photos"), role_photos=args.get("role_photos")))
    placed = len(out["photos"]) + len(out["rolePhotos"])
    return _tool_text(f"已產生「{out['templateName']}」海報（可編輯 PPTX，放了 {placed} 張照片）：{out['url']}",
                      out)


def _tool_set_post_poster_photo(caller, args):
    """One poster frame at a time — the web page's 上傳照片 / 移除 buttons."""
    _officer_only(caller)
    with get_db() as conn:
        with conn.cursor() as cur:
            post = _social_row(_load_social_post(cur, int(args["post_id"]), caller))
    slot, role = args.get("slot") or "", (args.get("role") or "").strip()
    if bool(slot) == bool(role):
        return _tool_text("slot（PHOTO_HOST／PHOTO_GROUP）與 role（角色姓名）要給其中一個", is_error=True)
    if slot and slot not in ("PHOTO_HOST", "PHOTO_GROUP"):
        return _tool_text("slot 只能是 PHOTO_HOST（宣傳的主持人照）或 PHOTO_GROUP（回顧的團體照）",
                          is_error=True)
    roles = {r.get("name") for r in ((post["governance"].get("request") or {}).get("roles") or [])}
    if role and role not in roles:
        return _tool_text("這則貼文的回顧角色裡沒有「" + role + "」。可用的姓名："
                          + ("、".join(sorted(n for n in roles if n)) or "（沒有角色；角色人像只用在回顧）"),
                          is_error=True)
    saved = post["governance"].get("posterPhotos") or {}
    photos, role_photos = dict(saved.get("photos") or {}), dict(saved.get("rolePhotos") or {})
    bucket, key = (photos, slot) if slot else (role_photos, role)
    if args.get("clear"):
        bucket.pop(key, None)
        url = ""
    else:
        raw, ctype = _image_from_args(args)
        url = _store_image(raw, ctype, f"media/clubs/{post['clubId']}/poster-photos")
        bucket[key] = url
    _save_poster_photos(post["id"], photos, role_photos)
    what = {"PHOTO_HOST": "主持人照", "PHOTO_GROUP": "團體照"}.get(slot) or f"{role} 的人像"
    return _tool_text(f"已{'移除' if not url else '設定'}貼文 #{post['id']} 海報的{what}"
                      "（只用在 PPTX 海報，不會加到貼文圖片、也不會發布）。用 make_post_poster 產生海報。",
                      {"postId": post["id"], "photos": photos, "rolePhotos": role_photos})


def _tool_download_post_template(caller, args):
    """A template's .pptx as a link — to start a new design from a built-in one."""
    rows = list_post_templates(args.get("club_id") or caller["club_id"], caller)
    tpl = next((t for t in rows if t["id"] == args.get("template_id")), None)
    if not tpl:
        return _tool_text("找不到這個模板（用 list_post_templates 查 id）", is_error=True)
    from api._postgen.modules.template_selector import pptx_registry
    if tpl["source"] == "builtin":
        builtin = next(t for t in pptx_registry.list_templates([]) if t["id"] == tpl["id"])
        with open(pptx_registry.template_path(builtin), "rb") as fh:
            data = fh.read()
        cid = args.get("club_id") or caller["club_id"]
        key = f"media/clubs/{cid}/templates/{uuid.uuid4().hex[:12]}/{tpl['id']}.pptx"
        _store_put(key, data, (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"))
        url = _store_url(key)
    else:
        url = tpl.get("fileUrl") or ""
    if not url:
        return _tool_text("這個模板沒有檔案可以下載", is_error=True)
    return _tool_text(f"「{tpl['name']}」的 PPTX（任何拿到連結的人都能開啟）：{url}\n"
                      "改版面與配色時，{{標記}} 與照片框名稱（PHOTO_*）請保留原樣。",
                      {"templateId": tpl["id"], "url": url})


# ---- badges (machines) ----

def _tool_list_machines(caller, args):
    _officer_only(caller)
    rows = list_machines(args.get("club_id"), caller)
    lines = [f"#{m['id']} {m['name'] or m['serial']}｜{m['status']}｜"
             f"{(m['nameZh'] or m['nameEn'] or m['username']) if m['username'] else '未綁定'}"
             f"{'' if m['bindingValid'] or not m['username'] else '（已不在分會，名牌不顯示）'}"
             f"{'｜原因 ' + m['statusReason'] if m['status'] in ('disabled', 'retired') and m['statusReason'] else ''}"
             for m in rows]
    return _tool_text("\n".join(lines) or "這個分會還沒有機台", {"machines": rows})


def _tool_pair_machine(caller, args):
    # pair_machine's role check is a FastAPI dependency, which a direct call skips.
    _officer_only(caller)
    out = pair_machine(MachinePairRequest(**{k: v for k, v in args.items()
                                             if k in MachinePairRequest.model_fields}), caller)
    return _tool_text("已配對，名牌下次更新時會顯示該會員", out)


def _check_machine_reason(args):
    if args.get("reason") is not None and not re.fullmatch(_MACHINE_REASON, str(args["reason"])):
        raise HTTPException(status_code=400, detail="reason 要是大寫英文代碼，例如 DEVICE_LOST")
    if len(str(args.get("description") or "")) > 500:
        raise HTTPException(status_code=400, detail="description 最多 500 字")


def _tool_retire_machine(caller, args):
    """
    Two steps, because it cannot be undone: without confirm_serial it only
    says what would be retired; the serial has to come back to go ahead.
    """
    _officer_only(caller)
    if not args.get("reason"):
        raise HTTPException(status_code=400, detail="請給 reason，例如 DEVICE_REPLACED、DAMAGED、DECOMMISSIONED")
    _check_machine_reason(args)
    mid = int(args["machine_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            _load_machine_for(cur, mid, caller)
            cur.execute("SELECT serial, name, status FROM machines WHERE id=%s", (mid,))
            serial, name, status = cur.fetchone()
    if status == "retired":
        return _tool_text(f"機台 #{mid}（{serial}）已經除役了", is_error=True)
    if args.get("confirm_serial") != serial:
        # In the structured result too: some clients (Claude Code) show the
        # model only that, and this warning must reach it.
        message = (f"還沒有除役。即將除役機台 #{mid}：{name or '未命名'}（序號 {serial}）。"
                   "憑證會全部撤銷，同一台裝置不能再註冊，而且無法復原。"
                   f"請先取得使用者明確同意，再帶 confirm_serial: \"{serial}\" 呼叫一次。")
        return _tool_text(message, {"needsConfirmation": True, "message": message,
                                    "machineId": mid, "serial": serial, "name": name or ""})
    out = _device_lifecycle(str(mid), "retire", DeviceLifecycleRequest(
        reason=args["reason"], description=args.get("description")), caller)
    return _tool_text(f"已除役機台 #{mid}（{serial}）", {**out, "credentialsRevoked": True})


def _tool_update_machine(caller, args):
    _officer_only(caller)
    _check_machine_reason(args)
    fields = {k: v for k, v in args.items() if k in MachineUpdateRequest.model_fields}
    out = update_machine(int(args["machine_id"]), MachineUpdateRequest(**fields), caller)
    return _tool_text(f"已更新機台 #{args['machine_id']}（狀態：{out['status']}）", out)


# ------------------------------------------------------------------ my badge, activities, Pathways
# Handlers call the web endpoints' own functions. Their role checks are FastAPI
# dependencies, which a direct call skips — hence _officer_only first.

def _req(model, **fields):
    """A request body built from a tool call; a bad value is the model's to fix, not a crash."""
    try:
        return model(**fields)
    except ValueError as e:
        first = e.errors()[0] if hasattr(e, "errors") else {}
        where = ".".join(str(x) for x in first.get("loc", ()))
        raise HTTPException(status_code=400, detail=f"參數不正確：{where} {first.get('msg', e)}".strip())


def _needs_confirm(message: str, **extra) -> dict:
    """First step of something that cannot be undone. In the structured result
    too: some clients show the model only that."""
    return _tool_text(message, {"needsConfirmation": True, "message": message, **extra})


def _tool_get_my_badge(caller, args):
    badge = get_my_badge(caller)["badge"]
    if not badge:
        return _tool_text("你目前沒有綁定名牌", {"badge": None})
    return _tool_text(json.dumps(badge, ensure_ascii=False, indent=1), {"badge": badge})


def _tool_update_my_badge(caller, args):
    badge = get_my_badge(caller)["badge"]
    if not badge:
        raise HTTPException(status_code=404, detail="你目前沒有綁定名牌，請聯絡分會幹部")
    fields = args.get("fields") or {}
    unknown = set(fields) - set(BadgeProfile.model_fields)
    if unknown or not fields:
        raise HTTPException(status_code=400, detail="fields 可用的欄位：" + "、".join(BadgeProfile.model_fields))
    profile = {**badge["profile"], **fields}
    out = update_my_badge(_req(BadgeProfileRequest, revision=badge["revision"], profile=profile), caller)
    return _tool_text(f"已更新名牌內容（第 {out['revision']} 版，傳送狀態：{out['status']}）", out)


def _tool_resend_badge(caller, args):
    _officer_only(caller)
    out = resend_badge_profile(str(int(args["machine_id"])), caller)
    return _tool_text(f"已重新傳送名牌內容（狀態：{out['status']}）", out)


def _tool_list_activities(caller, args):
    _officer_only(caller)
    rows = list_activities(args.get("club_id"), caller)
    return _tool_text("\n".join(f"{a['activityId']} {a['name']}｜{a['status']}｜{a['clubName'] or '跨分會'}"
                                f"｜報到 {a['checkedIn']}/{a['participants']}" for a in rows) or "還沒有活動",
                      {"activities": rows})


def _tool_get_activity(caller, args):
    _officer_only(caller)
    act = get_activity(args["activity_id"], caller)
    return _tool_text(json.dumps(act, ensure_ascii=False, indent=1), act)


def _tool_save_activity(caller, args):
    _officer_only(caller)
    aid, name, status = args.get("activity_id"), args.get("name"), args.get("status")
    if not aid:
        if not name:
            raise HTTPException(status_code=400, detail="新增活動要給 name")
        create = _req(ActivityCreateRequest, name=name, club_id=args.get("club_id"))
        change = _req(ActivityUpdateRequest, status=status) if status else None
        aid = create_activity(create, caller)["activityId"]
        if change:
            update_activity(aid, change, caller)
        return _tool_text(f"已建立活動 {aid}「{name}」", {"activityId": aid})
    update_activity(aid, _req(ActivityUpdateRequest, name=name, status=status), caller)
    return _tool_text(f"已更新活動 {aid}", {"activityId": aid})


def _tool_delete_activity(caller, args):
    _officer_only(caller)
    act = get_activity(args["activity_id"], caller)
    if args.get("confirm_name") != act["name"]:
        return _needs_confirm(
            f"還沒有刪除。即將刪除活動「{act['name']}」：{len(act['participants'])} 位參加者、分組和抽選紀錄都會刪除，無法復原。"
            f"請先取得使用者明確同意，再帶 confirm_name: \"{act['name']}\" 呼叫一次。", activityId=act["activityId"])
    delete_activity(args["activity_id"], caller)
    return _tool_text(f"已刪除活動「{act['name']}」", {"activityId": act["activityId"]})


def _tool_save_activity_group(caller, args):
    _officer_only(caller)
    aid, gid = args["activity_id"], args.get("group_id")
    if args.get("delete"):
        if not gid:
            raise HTTPException(status_code=400, detail="刪除組別要給 group_id")
        delete_group(aid, gid, caller)
        return _tool_text("已刪除組別（子組別一併刪除，組員留在活動裡）", {"groupId": gid})
    req = _req(GroupRequest, name=args.get("name") or "", parentId=args.get("parent_id"))
    if gid:
        rename_group(aid, gid, req, caller)
    else:
        gid = create_group(aid, req, caller)["groupId"]
    return _tool_text(f"已儲存組別 {gid}「{req.name}」", {"groupId": gid})


def _tool_update_activity_people(caller, args):
    _officer_only(caller)
    aid, done = args["activity_id"], []
    names = args.get("usernames") or []
    act = get_activity(aid, caller)
    here = {p["username"]: p["participantId"] for p in act["participants"]}
    if args.get("add"):
        new = [n for n in names if n not in here]
        if new:
            out = add_participants(aid, _req(ParticipantsAddRequest, usernames=new), caller)
            done.append(f"加入 {out['added']} 人")
            here = {p["username"]: p["participantId"] for p in get_activity(aid, caller)["participants"]}
    missing = [n for n in names if n not in here]
    if missing or not names:
        raise HTTPException(status_code=400, detail="這些人不在活動裡（要加入請帶 add: true）：" + "、".join(missing)
                            if missing else "請給 usernames")
    ids = [here[n] for n in names]
    if args.get("remove"):
        for pid in ids:
            remove_participant(aid, pid, caller)
        return _tool_text(f"已移出 {len(ids)} 人", {"activityId": aid, "removed": len(ids)})
    change = {}
    if args.get("checked_in") is not None:
        change["checkedIn"] = args["checked_in"]
        done.append("標記報到" if args["checked_in"] else "取消報到")
    if args.get("group_id") is not None:
        change["groupId"] = args["group_id"] or None
        done.append("調整組別")
    if change:
        update_participants(aid, _req(ParticipantsUpdateRequest, participantIds=ids, **change), caller)
    return _tool_text(f"{len(ids)} 人：" + ("、".join(done) or "沒有變動"), {"activityId": aid, "people": len(ids)})


def _tool_draw_activity(caller, args):
    _officer_only(caller)
    seconds = int(args.get("seconds") or 10)
    request_id = args.get("request_id") or uuid.uuid4().hex
    out = badge_command(_req(BadgeCommandRequest, requestId=request_id, activityId=args["activity_id"],
                             groupId=args.get("group_id"), commandType="HIGHLIGHT_BADGE",
                             parameters={"durationMs": seconds * 1000, "intervalMs": 250}), caller)
    who = next((p for p in get_activity(args["activity_id"], caller)["participants"]
                if p["participantId"] == out["participantId"]), {})
    name = " ".join(x for x in (who.get("nameZh"), who.get("nameEn")) if x) or who.get("username", "")
    return _tool_text(f"抽到 {name}，已通知名牌亮燈 {seconds} 秒（狀態：{out['status']}）",
                      {**out, "name": name, "requestId": request_id})


def _tool_get_pathways(caller, args):
    cat = get_pathways(caller)
    q = (args.get("search") or "").strip().lower()
    if q:
        cat = {**cat, "projects": [p for p in cat["projects"] if q in f"{p['en']} {p['zh']}".lower()],
               "paths": [p for p in cat["paths"] if q in f"{p['code']} {p['en']} {p['zh']}".lower()]}
    return _tool_text(json.dumps(cat, ensure_ascii=False), cat)


def _tool_update_pathways(caller, args):
    """Merge into the catalog: the web page's PUT replaces all of it, which is too much to ask of a model."""
    if caller["role"] != "system_admin":
        raise HTTPException(status_code=403, detail="需要系統管理員權限")
    cat, notes = get_pathways(caller), []
    for p in args.get("projects") or []:
        now = next((x for x in cat["projects"] if x["en"].lower() == str(p.get("en") or "").strip().lower()), None)
        fields = {k: v for k, v in p.items() if k in PathwayProjectItem.model_fields and k not in ("id", "en") and v is not None}
        if now is None:
            if not args.get("create"):
                raise HTTPException(status_code=400, detail=f"沒有專案「{p.get('en')}」。要新增請帶 create: true")
            cat["projects"].append({"id": None, "en": p.get("en"), **fields})
            notes.append(f"新增專案 {p.get('en')}")
        else:
            now.update(fields)
            notes.append(f"更新專案 {now['en']}")
    for p in args.get("paths") or []:
        now = next((x for x in cat["paths"] if x["code"] == str(p.get("code") or "").strip().upper()), None)
        fields = {k: v for k, v in p.items() if k in PathwayItem.model_fields and k not in ("code", "required") and v is not None}
        if now is None:
            if not args.get("create"):
                raise HTTPException(status_code=400, detail=f"沒有路徑「{p.get('code')}」。要新增請帶 create: true")
            now = {"code": p.get("code"), "required": {}}
            cat["paths"].append(now)
        now.update(fields)
        now["required"] = {**now["required"], **(p.get("required") or {})}      # by level
        notes.append(f"更新路徑 {now['code']}")
    for key, label in (("electives", "選修清單"), ("education", "教育系列"), ("roles", "會議角色")):
        if args.get(key):
            cat[key] = {**cat[key], **args[key]}
            notes.append(f"更新{label}第 {'、'.join(args[key])} 級")
    if not notes:
        raise HTTPException(status_code=400, detail="沒有要修改的內容")
    put_pathways(_req(PathwayCatalogRequest, **cat), caller)
    return _tool_text("\n".join(notes), {"changes": notes})


# ------------------------------------------------------------------ member accounts
# Passwords stay out: resetting one is for the web page. New accounts get a
# random temporary password that must be changed at the first sign-in.
def _account(caller, username: str, club_id: Optional[int] = None) -> dict:
    for u in list_users(club_id, caller):
        if u["username"] == username:
            return u
    raise HTTPException(status_code=404, detail="找不到這個帳號，或不在你管理的分會（用 list_accounts 查）")


def _full_name(u: dict) -> str:
    return " ".join(x for x in (u.get("nameZh"), u.get("nameEn")) if x) or u["username"]


def _tool_list_accounts(caller, args):
    _officer_only(caller)
    rows = list_users(args.get("club_id"), caller)
    if args.get("pending"):
        rows = [u for u in rows if u["status"] == "pending"]
    if args.get("missing_email"):
        rows = [u for u in rows if not u["email"]]
    keep = ("username", "nameEn", "nameZh", "role", "level", "status", "email", "microsoftLinked", "memberships")
    rows = [{k: u[k] for k in keep} for u in rows]
    return _tool_text("\n".join(
        f"{u['username']}｜{_full_name(u)}｜{u['level']}｜{_ROLE_NAMES.get(u['role'], u['role'])}"
        f"｜{u['email'] or '沒有 Email'}{'｜待審核' if u['status'] == 'pending' else ''}" for u in rows) or "（沒有帳號）",
        {"accounts": rows})


def _tool_create_members(caller, args):
    import secrets
    _officer_only(caller)
    password = secrets.token_urlsafe(9)
    out = create_users_bulk(_req(BulkMemberRequest, club_id=args.get("club_id"), default_password=password,
                                 members=[{"name_zh": m.get("name_zh") or "", "name_en": m.get("name_en") or "",
                                           "level": m.get("level") or "TM"} for m in args.get("members") or []]), caller)
    made = [r for r in out["results"] if r["ok"]]
    lines = [f"{r['nameZh']}：{'帳號 ' + r['username'] if r['ok'] else '失敗，' + r['error']}" for r in out["results"]]
    if made:
        lines.append(f"臨時密碼：{password}（首次登入必須更改，請只交給本人）")
    return _tool_text("\n".join(lines) or "沒有要建立的會員",
                      {"results": out["results"], **({"temporaryPassword": password} if made else {})}, is_error=not made)


def _tool_update_member(caller, args):
    _officer_only(caller)
    now = _account(caller, args["username"], args.get("club_id"))
    fields = {k: args[k] for k in ("name_en", "name_zh", "level", "email", "role") if args.get(k) is not None}
    if not fields:
        raise HTTPException(status_code=400, detail="沒有要修改的欄位")
    if caller["role"] == "club_admin":       # this path of the endpoint writes all three
        fields = {"name_en": now["nameEn"], "name_zh": now["nameZh"], "level": now["level"], **fields}
    elif "role" in fields and len(now["memberships"]) > 1:
        raise HTTPException(status_code=400, detail="這位屬於多個分會，請用 set_member_clubs 指定各分會的角色")
    update_user(args["username"], _req(UserUpdateRequest, **fields), caller)
    return _tool_text(f"已更新 {_full_name(now)}（{args['username']}）", {"username": args["username"]})


def _tool_approve_member(caller, args):
    _officer_only(caller)
    who = _account(caller, args["username"])
    fields = {k: args[k] for k in ("role", "club_id") if args.get(k) is not None}
    if fields and caller["role"] != "system_admin":
        raise HTTPException(status_code=403, detail="只有系統管理員可以在核准時指定角色或分會")
    approve_user(args["username"], _req(ApproveRequest, **fields), caller)
    return _tool_text(f"已核准 {_full_name(who)}（{args['username']}）", {"username": args["username"]})


def _tool_remove_member(caller, args):
    """Turns down a pending registration, or takes a member out."""
    _officer_only(caller)
    username = args["username"]
    who = _account(caller, username)
    pending = who["status"] == "pending"
    if args.get("confirm_username") != username:
        what = ("拒絕並刪除這筆註冊申請" if pending else
                "永久刪除這個帳號（所有分會）" if caller["role"] == "system_admin" else
                "把這位移出你的分會；如果這是他唯一的分會，帳號會一併刪除")
        return _needs_confirm(f"還沒有執行。{_full_name(who)}（{username}）：即將{what}，無法復原。"
                              f"請先取得使用者明確同意，再帶 confirm_username: \"{username}\" 呼叫一次。", username=username)
    out = reject_user(username, caller) if pending else delete_user(username, caller)
    return _tool_text(f"已{'拒絕' if pending else '移除'} {_full_name(who)}（{username}）", {**out, "username": username})


def _tool_add_club_member(caller, args):
    _officer_only(caller)
    cid = _email_club(caller, args.get("club_id"))
    out = add_club_member(cid, _req(AddMemberRequest, who=args["who"], role=args.get("role") or "club_member"), caller)
    return _tool_text(f"已把 {_full_name(out)} 加進分會", out)


def _tool_set_member_clubs(caller, args):
    if caller["role"] != "system_admin":
        raise HTTPException(status_code=403, detail="需要系統管理員權限")
    wanted = args.get("memberships") or []
    if not wanted:
        raise HTTPException(status_code=400, detail="至少要留一個分會；要移除帳號請用 remove_member")
    set_memberships(args["username"], _req(MembershipsRequest, memberships=wanted), caller)
    return _tool_text(f"已設定 {args['username']} 的所屬分會", {"username": args["username"], "memberships": wanted})


# ------------------------------------------------------------------ email
def _email_summary(m: dict) -> str:
    c = m["counts"]
    return (f"#{m['id']} {m['subject'] or '（沒有主旨）'}｜{m['status']}"
            + (f"｜寄出 {c.get('sent', 0)}/{c['total']}，點擊 {c['clicked']}，失敗 {c.get('failed', 0)}，"
               f"不確定 {c.get('unknown', 0)}" if c["total"] else "")
            + (f"｜排程 {m['scheduledAt']}" if m["status"] == "scheduled" else "") + (f"｜{m['error']}" if m["error"] else ""))


def _tool_list_emails(caller, args):
    _officer_only(caller)
    rows = list_emails(args.get("club_id"), caller)[:min(int(args.get("limit") or 20), 100)]
    return _tool_text("\n".join(_email_summary(m) for m in rows) or "還沒有信件", {"emails": rows})


def _tool_get_email(caller, args):
    _officer_only(caller)
    m = get_email(int(args["email_id"]), caller)
    with get_db() as conn:
        with conn.cursor() as cur:
            brand = _email_brand(_email_settings(cur, m["clubId"]))
    _, text = _mail.render(m["subject"], m["preheader"], m["blocks"], m["design"], brand)
    m["problems"] = _mail.problems(m["subject"], m["blocks"])
    return _tool_text(f"{_email_summary(m)}\n\n{text}"
                      + ("\n\n寄出前要處理：" + "；".join(m["problems"]) if m["problems"] and m["status"] == "draft" else ""), m)


_EMAIL_FIELDS = ("subject", "preheader", "agenda_id", "blocks", "design", "audience")


def _tool_create_email(caller, args):
    _officer_only(caller)
    fields = {k: args[k] for k in _EMAIL_FIELDS if args.get(k) is not None}
    if "blocks" in fields:
        _mail_bad(_mail.clean_blocks, fields["blocks"])       # before a row is made
    if "design" in fields:
        _mail_bad(_mail.clean_design, fields["design"])
    change = _req(EmailUpdateRequest, **fields)
    new = create_email(_req(EmailCreateRequest, **{k: args[k] for k in EmailCreateRequest.model_fields
                                                   if args.get(k) is not None}), caller)["id"]
    if fields:
        update_email(new, change, caller)
    return _tool_get_email(caller, {"email_id": new})


def _tool_update_email(caller, args):
    _officer_only(caller)
    fields = {k: args[k] for k in _EMAIL_FIELDS if args.get(k) is not None}
    if not fields:
        raise HTTPException(status_code=400, detail="沒有要修改的欄位")
    update_email(int(args["email_id"]), _req(EmailUpdateRequest, **fields), caller)
    return _tool_get_email(caller, args)


def _tool_delete_email(caller, args):
    _officer_only(caller)
    delete_email(int(args["email_id"]), caller)
    return _tool_text(f"已刪除信件 #{args['email_id']}", {"emailId": int(args["email_id"])})


def _tool_send_test_email(caller, args):
    _officer_only(caller)
    out = send_test_email(int(args["email_id"]), _req(EmailTestRequest, to=args.get("to")), caller)
    return _tool_text(f"測試信已寄到 {out['to']}", out)


def _tool_send_email(caller, args):
    """Two steps: the first says who would get what; its code has to come back to send."""
    _officer_only(caller)
    eid = int(args["email_id"])
    when = _parse_when(args.get("scheduled_at"))
    if not args.get("confirm"):
        mail, check = get_email(eid, caller), email_preflight(eid, caller)
        if mail["status"] != "draft":
            raise HTTPException(status_code=409, detail="這封信已經寄出或排程了")
        if check["problems"]:
            return _tool_text("還不能寄出：" + "；".join(check["problems"]), {"problems": check["problems"]}, is_error=True)
        names = "、".join(p["name"] or p["email"] for p in check["recipients"][:15])
        return _needs_confirm(
            f"還沒有寄出。主旨「{mail['subject']}」，寄件人 {check['senderName']} <{check['sender']}>，"
            f"{'排程 ' + _iso(when) if when else '立即寄出'}，共 {check['count']} 位收件人：{names}"
            f"{' 等' if check['count'] > 15 else ''}。寄出後無法收回。"
            f"請把主旨、全文、人數給使用者看過並取得明確同意，再帶 confirm: \"{check['confirm']}\" 呼叫一次。",
            emailId=eid, count=check["count"], confirm=check["confirm"])
    out = send_email(eid, _req(EmailSendRequest, confirm=args["confirm"], scheduled_at=args.get("scheduled_at")), caller)
    return _tool_text(f"信件 #{eid} 已{'排程在 ' + out['scheduledAt'] if when else '開始'}寄送，共 {out['count']} 人。用 get_email 看進度。", out)


def _tool_control_email(caller, args):
    _officer_only(caller)
    out = email_action(int(args["email_id"]), _req(EmailActionRequest, action=args["action"]), caller)
    return _tool_text(f"信件 #{args['email_id']} 目前狀態：{out['status']}", out)


def _tool_list_email_contacts(caller, args):
    _officer_only(caller)
    out = list_email_contacts(args.get("club_id"), caller)
    tag = args.get("tag")
    if tag:
        out["contacts"] = [c for c in out["contacts"] if tag in c["tags"]]
    m = out["members"]
    return _tool_text("\n".join(
        [f"會員 {m['total']} 人，{m['withEmail']} 人有 Email，{m['unsubscribed']} 人已退訂。來賓名單 {len(out['contacts'])} 人："]
        + [f"#{c['id']} {c['name'] or '（沒有名字）'} <{c['email']}>{'｜' + '、'.join(c['tags']) if c['tags'] else ''}"
           f"{'｜已退訂' if c['unsubscribed'] else ''}" for c in out["contacts"]]), out)


def _tool_save_email_contacts(caller, args):
    _officer_only(caller)
    out = save_email_contacts(_req(ContactsRequest, club_id=args.get("club_id"), contacts=args.get("contacts") or [],
                                   source=args.get("source") or "", consent=args.get("consent") is True), caller)
    return _tool_text(f"新增 {out['added']} 人、更新 {out['updated']} 人"
                      + (f"；格式不正確：{'、'.join(out['invalid'])}" if out["invalid"] else "")
                      + (f"；其中 {out['unsubscribed']} 人先前已退訂，不會收到信" if out["unsubscribed"] else ""), out)


def _tool_delete_email_contact(caller, args):
    _officer_only(caller)
    delete_email_contact(int(args["contact_id"]), caller)
    return _tool_text("已從來賓名單刪除", {"contactId": int(args["contact_id"])})


def _tool_email_settings(caller, args):
    _officer_only(caller)
    fields = {k: args[k] for k in EmailSettingsRequest.model_fields if args.get(k) is not None}
    if fields:
        update_email_settings(_req(EmailSettingsRequest, **fields), args.get("club_id"), caller)
    out = get_email_settings(args.get("club_id"), caller)
    return _tool_text(json.dumps(out, ensure_ascii=False, indent=1), out)


# ------------------------------------------------------------------ agenda theme image
# The per-meeting picture beside the header — `themeImgUrl` in agendas.data,
# set by the editor's 主題圖片 upload. Only these templates draw it; on any
# other a picture would be stored and never seen (and, generated, paid for).
_THEME_IMG_TEMPLATES = {"entrepreneur"}


def _theme_target(caller, agenda_id: int):
    """(data, club id) for an agenda whose template shows a theme image."""
    _officer_only(caller)
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, agenda_id, caller)
            cur.execute("SELECT template_key, settings FROM clubs WHERE id=%s", (cid,))
            key, settings = cur.fetchone() or (None, None)
            tmpl = _agenda_template_key(data, key, parse_jsonb(settings) if settings else {})
    if tmpl not in _THEME_IMG_TEMPLATES:
        raise HTTPException(status_code=400,
                            detail=f"這份議程的版型（{tmpl}）沒有每場的主題圖，只有 "
                                   + "、".join(sorted(_THEME_IMG_TEMPLATES)) + " 版型會顯示")
    return data, cid


def _save_theme(agenda_id: int, data: dict, url: str):
    data["themeImgUrl"] = url
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE agendas SET data=%s::jsonb, updated_at=NOW() WHERE id=%s",
                        (json.dumps(data), agenda_id))


def _tool_set_agenda_theme_image(caller, args):
    aid = int(args["agenda_id"])
    data, cid = _theme_target(caller, aid)
    if args.get("clear"):
        data.pop("themeImgUrl", None)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE agendas SET data=%s::jsonb, updated_at=NOW() WHERE id=%s",
                            (json.dumps(data), aid))
        return _tool_text(f"已移除議程 #{aid} 的主題圖", {"agendaId": aid})
    raw, ctype = _image_from_args(args)
    url = _store_image(raw, ctype, f"media/clubs/{cid}/agendas")
    _save_theme(aid, data, url)
    return _tool_text(f"已設定議程 #{aid} 的主題圖：{url}", {"agendaId": aid, "url": url})


def _tool_generate_agenda_theme_image(caller, args):
    aid = int(args["agenda_id"])
    data, cid = _theme_target(caller, aid)          # checked before anything is paid for
    theme = data.get("meetingTheme") or ""
    prompt = args.get("prompt") or (
        f"Toastmasters 演講會例會的主題插圖，主題是「{theme}」。溫暖、活潑的扁平插畫風格，"
        "不要任何文字。" if theme else "")
    if not prompt:
        return _tool_text("這份議程沒有主題，請提供 prompt 描述想要的圖", is_error=True)
    item = _generate_image(caller["username"], cid, {
        "prompt": prompt, "size": args.get("size") or "1024x1024",
        "quality": args.get("quality"), "model": args.get("model")})
    _save_theme(aid, data, item["url"])
    return _tool_text(f"已產生並設定議程 #{aid} 的主題圖：{item['url']}",
                      {"agendaId": aid, "url": item["url"], "prompt": prompt})


# ------------------------------------------------------------------ delete post
# Removes the post from this system — draft or already published alike, as
# DELETE /api/social-posts/{id} does for the web page. What publish_post put
# on Facebook / Instagram / Threads is not touched; this app does not manage
# posts once they are on the platforms.

def _tool_delete_post(caller, args):
    _officer_only(caller)
    post_id = int(args["post_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            row = _social_row(_load_social_post(cur, post_id, caller))
            cur.execute("DELETE FROM social_posts WHERE id=%s", (post_id,))
    live = sorted(row["published"])
    note = f"（已發布到 {'、'.join(live)} 的貼文不受影響，仍在社群上）" if live else ""
    return _tool_text(f"已刪除貼文 #{post_id}「{row['title'] or '無標題'}」{note}",
                      {"postId": post_id})


# ------------------------------------------------------------------ whoami
_ROLE_NAMES = {"system_admin": "系統管理員", "club_admin": "分會管理員", "club_member": "一般會員"}


def _tool_whoami(caller, args):
    """
    Who this token acts as, and what it may do — read live, like every call:
    the role and club come from the users row now, not from when the grant
    was made, so this is also how to see a role change take effect.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT u.name_en, u.name_zh, u.level, c.name, c.name_zh"
                        " FROM users u LEFT JOIN clubs c ON c.id = %s"
                        " WHERE u.username=%s", (caller["club_id"], caller["username"]))
            u = cur.fetchone() or (None,) * 5
            labels = _club_labels(cur)
            cur.execute("SELECT client_name, created_at, expires_at FROM oauth_refresh_tokens"
                        " WHERE grant_id=%s", (caller.get("grant") or "",))
            gr = cur.fetchone() or (None, None, None)
    club = _club_label(u[3], u[4], None) if u[3] or u[4] else ""
    scopes = [s for s in MCP_SCOPES if s in caller["scopes"]]
    iso = lambda d: d.isoformat() if d else ""
    info = {
        "username": caller["username"],
        "nameEn": u[0] or "", "nameZh": u[1] or "", "level": u[2] or "",
        "role": caller["role"], "roleName": _ROLE_NAMES.get(caller["role"], caller["role"]),
        "clubId": caller["club_id"], "club": club,
        "memberships": [{"clubId": cid, "club": labels.get(cid, ""), "role": r,
                         "current": cid == caller["club_id"]}
                        for cid, r in (caller.get("memberships") or {}).items()],
        "scopes": [{"key": s, "label": MCP_SCOPES[s]} for s in scopes],
        "missingScopes": [s for s in MCP_SCOPES if s not in caller["scopes"]],
        "client": gr[0] or "", "grantedAt": iso(gr[1]), "grantExpiresAt": iso(gr[2]),
    }
    name = " ".join(x for x in (info["nameEn"], info["nameZh"]) if x)
    lines = [
        f"帳號：{info['username']}" + (f"（{name}{', ' + info['level'] if info['level'] else ''}）" if name else ""),
        f"角色：{info['roleName']}" + ("（可操作所有分會）" if caller["role"] == "system_admin"
                                      else f"｜分會：{club or '未設定'}（club_id={caller['club_id']}）"),
        *([f"所屬分會：" + "、".join(
            f"{m['club']}（{_ROLE_NAMES.get(m['role'], m['role'])}）" + ("← 目前" if m["current"] else "")
            for m in info["memberships"]) + "。要換分會操作請用 switch_club"]
          if len(info["memberships"]) > 1 else []),
        f"客戶端：{info['client'] or '未知'}，授權於 {info['grantedAt'][:10] or '?'}",
        "這個授權可以：" + "、".join(MCP_SCOPES[s] for s in scopes),
    ]
    if info["missingScopes"]:
        lines.append("沒有授權：" + "、".join(MCP_SCOPES[s] for s in info["missingScopes"])
                     + "（要用的話需重新授權）")
    lines.append("實際能做的事仍以帳號角色為準：授權只會限縮、不會超過你在網站上的權限。")
    return _tool_text("\n".join(lines), info)


# ------------------------------------------------------------------ delete agenda
def _tool_delete_agenda(caller, args):
    """
    DELETE /api/agendas/{id}, with the same rule: an officer, own club only.
    Posts bound to the agenda survive — the FK is ON DELETE SET NULL — but a
    promo post loses the date/venue/fee it would generate copy from, so the
    answer says which ones were unbound.
    """
    _officer_only(caller)
    aid = int(args["agenda_id"])
    with get_db() as conn:
        with conn.cursor() as cur:
            data, cid = _agenda_for(cur, aid, caller)       # 404 / 403 first
            cur.execute("SELECT id, title FROM social_posts WHERE agenda_id=%s", (aid,))
            posts = cur.fetchall()
            cur.execute("DELETE FROM agendas WHERE id=%s", (aid,))
    text = f"已刪除議程 #{aid}：{data.get('meetingDate', '')} 第{data.get('meetingNo', '')}次" \
           f"「{data.get('meetingTheme', '')}」"
    if posts:
        text += "\n這些貼文原本綁定這場例會，已改為未綁定（貼文本身保留）：" + "、".join(
            f"#{p[0]}{('「' + p[1] + '」') if p[1] else ''}" for p in posts)
    return _tool_text(text, {"agendaId": aid, "clubId": cid,
                             "unboundPosts": [p[0] for p in posts]})


# ------------------------------------------------------------------ catalogue
# Spelled out because a system admin's omitted club_id silently means "every
# club", and a model that does not know that reads the mix as one club.
_AGENDA_TEMPLATE_DOC = "這場用的議程版型，名稱或 id（用 list_agenda_templates 查）；不給就是預設版型或維持原本的"
_CLUB_ID_DOC = ("分會 id，從 list_clubs 取得。一般使用者可省略（固定是自己的分會）；"
                "系統管理員省略時會混合所有分會的資料，請務必指定")

_SPEECH_SCHEMA = {
    "type": ["object", "null"], "additionalProperties": False,
    "description": "一篇演講；null 表示這個位置不變",
    "properties": {
        "speaker":        {"type": "string", "description": "演講者"},
        "title":          {"type": "string", "description": "講題"},
        "duration":       {"type": "string", "description": "時間，例如 5'-7'"},
        "speechLang":     {"type": "string", "enum": ["en", "zh"]},
        "sessionType": {"type": "string", "enum": ["speech", "workshop"]},
        "sessionLabel": {"type": "string", "description": "工作坊單元名稱，例如調酒工作坊"},
        "introduction": {"type": "string", "description": "工作坊題目下方的引言"},
        "speakerBio": {"type": "string", "description": "講師現職與經歷，可換行及縮排"},
        "speakerBold": {"type": "boolean", "description": "工作坊講師／主持人姓名是否加粗，預設 false；只影響企業家版型的網頁、PDF、JPG"},
        "pathwayCode":    {"type": "string", "description": "學習路徑代碼，例如 PM、DL"},
        "pathwayLevel":   {"type": "string", "description": "等級與專案編號，例如 L1P2；第 3 級選修是 L3P2 或 L3P3，Reflect on Your Path 是 L5P3"},
        "pathwayProject": {"type": "string", "description": "專案名稱（Pathways 目錄上的英文名稱）"},
    },
}
_AGENDA_FIELDS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "description": "議程欄位；只會寫入有給的欄位。人名照會員名單的寫法最好（例如 Leah Kao, DTM）",
    "properties": {
        **{k: {"type": "string", "description": d} for k, d in _AGENDA_TEXT_FIELDS.items()},
        "lang": {"type": "string", "enum": ["zh", "en"],
                 "description": "議程語言（影響試算表匯入時人名用中文或英文）"},
        "speeches": {"type": "array", "items": _SPEECH_SCHEMA,
                     "description": "指定演講，依序合併"},
        "evaluators": {"type": "array", "items": {"type": ["string", "null"]},
                       "description": "個別講評員，依序對應演講"},
        "evalEvaluators": {"type": "array", "items": {"type": ["string", "null"]},
                           "description": "講評員講評"},
        "varietySession": {"type": "object", "additionalProperties": False,
                           "description": "多元單元",
                           "properties": {"enabled": {"type": "boolean"},
                                          "duration": {"type": "integer", "description": "分鐘"},
                                          "host": {"type": "string"}}},
        "durationOverrides": {
            "type": "object", "additionalProperties": False,
            "description": "這一場各段時長（分鐘），只改有給的；空字串或 null＝還原自動"
                           "（有分會預設時長就用分會預設）。對 standard、entrepreneur、chillhihigh 版型有效",
            "properties": {k: {"type": ["integer", "string", "null"], "description": d}
                           for k, d in _DURATION_OVERRIDE_KEYS.items()}},
    },
}

# `annotations` are hints a client uses to decide what to confirm with the
# person first (ChatGPT asks before any tool not marked readOnlyHint). They
# are advice to the client, never a permission — scopes and role checks are.
# Options of a governed (promo / recap) post, shared by generate_copy,
# start_post and submit_post.
_GOVERNED_OPTION_PROPS = {
    "host_highlight": {"type": "string", "description": "宣傳：總主持人的特色（有給才寫，不會杜撰）"},
    "role_notes": {"type": "object", "additionalProperties": {"type": "string"},
                   "description": "回顧：角色姓名 → 這次的亮點筆記。沒給的角色只寫中性職責描述，核可時要逐一確認"},
    "tuning": {"type": "object", "additionalProperties": False, "properties": {
        "emotion": {"type": "string", "enum": ["共鳴", "懸念", "溫暖", "幽默", "激勵"]},
        "length": {"type": "string", "enum": ["short", "medium", "long"]},
        "use_emoji": {"type": "string", "enum": ["none", "light", "moderate", "rich"]}},
        "description": "這一篇的語氣旋鈕；不給就用分會預設"},
}

MCP_TOOLS = [
    {
        "name": "whoami", "scope": None, "title": "我是誰",
        "description": "回傳目前操作 MCP 的身分：帳號、姓名、角色、所屬分會，以及這個授權允許與缺少的權限。"
                       "不確定能做什麼、或使用者問「我是誰」時用這支。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_whoami,
    },
    {
        "name": "list_clubs", "scope": "posts:read", "title": "列出分會",
        "description": "列出可以操作的分會與 club_id。使用者用名稱指稱分會時（中文名、英文名或簡稱），"
                       "先用這支找到 club_id，再傳給其他工具。一般使用者只會看到自己的分會。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_list_clubs,
    },
    {
        "name": "switch_club", "scope": None, "title": "切換分會",
        "description": "屬於多個分會的使用者，切換之後要操作的分會（等同網站側邊欄的分會切換）。"
                       "之後的工具都在這個分會、以你在這個分會的角色執行。系統管理員不需要切換。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": "要切換到的分會，從 list_clubs 取得"},
        }, "required": ["club_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_switch_club,
    },
    {
        "name": "list_meetings", "scope": "posts:read", "title": "列出例會",
        "description": "列出分會的例會（議程），最近的在前。回傳 agendaId，其他工具用它指定例會。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "limit": {"type": "integer", "description": "最多幾筆，預設 10，上限 50"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_list_meetings,
    },
    {
        "name": "get_meeting", "scope": "posts:read", "title": "取得例會資訊",
        "description": "取得一場例會的日期、時間、地址、入場費與主題——例會宣傳貼文需要的全部事實。"
                       "若缺少宣傳必填的欄位會一併指出。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer", "description": "例會 id，來自 list_meetings"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_get_meeting,
    },
    {
        "name": "list_posts", "scope": "posts:read", "title": "列出貼文草稿",
        "description": "列出分會的社群貼文草稿與已發布貼文。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_list_posts,
    },
    {
        "name": "get_post", "scope": "posts:read", "title": "取得貼文",
        "description": "取得一則貼文的完整內容：主文案、各平台版本、圖片、已發布到哪些平台。"
                       "受控貼文（例會宣傳／回顧）另有 reviewState（待核可／已核可／已退回）與 governance："
                       "品質檢查、AI 補寫的角色（aiWrittenHighlights）、回顧角色名單（request.roles）、"
                       "海報照片（posterPhotos）。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_get_post,
    },
    {
        "name": "create_post", "scope": "posts:write", "title": "建立貼文草稿",
        "description": "建立一則貼文草稿。kind 為 promo（例會宣傳）、recap（例會回顧）或 other。"
                       "宣傳類請一併綁定 agenda_id，否則產生文案時會因為缺少日期地址費用而被擋下。",
        "inputSchema": {"type": "object", "properties": {
            "title": {"type": "string", "description": "內部標題，只給管理者辨識"},
            "kind": {"type": "string", "enum": ["promo", "recap", "other"]},
            "agenda_id": {"type": "integer"},
            "body": {"type": "string", "description": "主文案；留空稍後用 generate_copy 產生"},
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_create_post,
    },
    {
        "name": "update_post", "scope": "posts:write", "title": "修改貼文草稿",
        "description": "修改貼文的標題、主文案、用途、狀態、綁定例會，或各平台的文案版本。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "kind": {"type": "string", "enum": ["promo", "recap", "other"]},
            "status": {"type": "string", "enum": ["draft", "ready", "posted"]},
            "agenda_id": {"type": "integer"},
            "variants": {"type": "object",
                         "description": "各平台文案，例如 {\"threads\": \"...\"}"},
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_post,
    },
    {
        "name": "generate_copy", "scope": "ai:generate", "title": "AI 產生文案",
        "description": "用 AI 依貼文用途與綁定例會的資料產生文案，並直接存進該則貼文。"
                       "例會宣傳／回顧且綁定例會時走受控流程：事實由系統帶入、會跑品質檢查，"
                       "產出後是「待核可」，要使用者在網頁核可才能發布。"
                       "想用你自己（AI 助理）寫而不花 API 額度，請改用 start_post／submit_post。"
                       "⚠️ 這會消耗呼叫者自己（或分會共用）的 AI 帳號額度。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "brief": {"type": "string", "description": "補充指示，例如想強調什麼"},
            "platforms": {"type": "array", "items": {"type": "string"},
                          "description": "要產生哪些平台，預設全部"},
            "provider": {"type": "string", "enum": ["anthropic", "openai"]},
            "model": {"type": "string",
                      "enum": [m["id"] for ms in COPY_MODELS.values() for m in ms],
                      "description": "留空用該家的預設模型。要與 provider 同一家：" + "；".join(
                          f"{p}：" + "、".join(f"{m['id']}（{m['note']}，{m['price']}）" for m in ms)
                          for p, ms in COPY_MODELS.items())},
            **_GOVERNED_OPTION_PROPS,
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_generate_copy,
    },
    {
        "name": "publish_post", "scope": "publish", "title": "發布貼文",
        "description": "把貼文發布到指定的社群平台。⚠️ 這是公開的，而且發出去無法透過這個系統收回；"
                       "Instagram 一定要有圖片。發布前請先用 get_post 確認內容，並取得使用者同意。"
                       "已發布過的平台會自動略過。需要「發布」授權，沒有的話客戶端會請使用者補授權。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "platforms": {"type": "array", "items": {
                "type": "string", "enum": ["facebook", "instagram", "threads"]}},
            "republish": {"type": "boolean",
                          "description": "已發布過的平台預設會略過；設 true 才會再發一則新的公開貼文"},
        }, "required": ["post_id", "platforms"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_publish_post,
    },

    # ---- agendas
    {
        "name": "get_agenda", "scope": "posts:read", "title": "取得議程",
        "description": "取得一份議程的完整內容（所有角色、演講、講評員等），修改前先用這支看現況。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer", "description": "議程 id，來自 list_meetings"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_get_agenda,
    },
    {
        "name": "create_agenda", "scope": "agendas:write", "title": "建立議程",
        "description": "建立一場例會的議程。時間與地點預設沿用該分會上一份議程。"
                       "可帶 import_roles: true 從分會設定的 Google Sheet 角色規劃表帶入那一天的角色。"
                       "同一天已有議程時會拒絕並回傳既有的 id。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "fields": _AGENDA_FIELDS_SCHEMA,
            "template": {"type": "string", "description": _AGENDA_TEMPLATE_DOC},
            "import_roles": {"type": "boolean", "description": "從角色試算表帶入這一天的角色"},
            "overwrite_roles": {"type": "boolean",
                                "description": "試算表與 fields 衝突時以試算表為準（預設保留 fields）"},
            "speech_count": {"type": "integer", "description": "演講篇數（預設 3）"},
            "evaluator_count": {"type": "integer", "description": "個別講評員人數（預設 3）"},
            "allow_duplicate": {"type": "boolean", "description": "同一天已有議程仍要另建一份"},
        }, "required": ["fields"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_create_agenda,
    },
    {
        "name": "update_agenda", "scope": "agendas:write", "title": "修改議程",
        "description": "修改議程的欄位，只會改有給的欄位。speeches／evaluators 依位置合併："
                       "要改第 2 篇演講者就傳 [null, {\"speaker\": \"…\"}]。"
                       "要刪減篇數用 speech_count／evaluator_count。"
                       "import_roles: true 會從角色試算表補上空白的角色（overwrite_roles 才會覆蓋已填的）。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer"},
            "fields": _AGENDA_FIELDS_SCHEMA,
            "template": {"type": "string", "description": _AGENDA_TEMPLATE_DOC},
            "import_roles": {"type": "boolean", "description": "從角色試算表帶入這一天的角色"},
            "overwrite_roles": {"type": "boolean", "description": "試算表的值覆蓋已填的角色"},
            "speech_count": {"type": "integer", "description": "把演講篇數設為這個數字（多的刪掉）"},
            "evaluator_count": {"type": "integer", "description": "把個別講評員人數設為這個數字"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_agenda,
    },
    {
        "name": "delete_agenda", "scope": "agendas:write", "title": "刪除議程",
        "description": "刪除一份議程（無法復原，刪除前請先跟使用者確認是哪一份）。"
                       "與網頁相同：分會管理員以上、只能刪自己分會的。綁定這場的貼文會保留，但改為未綁定。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer", "description": "議程 id，來自 list_meetings"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_delete_agenda,
    },
    {
        "name": "export_agenda", "scope": "posts:read", "title": "下載議程 PDF／JPG／Word",
        "description": "把議程輸出成 PDF、JPG 和／或可編輯的 Word（docx），與網頁「下載」按鈕相同的檔案，"
                       "回傳下載連結。多頁版型的 JPG 每頁一張。Word 用分會上傳的 Word 範本（沒有就用系統預設範本），"
                       "適合要下載後自己再改版面的人。分會上傳了該場次（中文場／英文場）的 Word 範本時，"
                       "PDF、JPG 也用 Word 版型（主機不支援轉檔時改用網頁版型）。"
                       "這支只負責開始輸出，立刻回傳工作代碼 job；檔案通常 1～5 分鐘後才好，"
                       "請等一下再用 get_agenda_export 帶 job 取得下載連結。連結是公開的，拿到的人都能開。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer"},
            "formats": {"type": "array", "items": {"type": "string", "enum": ["pdf", "jpg", "docx"]},
                        "description": "預設 pdf 與 jpg；要可編輯的 Word 檔請加 docx"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_export_agenda,
    },
    {
        "name": "get_agenda_export", "scope": "posts:read", "title": "查詢議程輸出結果",
        "description": "查詢 export_agenda 開始的輸出：還在跑、失敗原因，或完成後的 PDF／JPG／Word 下載連結。"
                       "還在跑時隔 30～60 秒再查一次；超過 30 分鐘沒結果就是失敗了，請重新輸出。",
        "inputSchema": {"type": "object", "properties": {
            "job": {"type": "string", "description": "export_agenda 回傳的工作代碼"},
        }, "required": ["job"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_get_agenda_export,
    },

    # ---- post images
    {
        "name": "add_post_image", "scope": "posts:write", "title": "加入貼文圖片",
        "description": "把一張圖片加到貼文的圖片清單最後面。用你（AI）自己產生或使用者提供的圖："
                       "給 image（檔案）、image_url（公開 https 網址）或 image_base64 其中一個。"
                       "Instagram 只接受 JPG。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "image": {"type": "object", "description": "圖片檔案（支援檔案參數的客戶端使用）",
                      "properties": {"download_url": {"type": "string"},
                                     "file_id": {"type": "string"},
                                     "name": {"type": "string"}}},
            "image_url": {"type": "string", "description": "公開可下載的 https 圖片網址"},
            "image_base64": {"type": "string", "description": "圖片內容的 base64（可含 data: 前綴）"},
            "name": {"type": "string", "description": "圖片名稱，給管理者辨識"},
        }, "required": ["post_id"], "additionalProperties": False},
        # ChatGPT passes a file the user attached or the model made as
        # {download_url, file_id} when a parameter is declared like this.
        "_meta": {"openai/fileParams": ["image"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_add_post_image,
    },
    {
        "name": "remove_post_image", "scope": "posts:write", "title": "移除貼文圖片",
        "description": "從貼文移除一張圖片。position 是 get_post 圖片清單裡的順序，從 1 開始。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "position": {"type": "integer", "description": "第幾張，從 1 開始"},
        }, "required": ["post_id", "position"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_remove_post_image,
    },
    {
        "name": "generate_post_image", "scope": "ai:generate", "title": "AI 產生貼文圖片",
        "description": "用平台的 OpenAI 生圖（與網頁「生圖」相同）並加到貼文。"
                       "⚠️ 會消耗呼叫者自己（或分會共用）的 OpenAI 額度。約需 10～40 秒。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "prompt": {"type": "string", "description": "圖片描述"},
            "size": {"type": "string", "enum": list(_IMAGE_SIZES), "description": "預設 1024x1024"},
            "quality": {"type": "string", "enum": list(IMAGE_QUALITIES),
                        "description": "預設 low（最省）"},
            "model": {"type": "string", "enum": [m["id"] for m in IMAGE_MODELS],
                      "description": "留空用預設（最省）的模型"},
        }, "required": ["post_id", "prompt"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_generate_post_image,
    },

    # ---- agenda theme image
    {
        "name": "set_agenda_theme_image", "scope": "agendas:write", "title": "設定議程主題圖",
        "description": "把一張圖設成議程的主題圖（議程表頁首旁的插圖）。用你（AI）自己產生或使用者提供的圖："
                       "給 image（檔案）、image_url 或 image_base64 其中一個；clear: true 移除主題圖。"
                       "只有 standard、entrepreneur 版型會顯示主題圖，其他版型會被拒絕。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer"},
            "image": {"type": "object", "description": "圖片檔案（支援檔案參數的客戶端使用）",
                      "properties": {"download_url": {"type": "string"},
                                     "file_id": {"type": "string"}}},
            "image_url": {"type": "string", "description": "公開可下載的 https 圖片網址"},
            "image_base64": {"type": "string", "description": "圖片內容的 base64"},
            "clear": {"type": "boolean", "description": "移除這場的主題圖"},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "_meta": {"openai/fileParams": ["image"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": True},
        "handler": _tool_set_agenda_theme_image,
    },
    {
        "name": "generate_agenda_theme_image", "scope": "ai:generate", "title": "AI 產生議程主題圖",
        "description": "用平台的 OpenAI 生成議程主題圖並直接套用。沒給 prompt 時依例會主題產生。"
                       "⚠️ 會消耗呼叫者自己（或分會共用）的 OpenAI 額度；版型不顯示主題圖時會先拒絕、不會花錢。",
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer"},
            "prompt": {"type": "string", "description": "圖片描述；留空依例會主題自動產生"},
            "size": {"type": "string", "enum": list(_IMAGE_SIZES)},
            "quality": {"type": "string", "enum": list(IMAGE_QUALITIES), "description": "預設 low（最省）"},
            "model": {"type": "string", "enum": [m["id"] for m in IMAGE_MODELS]},
        }, "required": ["agenda_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_generate_agenda_theme_image,
    },

    # ---- roles (角色安排)
    {
        "name": "get_roles", "scope": "posts:read", "title": "查看角色安排",
        "description": "角色安排表：列出分會接下來（或指定日期範圍）每場例會已安排的角色。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "date_from": {"type": "string", "description": "YYYY-MM-DD，預設今天"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD"},
            "limit": {"type": "integer", "description": "最多幾場，預設 8，上限 30"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_get_roles,
    },
    {
        "name": "assign_roles", "scope": "agendas:write", "title": "安排角色",
        "description": "為一場例會安排角色，例如 {\"tme\": \"高莉雅\", \"speech1\": \"Bob Lin\"}。"
                       "人名會比對會員名單，自動改成名單上的寫法；給空字串表示清空。"
                       "分會議程版型不會印出的角色一樣會存（Word 範本等可用），回覆會註明。" + _ROLE_IDS_DOC,
        "inputSchema": {"type": "object", "properties": {
            "agenda_id": {"type": "integer"},
            "roles": {"type": "object", "additionalProperties": {"type": ["string", "null"]},
                      "description": "{角色 id: 人名或內容}"},
            "overwrite": {"type": "boolean", "description": "已有人時是否覆蓋，預設 true"},
        }, "required": ["agenda_id", "roles"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_assign_roles,
    },
    {
        "name": "import_roles_sheet", "scope": "agendas:write", "title": "從角色試算表匯入整季",
        "description": "把分會 Google Sheet 角色規劃表的內容匯入每一場議程（等同角色安排頁的「從 Google Sheet 匯入」）。"
                       "預設只補空白欄位、不建立新議程；overwrite 以試算表覆蓋、create_missing 為試算表有但系統沒有的場次建立議程。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "date_from": {"type": "string", "description": "YYYY-MM-DD，只匯入這天之後"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD，只匯入這天之前"},
            "overwrite": {"type": "boolean", "description": "試算表的值覆蓋已填的角色"},
            "create_missing": {"type": "boolean", "description": "為系統還沒有的場次建立議程"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": True},
        "handler": _tool_import_roles_sheet,
    },
    {
        "name": "list_members", "scope": "posts:read", "title": "列出會員",
        "description": "分會會員名單（中英文名與教育等級），安排角色時用來對照正確的人名。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_list_members,
    },

    # ---- clubs (分會管理)
    {
        "name": "get_club", "scope": "posts:read", "title": "取得分會設定",
        "description": "分會的名稱、版型、地點、時間、QR code 等議程用設定。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": _tool_get_club,
    },
    {
        "name": "update_club", "scope": "clubs:write", "title": "修改分會設定",
        "description": "修改分會設定，只會改有給的欄位；settings 裡的值給 null 表示刪除。分會管理員以上；分會管理員只能改自己的分會。"
                       "圖片（Logo、QR code、第二頁圖片）請用 set_club_image；Word 範本用 set_word_template；"
                       "自訂角色用 set_custom_roles。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "fields": {"type": "object", "additionalProperties": False,
                       "properties": {k: {"type": ["string", "null"], "description": d}
                                      for k, d in _CLUB_COLUMNS.items()}},
            "settings": {"type": "object", "additionalProperties": False,
                         "properties": {**{k: {"type": ["string", "null"], "description": d}
                                           for k, d in _CLUB_SETTINGS.items()},
                                        **{k: {"type": ["boolean", "null"], "description": d}
                                           for k, d in _CLUB_FLAG_SETTINGS.items()}}},
        }, "required": ["club_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_club,
    },
    {
        "name": "create_club", "scope": "clubs:write", "title": "建立分會",
        "description": "建立新分會（fields.name 必填）。限系統管理員。",
        "inputSchema": {"type": "object", "properties": {
            "fields": {"type": "object", "additionalProperties": False,
                       "properties": {k: {"type": ["string", "null"], "description": d}
                                      for k, d in _CLUB_COLUMNS.items()}},
            "settings": {"type": "object", "additionalProperties": False,
                         "properties": {**{k: {"type": ["string", "null"], "description": d}
                                           for k, d in _CLUB_SETTINGS.items()},
                                        **{k: {"type": ["boolean", "null"], "description": d}
                                           for k, d in _CLUB_FLAG_SETTINGS.items()}}},
        }, "required": ["fields"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_create_club,
    },
    {
        "name": "set_club_image", "scope": "clubs:write", "title": "設定分會圖片",
        "description": "更換分會的 Logo、QR code 或議程第二頁圖片。給 image（檔案）、image_url 或 image_base64 其中一個。分會管理員以上；分會管理員只能改自己的分會。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "slot": {"type": "string",
                     "enum": list(_CLUB_IMAGE_COLUMNS) + list(_CLUB_IMAGE_SETTINGS),
                     "description": "、".join(f"{k}={v}" for k, v in
                                              {**_CLUB_IMAGE_COLUMNS, **_CLUB_IMAGE_SETTINGS}.items())},
            "image": {"type": "object", "description": "圖片檔案（支援檔案參數的客戶端使用）",
                      "properties": {"download_url": {"type": "string"},
                                     "file_id": {"type": "string"}}},
            "image_url": {"type": "string"},
            "image_base64": {"type": "string"},
        }, "required": ["club_id", "slot"], "additionalProperties": False},
        "_meta": {"openai/fileParams": ["image"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": True},
        "handler": _tool_set_club_image,
    },
    {
        "name": "delete_post", "scope": "posts:write", "title": "刪除貼文",
        "description": "從系統刪除一則貼文（草稿或已發布的都可以），無法復原，刪除前請先跟使用者確認。"
                       "只刪系統裡的紀錄，已經發到 Facebook／Instagram／Threads 上的貼文不受影響。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_delete_post,
    },
    # ---- governed posts (PostGenerator engine) ----
    {
        "name": "start_post", "scope": "posts:write", "title": "受控貼文：取得寫作簡報",
        "description": "兩段式寫例會宣傳／回顧貼文的第一步，用你（AI 助理）自己寫、不花分會 API 額度。"
                       "回傳寫作規則、這場例會的資料與 content_schema；你依規則寫好後呼叫 submit_post。"
                       "日期、地點、費用、人名由系統照資料印出，你只寫文案段落。"
                       "給 post_id（已綁定例會的宣傳／回顧貼文），或給 agenda_id 加 kind。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer", "description": "要寫進哪一則貼文；不給則 submit 時新建"},
            "agenda_id": {"type": "integer"},
            "kind": {"type": "string", "enum": ["promo", "recap"], "description": "promo=例會宣傳、recap=例會回顧"},
            "brief": {"type": "string", "description": "這一篇的補充需求（不是事實來源）"},
            **_GOVERNED_OPTION_PROPS,
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_start_post,
    },
    {
        "name": "submit_post", "scope": "posts:write", "title": "受控貼文：交回文案",
        "description": "兩段式的第二步：交回依 start_post 寫好的 content。系統套上事實與固定句、跑品質檢查；"
                       "通過就存成「待核可」的貼文（post_id 有給就覆蓋那一則），沒過會說明原因、不存檔。"
                       "核可只能由使用者在網頁上做。其他參數請與 start_post 給的相同。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "agenda_id": {"type": "integer"},
            "kind": {"type": "string", "enum": ["promo", "recap"]},
            "brief": {"type": "string"},
            "content": {"type": "object", "description": "依 start_post 回傳的 content_schema 寫成的物件"},
            **_GOVERNED_OPTION_PROPS,
        }, "required": ["content"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_submit_post,
    },
    {
        "name": "get_post_prefs", "scope": "posts:read", "title": "查看貼文品牌設定",
        "description": "分會寫宣傳／回顧貼文用的設定：報名連結、品牌定位句、固定 hashtag、禁用詞、語氣、補充規則、預設旋鈕。"
                       "留空的欄位會用 defaults 裡的預設值。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_get_post_prefs,
    },
    {
        "name": "update_post_prefs", "scope": "posts:write", "title": "修改貼文品牌設定",
        "description": "修改貼文品牌設定，只改有給的欄位；文字欄位給空字串＝改回預設。"
                       "報名連結是選填，沒設定時貼文不印連結那一行。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "prefs": {"type": "object", "additionalProperties": False, "properties": {
                "register_url": {"type": "string", "description": "報名連結"},
                "brand_signature": {"type": "string", "description": "品牌定位句（逐字印在回顧貼文結尾）"},
                "fixed_hashtags": {"type": ["array", "null"], "items": {"type": "string"},
                                   "description": "給 null 改回系統預設；給 [] 表示不要固定 hashtag"},
                "banned_words": {"type": ["array", "null"], "items": {"type": "string"},
                                 "description": "給 null 改回系統預設"},
                "post_persona": {"type": "string", "description": "品牌語氣（1000 字內）"},
                "post_notes_pre": {"type": "string", "description": "宣傳貼文的補充規則"},
                "post_notes_review": {"type": "string", "description": "回顧貼文的補充規則"},
                "post_default_emotion": {"type": "string", "enum": ["", "共鳴", "懸念", "溫暖", "幽默", "激勵"]},
                "post_default_length": {"type": "string", "enum": ["", "short", "medium", "long"]},
                "post_default_emoji": {"type": "string", "enum": ["", "none", "light", "moderate", "rich"]},
            }},
        }, "required": ["prefs"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_post_prefs,
    },
    {
        "name": "list_post_templates", "scope": "posts:read", "title": "列出海報模板",
        "description": "宣傳／回顧貼文可用的 PPTX 海報模板（內建 + 分會上傳）。"
                       "要拿某個模板的檔案來改，用 download_post_template。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_list_post_templates,
    },
    {
        "name": "make_post_poster", "scope": "posts:write", "title": "產生 PPTX 海報",
        "description": "依已核可的受控貼文產生可編輯的 PPTX 海報，回傳下載連結。不重新呼叫 AI。"
                       "貼文還沒核可會被拒絕。template_id 可換別的模板（list_post_templates）。"
                       "照片：不給 photos／role_photos 就用這則貼文已存的海報照片"
                       "（網頁上傳的、或 set_post_poster_photo 設的，見 get_post 的 governance.posterPhotos）。"
                       "要這次另外指定，給本分會上傳到系統的圖片網址："
                       "photos 放主持人照（PHOTO_HOST，宣傳）或團體照（PHOTO_GROUP，回顧），"
                       "role_photos 依角色姓名放人像（回顧，姓名同 get_post 的 governance.request.roles）；"
                       "給了就會取代已存的那一組。沒照片的框保留佔位。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "template_id": {"type": "string"},
            "photos": {"type": "object", "description": "照片框 → 圖片網址",
                       "properties": {"PHOTO_HOST": {"type": "string"},
                                      "PHOTO_GROUP": {"type": "string"}},
                       "additionalProperties": False},
            "role_photos": {"type": "object", "description": "角色姓名 → 圖片網址",
                            "additionalProperties": {"type": "string"}},
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_make_post_poster,
    },
    {
        "name": "set_post_poster_photo", "scope": "posts:write", "title": "設定海報照片",
        "description": "替受控貼文（例會宣傳／回顧）的 PPTX 海報放一張照片，或移除（clear=true）。"
                       "照片只用在海報，不會加到貼文圖片、也不會發布；和網頁「海報照片」的上傳按鈕同一份。"
                       "slot：PHOTO_HOST（宣傳的主持人照）或 PHOTO_GROUP（回顧的團體照，封面與封底）；"
                       "或 role：回顧角色的姓名（get_post 的 governance.request.roles），放在該角色的人像框。"
                       "slot 與 role 給其中一個。圖片給 image（檔案）、image_url 或 image_base64 其中一個"
                       "（JPG、PNG、WebP、GIF，15 MB 內）。設好後用 make_post_poster 產生。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "slot": {"type": "string", "enum": ["PHOTO_HOST", "PHOTO_GROUP"]},
            "role": {"type": "string", "description": "回顧角色的姓名"},
            "image": {"type": "object", "description": "圖片檔案（支援檔案參數的客戶端使用）",
                      "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"},
                                     "name": {"type": "string"}}},
            "image_url": {"type": "string", "description": "公開可下載的 https 圖片網址"},
            "image_base64": {"type": "string", "description": "圖片內容的 base64（可含 data: 前綴）"},
            "clear": {"type": "boolean", "description": "true = 移除這個框的照片"},
        }, "required": ["post_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
        "handler": _tool_set_post_poster_photo,
    },
    {
        "name": "download_post_template", "scope": "posts:read", "title": "下載海報模板檔",
        "description": "取得一個 PPTX 海報模板（內建或分會上傳）的檔案連結，當成設計新模板的起點。"
                       "改好後用 upload_post_template 上傳。template_id 用 list_post_templates 查。連結是公開的。",
        "inputSchema": {"type": "object", "properties": {
            "template_id": {"type": "string"},
            "club_id": {"type": "integer"},
        }, "required": ["template_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_download_post_template,
    },
    {
        "name": "review_post", "scope": "publish", "title": "核可或退回受控貼文",
        "description": "受控貼文（例會宣傳／回顧）的人工核可：approve＝核可（之後才能發布與產生海報）、"
                       "reject＝退回、reopen＝改回待核可。⚠️ 核可代表「人確認過這份文字」："
                       "呼叫前一定要先用 get_post 把各平台全文與治理註記給使用者看，並取得使用者明確同意，"
                       "不可以自己決定核可。AI 依職責補寫的角色（governance.aiWrittenHighlights）"
                       "要逐一請使用者確認，再把姓名放進 confirmed。品質檢查擋下的貼文不能核可。"
                       "需要「發布」授權。",
        "inputSchema": {"type": "object", "properties": {
            "post_id": {"type": "integer"},
            "action": {"type": "string", "enum": ["approve", "reject", "reopen"]},
            "confirmed": {"type": "array", "items": {"type": "string"},
                          "description": "使用者已逐一確認過的 AI 補寫角色姓名（approve 時必須涵蓋全部）"},
            "note": {"type": "string", "description": "退回或核可的說明（選填）"},
        }, "required": ["post_id", "action"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_review_post,
    },
    {
        "name": "upload_post_template", "scope": "posts:write", "title": "上傳海報模板",
        "description": "把設計好的 .pptx 加進分會的海報模板庫。use：PRE_EVENT（宣傳，單頁）或 POST_REVIEW"
                       "（回顧，封面＋角色頁＋封底）。模板裡用 {{HEADLINE}}、{{DATE}}、{{VENUE}} 這類標記；"
                       "缺必要標記會被拒收，不認得的只警告。給 file、file_url 或 file_base64 其中一個。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "use": {"type": "string", "enum": ["PRE_EVENT", "POST_REVIEW"]},
            "name": {"type": "string"},
            "style": {"type": "array", "items": {"type": "string"},
                      "description": "風格標籤，AI 產生貼文時依主題語氣挑模板"},
            "role_slots_per_page": {"type": "integer", "description": "回顧模板每頁幾個角色，預設 4"},
            "enabled": {"type": "boolean"},
            "file": {"type": "object", "properties": {"download_url": {"type": "string"},
                                                      "file_id": {"type": "string"}}},
            "file_url": {"type": "string"},
            "file_base64": {"type": "string"},
        }, "required": ["use"], "additionalProperties": False},
        "_meta": {"openai/fileParams": ["file"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_upload_post_template,
    },
    {
        "name": "update_post_template", "scope": "posts:write", "title": "修改海報模板",
        "description": "改分會上傳的模板名稱、風格標籤，或啟用／停用。內建模板不能改。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "template_id": {"type": "string"},
            "name": {"type": "string"},
            "style": {"type": "array", "items": {"type": "string"}},
            "enabled": {"type": "boolean"},
        }, "required": ["template_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_post_template,
    },
    {
        "name": "delete_post_template", "scope": "posts:write", "title": "刪除海報模板",
        "description": "刪除分會上傳的模板（內建模板不能刪）。刪除前請先跟使用者確認。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "template_id": {"type": "string"},
        }, "required": ["template_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_delete_post_template,
    },
    # ---- club configuration added after the first MCP release ----
    {
        "name": "list_agenda_templates", "scope": "posts:read", "title": "列出議程版型",
        "description": "分會的議程版型：預設版型，以及特別活動、演講比賽這類另外建立的。建立或修改議程時用 template 指定。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_list_agenda_templates,
    },
    {
        "name": "save_agenda_template", "scope": "clubs:write", "title": "新增或修改議程版型",
        "description": "新增一個議程版型（給 name），或修改現有的（給 template，只改有給的欄位）。"
                       "Word（.docx）範本用 file、file_url 或 file_base64 給，這種版型不分中英文場，只有一份；"
                       "標記寫壞會被拒收。預設版型只能在這裡改名稱與網頁版型，它的 Word 範本用 set_word_template。"
                       "分會管理員以上；分會管理員只能改自己的分會。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "template": {"type": "string", "description": "要修改的版型，名稱或 id（預設版型是 default）；不給就是新增"},
            "name": {"type": "string", "description": "版型名稱，最多 40 字，同一分會不能重複"},
            "template_key": {"type": "string", "enum": list(_TEMPLATE_KEYS),
                             "description": "網頁版型；新增時不給就跟預設版型相同"},
            "file": {"type": "object", "description": "範本檔案（支援檔案參數的客戶端使用）",
                     "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"}}},
            "file_url": {"type": "string"},
            "file_base64": {"type": "string"},
            "clear_word": {"type": "boolean", "description": "true = 移除這個版型的 Word 範本"},
        }, "additionalProperties": False},
        "_meta": {"openai/fileParams": ["file"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
        "handler": _tool_save_agenda_template,
    },
    {
        "name": "delete_agenda_template", "scope": "clubs:write", "title": "刪除議程版型",
        "description": "刪除一個另外建立的議程版型和它的 Word 範本（無法復原，刪除前請先跟使用者確認）。"
                       "使用它的議程會改用預設版型。預設版型不能刪。分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer", "description": _CLUB_ID_DOC},
            "template": {"type": "string", "description": "版型名稱或 id"},
        }, "required": ["template"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_delete_agenda_template,
    },
    {
        "name": "set_word_template", "scope": "clubs:write", "title": "設定 Word 匯出範本",
        "description": "上傳預設版型的 Word（.docx）範本（中文場、英文場各一份，lang 指定；其他版型用 save_agenda_template），之後該場次下載 Word、"
                       "PDF、JPG 都用這個版型；clear=true 移除範本，PDF／JPG 回到網頁版型。"
                       "給 file（檔案）、file_url 或 file_base64 其中一個。標記寫壞（{{ 沒關、迴圈沒收尾）會被拒收。"
                       "可用的標記見網頁「分會管理 → Word 匯出範本 → 可用的標記」；"
                       "表格的替代文字標題設為 {{填滿:148}} 這種寫法，下載時會把表格拉高到該毫米數、填滿頁面。"
                       "目前上傳的範本網址在 get_club 的 settings.word_template_url（英文場是 word_template_url_en）。"
                       "分會管理員以上；分會管理員只能設定自己的分會。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "file": {"type": "object", "description": "範本檔案（支援檔案參數的客戶端使用）",
                     "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"}}},
            "file_url": {"type": "string"},
            "file_base64": {"type": "string"},
            "lang": {"type": "string", "enum": ["zh", "en"],
                     "description": "zh＝中文場（預設）、en＝英文場。各場次的 PDF／JPG 也跟著這份範本的版型"},
            "clear": {"type": "boolean", "description": "true = 移除範本（Word 改用系統預設，PDF／JPG 改回網頁版型）"},
        }, "required": ["club_id"], "additionalProperties": False},
        "_meta": {"openai/fileParams": ["file"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": True},
        "handler": _tool_set_word_template,
    },
    {
        "name": "set_custom_roles", "scope": "clubs:write", "title": "設定分會自訂角色",
        "description": "整份取代分會的自訂角色（角色目錄以外、這個分會自己的角色）。"
                       "改名請帶原本的 id，已排的人才會跟著保留；沒帶 id 的視為新角色。"
                       "排人用 assign_roles 的 custom_<id>。分會管理員以上；分會管理員只能改自己的分會。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
            "roles": {"type": "array", "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "zh": {"type": "string"}, "en": {"type": "string"}},
                "required": ["zh"], "additionalProperties": False}},
        }, "required": ["club_id", "roles"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_set_custom_roles,
    },
    {
        "name": "list_machines", "scope": "posts:read", "title": "列出電子名牌機台",
        "description": "分會的電子名牌機台與各自綁定的會員。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "club_id": {"type": "integer"},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_list_machines,
    },
    {
        "name": "pair_machine", "scope": "clubs:write", "title": "配對電子名牌",
        "description": "用名牌螢幕上顯示的配對碼，把那台名牌綁定到分會的一位會員（username 見 list_members）。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "code": {"type": "string", "description": "名牌螢幕上的配對碼"},
            "username": {"type": "string"},
            "name": {"type": "string", "description": "機台名稱（選填）"},
            "club_id": {"type": "integer", "description": "系統管理員指定分會用"},
        }, "required": ["code", "username"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_pair_machine,
    },
    {
        "name": "update_machine", "scope": "clubs:write", "title": "修改電子名牌",
        "description": "改機台名稱、換綁另一位會員、解除綁定（unbind=true，會讓名牌的權杖失效）或停用／恢復（請一併給 reason）。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "machine_id": {"type": "integer"},
            "name": {"type": "string"},
            "username": {"type": "string", "description": "換綁到這位會員"},
            "unbind": {"type": "boolean"},
            "status": {"type": "string", "enum": ["active", "disabled"]},
            "reason": {"type": "string", "description": "停用或恢復的原因代碼。停用：DEVICE_LOST、SECURITY_RISK、ADMIN_ACTION；"
                                                        "恢復：DEVICE_RECOVERED、SECURITY_CLEARED、ADMIN_ACTION（預設）"},
            "description": {"type": "string", "description": "停用或恢復的補充說明"},
        }, "required": ["machine_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": _tool_update_machine,
    },
    {
        "name": "retire_machine", "scope": "clubs:write", "title": "除役電子名牌",
        "description": "永久除役一台電子名牌：撤銷全部憑證，同一台裝置不能再註冊，無法復原。"
                       "第一次呼叫不要給 confirm_serial，只會回傳即將除役的機台；給使用者看過、取得明確同意後，"
                       "再帶上回傳的序號呼叫一次。只是暫時不用請用 update_machine 停用。限分會管理員以上。",
        "inputSchema": {"type": "object", "properties": {
            "machine_id": {"type": "integer"},
            "reason": {"type": "string", "description": "DEVICE_REPLACED、DAMAGED 或 DECOMMISSIONED"},
            "description": {"type": "string", "description": "補充說明"},
            "confirm_serial": {"type": "string", "description": "使用者同意後，填這台的序號"},
        }, "required": ["machine_id", "reason"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
        "handler": _tool_retire_machine,
    },
]


# ---- my badge, activities, Pathways, member accounts, email ----
def _tool_def(name, scope, title, description, props, required=(), read=False, destructive=False, outside=False):
    return {"name": name, "scope": scope, "title": title, "description": description,
            "inputSchema": {"type": "object", "properties": props, "additionalProperties": False,
                            **({"required": list(required)} if required else {})},
            "annotations": {"readOnlyHint": read, "destructiveHint": destructive, "idempotentHint": read,
                            "openWorldHint": outside},
            "handler": globals()[f"_tool_{name}"]}


_P_STR, _P_INT, _P_BOOL = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
_P_CLUB = {"type": "integer", "description": "系統管理員指定分會用；分會管理員固定是目前的分會"}
_P_ACT = {"type": "string", "description": "活動 id（ACT-…，見 list_activities）"}
_P_EMAIL = {"type": "integer", "description": "信件 id（見 list_emails）"}
_P_LEVELS = {"type": "object", "description": "等級 \"1\"～\"5\" → 專案英文名稱陣列；有給的等級整個取代，沒給的不變"}
_EMAIL_PROPS = {
    "subject": {"type": "string", "maxLength": 200},
    "preheader": {"type": "string", "maxLength": 200, "description": "收件匣裡主旨後面的預覽文字"},
    "agenda_id": {"type": "integer", "description": "綁定的例會"},
    "design": {"type": "object", "description": "{color: \"#RRGGBB\" 主色, logo: 是否顯示分會 Logo, style: classic 經典簡約 / spotlight 活動聚焦 / journal 暖調刊物 / gala 藏青典禮 / cover 大圖封面 / alternating 圖文交錯 / cards 講者卡片；color 不填就用該風格的預設色}"},
    "audience": {"type": "object", "description": "寄給誰：{members: 本分會會員, contacts: 來賓名單, tags: [只寄有這些標籤之一的來賓]}"},
    "blocks": {"type": "array", "items": {"type": "object"}, "description":
        "信件內容，由上到下；會整份取代。種類："
        "{type:heading, text, level:1|2}；{type:text, text}（空行分段，支援 **粗體**、[文字](https://…)、每行以 - 開頭的清單）；"
        "{type:image, url, alt, link}；{type:button, label, url}；{type:meeting, title, rows:[{label,value}]}；"
        "{type:speakers, title, items:[{name,title,note,photo}]}；{type:divider}。"
        "文字裡的 {{姓名}} 會換成收件人的名字。頁首、分會資訊和退訂連結由系統加上，不要自己寫"},
}

MCP_TOOLS += [
    _tool_def("get_my_badge", "posts:read", "查看我的名牌", "使用者自己的電子名牌：目前顯示的內容、是否在線、傳送狀態。", {}, read=True),
    _tool_def("update_my_badge", "clubs:write", "修改我的名牌", "修改使用者自己名牌上的內容，只改 fields 裡有給的欄位。",
              {"fields": {"type": "object", "description": "可用欄位：" + "、".join(BadgeProfile.model_fields)}}, ["fields"]),
    _tool_def("resend_badge", "clubs:write", "重新傳送名牌內容", "把名牌目前的內容再送一次，名牌沒更新時用。限分會管理員以上。",
              {"machine_id": _P_INT}, ["machine_id"]),

    _tool_def("list_activities", "posts:read", "列出活動", "活動抽人的活動清單。限分會管理員以上。", {"club_id": _P_CLUB}, read=True),
    _tool_def("get_activity", "posts:read", "取得活動", "一個活動的組別、參加者（是否報到；problem 是目前抽不到他的原因，null 表示可以抽）與最近的抽選結果。限分會管理員以上。",
              {"activity_id": _P_ACT}, ["activity_id"], read=True),
    _tool_def("save_activity", "clubs:write", "新增或修改活動", "不給 activity_id 就是新增。status 改成 ACTIVE 才能抽人，FINISHED 結束活動。"
              "系統管理員新增時不給 club_id 就是跨分會活動。限分會管理員以上。",
              {"activity_id": _P_ACT, "name": _P_STR, "status": {"type": "string", "enum": ["DRAFT", "ACTIVE", "FINISHED"]},
               "club_id": _P_CLUB}),
    _tool_def("delete_activity", "clubs:write", "刪除活動", "刪除活動與它的參加者、分組、抽選紀錄，無法復原。第一次呼叫不給 confirm_name，只回傳即將刪除的內容；"
              "使用者同意後再帶活動名稱呼叫一次。限分會管理員以上。",
              {"activity_id": _P_ACT, "confirm_name": _P_STR}, ["activity_id"], destructive=True),
    _tool_def("save_activity_group", "clubs:write", "編輯活動組別", "新增（不給 group_id）、改名或刪除（delete: true，子組別一併刪除）組別。限分會管理員以上。",
              {"activity_id": _P_ACT, "group_id": _P_STR, "name": _P_STR,
               "parent_id": {"type": "string", "description": "新增子組別時的上層組別"}, "delete": _P_BOOL},
              ["activity_id"], destructive=True),
    _tool_def("update_activity_people", "clubs:write", "活動參加者與報到", "加入會員、報到、分組或移出活動，可以一次多人。限分會管理員以上。",
              {"activity_id": _P_ACT, "usernames": {"type": "array", "items": _P_STR, "description": "帳號，見 list_members"},
               "add": {"type": "boolean", "description": "把還不在活動裡的人加進來"},
               "checked_in": {"type": "boolean", "description": "true 報到，false 取消報到"},
               "group_id": {"type": "string", "description": "移到這個組別；空字串是不分組"},
               "remove": {"type": "boolean", "description": "移出活動"}}, ["activity_id", "usernames"], destructive=True),
    _tool_def("draw_activity", "clubs:write", "抽人亮燈", "從已報到、名牌在線的參加者中隨機抽一位，讓名牌亮燈。現場會立刻看到，請在使用者要求時才呼叫。"
              "失敗要重試時帶上同一個 request_id，不會重抽。限分會管理員以上。",
              {"activity_id": _P_ACT, "group_id": {"type": "string", "description": "只從這個組別（含子組別）抽"},
               "seconds": {"type": "integer", "minimum": 1, "maximum": 60}, "request_id": _P_STR}, ["activity_id"]),

    _tool_def("get_pathways", "posts:read", "查看 Pathways 目錄", "Pathways 的路徑、專案（時間、演講目標）、各級必修選修、教育系列與會議角色。",
              {"search": {"type": "string", "description": "只列名稱符合的專案與路徑"}}, read=True),
    _tool_def("update_pathways", "clubs:write", "修改 Pathways 目錄", "修改所有分會共用的 Pathways 目錄，只改有給的部分。限系統管理員。",
              {"projects": {"type": "array", "items": {"type": "object"}, "description":
                  "[{en（用英文名稱找專案）, zh, duration, objectives, objectivesEn, series}]"},
               "paths": {"type": "array", "items": {"type": "object"}, "description": "[{code, en, zh, legacy, required: {\"1\": [專案英文名稱]}}]"},
               "electives": _P_LEVELS, "education": _P_LEVELS,
               "roles": {"type": "object", "description": "等級 → [{times, options: [{en, zh}]}]"},
               "create": {"type": "boolean", "description": "找不到的專案或路徑就新增"}}, destructive=True),

    _tool_def("list_accounts", "members:write", "列出會員帳號", "會員的帳號、Email、角色與審核狀態。只要姓名請用 list_members。限分會管理員以上。",
              {"club_id": _P_CLUB, "pending": {"type": "boolean", "description": "只列待審核的註冊"},
               "missing_email": {"type": "boolean", "description": "只列沒有 Email 的"}}, read=True),
    _tool_def("create_members", "members:write", "建立會員帳號", "建立一般會員帳號，帳號由英文名產生，共用一組隨機臨時密碼，首次登入必須更改。限分會管理員以上。",
              {"club_id": _P_CLUB, "members": {"type": "array", "maxItems": 100, "items": {
                  "type": "object", "properties": {"name_zh": _P_STR, "name_en": _P_STR, "level": _P_STR},
                  "required": ["name_zh", "name_en"]}}}, ["members"]),
    _tool_def("update_member", "members:write", "修改會員", "修改會員的姓名、等級、Email 或在分會的角色，只改有給的。Email 會用來對應 Microsoft 登入，"
              "請確認是本人的地址。限分會管理員以上。",
              {"username": _P_STR, "name_zh": _P_STR, "name_en": _P_STR, "level": _P_STR,
               "email": {"type": "string", "description": "空字串清除"},
               "role": {"type": "string", "enum": ["club_member", "club_admin"]}, "club_id": _P_CLUB},
              ["username"], destructive=True),
    _tool_def("approve_member", "members:write", "核准註冊", "核准一筆待審核的註冊，對方就能登入。請先確認是使用者認識的人。限分會管理員以上。",
              {"username": _P_STR, "club_id": {"type": "integer", "description": "系統管理員可在核准時指定分會"},
               "role": {"type": "string", "enum": ["club_member", "club_admin"], "description": "系統管理員可在核准時指定角色"}},
              ["username"]),
    _tool_def("remove_member", "members:write", "移除會員或拒絕註冊", "分會管理員：把會員移出分會；系統管理員：刪除帳號；待審核的註冊：拒絕。無法復原。"
              "第一次呼叫不給 confirm_username，只回傳即將做的事；使用者同意後再帶帳號呼叫一次。",
              {"username": _P_STR, "confirm_username": _P_STR}, ["username"], destructive=True),
    _tool_def("add_club_member", "members:write", "把現有帳號加進分會", "把已經有帳號的人加進分會，不影響他的其他分會。限分會管理員以上。",
              {"who": {"type": "string", "description": "帳號或 Email"}, "club_id": _P_CLUB,
               "role": {"type": "string", "enum": ["club_member", "club_admin"]}}, ["who"]),
    _tool_def("set_member_clubs", "members:write", "設定所屬分會", "一次設定一個人所屬的全部分會與角色；沒列出的分會會被移除。限系統管理員。",
              {"username": _P_STR, "memberships": {"type": "array", "items": {
                  "type": "object", "properties": {"club_id": _P_INT, "role": {"type": "string", "enum": ["club_member", "club_admin"]}},
                  "required": ["club_id", "role"]}}}, ["username", "memberships"], destructive=True),

    _tool_def("list_emails", "email:write", "列出信件", "Email 行銷的草稿、排程與已寄出的信，含寄送與點擊數。限分會管理員以上。",
              {"club_id": _P_CLUB, "limit": _P_INT}, read=True),
    _tool_def("get_email", "email:write", "取得信件", "一封信的內容、收件人寄送狀態與點擊統計。限分會管理員以上。",
              {"email_id": _P_EMAIL}, ["email_id"], read=True),
    _tool_def("create_email", "email:write", "建立信件草稿", "建立一封 Email 草稿，不會寄出。可從範本、社群貼文（post_id，受控貼文要先核可）或舊信（copy_of）開始；"
              "有 agenda_id 時自動帶入例會資訊與講者。也可以直接給 subject 與 blocks。日期、地點、人名以例會資料為準，不要自己編。限分會管理員以上。",
              {"club_id": _P_CLUB, "template": {"type": "string", "enum": ["blank", "invite", "recap", "newsletter"]},
               "post_id": _P_INT, "copy_of": _P_INT, **_EMAIL_PROPS}),
    _tool_def("update_email", "email:write", "修改信件草稿", "修改草稿，只改有給的欄位；已排程或寄出的不能改。限分會管理員以上。",
              {"email_id": _P_EMAIL, **_EMAIL_PROPS}, ["email_id"]),
    _tool_def("delete_email", "email:write", "刪除信件草稿", "刪除一封還沒寄出的草稿。限分會管理員以上。",
              {"email_id": _P_EMAIL}, ["email_id"], destructive=True),
    _tool_def("send_test_email", "email:send", "寄測試信", "寄一封測試信給使用者自己，或本分會的一位會員。限分會管理員以上。",
              {"email_id": _P_EMAIL, "to": {"type": "string", "description": "不給就寄給使用者自己帳號的 Email"}}, ["email_id"], outside=True),
    _tool_def("send_email", "email:send", "寄出信件", "把草稿寄給所有收件人，或排程寄出，寄出後無法收回。第一次呼叫不給 confirm，只回傳收件人數與確認碼；"
              "把主旨、全文、人數給使用者看過、取得明確同意後，再帶 confirm 呼叫一次。內容或名單有變動時確認碼會失效。限分會管理員以上。",
              {"email_id": _P_EMAIL, "confirm": {"type": "string", "description": "使用者同意後，填上一次回傳的確認碼"},
               "scheduled_at": {"type": "string", "description": "ISO 8601，例如 2027-01-15T09:00（沒寫時區就是台北時間）；不給就立即寄出"}},
              ["email_id"], destructive=True, outside=True),
    _tool_def("control_email", "email:send", "暫停或停止寄送", "pause 暫停、resume 繼續、stop 停止（還沒寄的人不再寄，也用來取消排程）、"
              "retry_failed 重寄失敗的人。限分會管理員以上。",
              {"email_id": _P_EMAIL, "action": {"type": "string", "enum": ["pause", "resume", "stop", "retry_failed"]}},
              ["email_id", "action"], destructive=True, outside=True),
    _tool_def("list_email_contacts", "email:write", "列出 Email 名單", "來賓名單（標籤、來源、是否退訂），以及有幾位會員可以收到信。限分會管理員以上。",
              {"club_id": _P_CLUB, "tag": _P_STR}, read=True),
    _tool_def("save_email_contacts", "email:write", "新增或更新來賓名單", "依 Email 新增或更新來賓。只能加入同意收信的人：先向使用者確認，再給 consent: true。"
              "已退訂的人重新加入也不會收到信。限分會管理員以上。",
              {"club_id": _P_CLUB, "contacts": {"type": "array", "maxItems": 500, "items": {
                  "type": "object", "properties": {"email": _P_STR, "name": _P_STR, "tags": {"type": "array", "items": _P_STR}},
                  "required": ["email"]}},
               "source": {"type": "string", "description": "名單來源，例如「2027-01 例會簽到」"}, "consent": _P_BOOL},
              ["contacts", "consent"]),
    _tool_def("delete_email_contact", "email:write", "刪除來賓", "從來賓名單刪除一位；退訂紀錄會保留。限分會管理員以上。",
              {"contact_id": _P_INT}, ["contact_id"], destructive=True),
    _tool_def("email_settings", "email:write", "Email 寄件設定", "查看寄件設定；有給欄位就修改。寄件信箱在這裡只有系統管理員能改（分會管理員請到網站的寄件設定用驗證碼設定），其他限分會管理員以上。",
              {"club_id": _P_CLUB, "sender_email": _P_STR,
               "reply_to": {"type": "string", "description": "收件人回信會寄到這裡；空字串就是寄件信箱"},
               "footer": {"type": "string", "description": "信件頁尾，例如地址與聯絡方式"}}),
]


# ------------------------------------------------------------------ catalogue page
# What the /mcp help page shows: the endpoint to paste into a client, the
# scopes on the consent screen, and every tool with what it takes to use it.
# Served from MCP_TOOLS itself so the page cannot drift from the server.
#
# `_TOOL_MIN_ROLE` is documentation of the gates in the handlers
# (_officer_only, _system_admin_only), not a gate of its own — the handlers
# stay the only enforcement. Tools not listed need club_admin or above.
_TOOL_MIN_ROLE = {
    **{n: "club_member" for n in (
        "whoami", "switch_club", "list_clubs", "get_club", "list_members", "list_meetings",
        "get_meeting", "get_agenda", "export_agenda", "get_agenda_export", "get_roles",
        "list_posts", "get_post", "get_post_prefs", "list_post_templates", "list_agenda_templates",
        "get_my_badge", "update_my_badge", "get_pathways")},
    **{n: "system_admin" for n in ("create_club", "update_pathways", "set_member_clubs")},
}
# What the help page says about each tool. The `description` in MCP_TOOLS is
# written for the model (ids, argument shapes, when to call it); people need
# a sentence. A tool missing here falls back to its description's first one.
_TOOL_SUMMARY = {
    "whoami": "查看你的帳號、角色、所屬分會，以及這次授權可以做哪些事。",
    "list_clubs": "列出分會。一般使用者看到自己所屬的分會與在各分會的角色。",
    "switch_club": "屬於多個分會時，切換之後要操作的分會。",
    "get_club": "查看分會的名稱、版型、地點、時間、QR code 等設定。",
    "update_club": "修改分會設定，例如預設地點、時間、標語。",
    "create_club": "建立新分會。",
    "set_club_image": "更換分會 Logo、各種 QR code、議程第二頁圖片。",
    "list_meetings": "列出分會的例會，最近的在前。",
    "get_meeting": "查看一場例會的日期、時間、地點、入場費與主題，並指出做宣傳還缺什麼。",
    "get_agenda": "查看一份議程的完整內容（所有角色、演講、講評員）。",
    "create_agenda": "建立議程；時間地點沿用上一場，可以從 Google Sheet 帶入角色。",
    "update_agenda": "修改議程，只改你指定的欄位。",
    "delete_agenda": "刪除議程；綁定這場的貼文會保留。",
    "export_agenda": "開始把議程輸出成 PDF 與 JPG（與網頁「下載」相同），通常要 1～5 分鐘。",
    "get_agenda_export": "查詢議程輸出進度，完成後取得下載連結。",
    "set_agenda_theme_image": "把一張圖設成議程主題圖（standard、entrepreneur 版型）。",
    "generate_agenda_theme_image": "依例會主題用 AI 產生主題圖並套用，會用到 OpenAI 額度。",
    "get_roles": "查看接下來幾場例會的角色安排。",
    "assign_roles": "為一場例會安排角色，人名會自動對照會員名單。",
    "import_roles_sheet": "從分會的 Google Sheet 角色規劃表一次匯入整季。",
    "list_members": "列出會員的中英文名與等級，安排角色時對照用。",
    "list_posts": "列出社群貼文（草稿與已發布）。",
    "get_post": "查看一則貼文的文案、各平台版本、圖片與發布紀錄。",
    "create_post": "建立貼文草稿，可以綁定一場例會。",
    "update_post": "修改貼文的標題、文案、狀態或各平台版本。",
    "delete_post": "從系統刪除貼文；已發到社群上的不受影響。",
    "generate_copy": "用 AI 依例會資料產生文案並存進貼文，會用到 AI 額度。",
    "add_post_image": "把圖片加進貼文（AI 助理做的圖、圖片網址或檔案）。",
    "remove_post_image": "從貼文移除一張圖片。",
    "generate_post_image": "用 AI 產生圖片並加進貼文，會用到 OpenAI 額度。",
    "publish_post": "發布到 Facebook、Instagram、Threads。公開且無法透過本系統收回。受控貼文要先在網頁核可。",
    "start_post": "用你自己的 AI 寫例會宣傳或回顧：先取得寫作規則與這場例會的資料，不花分會的 API 額度。",
    "submit_post": "交回寫好的文案；系統套上事實、跑品質檢查，通過就存成待核可的貼文。",
    "get_post_prefs": "查看分會的貼文品牌設定（報名連結、定位句、固定 hashtag、禁用詞、語氣）。",
    "update_post_prefs": "修改貼文品牌設定。",
    "list_post_templates": "列出可用的 PPTX 海報模板。",
    "make_post_poster": "為已核可的貼文產生可編輯的 PPTX 海報。",
    "set_post_poster_photo": "替海報放主持人照、團體照或角色人像（不會被發布）。",
    "download_post_template": "下載海報模板的 PPTX，當設計新模板的起點。",
    "review_post": "核可或退回受控貼文。核可前要先讓你看過全文並同意。",
    "upload_post_template": "上傳設計好的 PPTX 海報模板。",
    "update_post_template": "改海報模板的名稱、風格或啟用狀態。",
    "delete_post_template": "刪除分會上傳的海報模板。",
    "set_word_template": "上傳或移除預設版型的 Word 議程範本（中文場、英文場各一份）；有範本時 PDF、JPG 也用它的版型。",
    "set_custom_roles": "設定分會自己的角色（角色目錄以外的）。",
    "list_machines": "列出分會的電子名牌與綁定的會員。",
    "pair_machine": "用名牌上的配對碼把名牌綁到一位會員。",
    "update_machine": "改名牌名稱、換綁、解除綁定、停用或恢復。",
    "retire_machine": "永久除役一台名牌，會先請你確認。無法復原。",
    "list_agenda_templates": "列出分會的議程版型。",
    "save_agenda_template": "新增議程版型，或修改名稱、網頁版型與 Word 範本。",
    "delete_agenda_template": "刪除另外建立的議程版型，使用它的議程改回預設版型。",
    "get_my_badge": "查看自己的名牌現在顯示什麼、有沒有在線。",
    "update_my_badge": "修改自己名牌上的內容。",
    "resend_badge": "名牌沒有更新時，把內容再送一次。",
    "list_activities": "列出活動抽人的活動。",
    "get_activity": "查看活動的參加者、報到、組別與抽選結果。",
    "save_activity": "新增活動，或改名、開始、結束活動。",
    "delete_activity": "刪除活動，會先請你確認。",
    "save_activity_group": "新增、改名或刪除活動的組別。",
    "update_activity_people": "把會員加進活動、報到、分組或移出。",
    "draw_activity": "從已報到的人中抽一位，讓他的名牌亮燈。",
    "get_pathways": "查詢 Pathways 的路徑、專案與演講目標。",
    "update_pathways": "修改所有分會共用的 Pathways 目錄。",
    "list_accounts": "列出會員帳號、Email 與待審核的註冊。",
    "create_members": "一次建立多個會員帳號，附一組臨時密碼。",
    "update_member": "修改會員的姓名、等級、Email 或角色。",
    "approve_member": "核准待審核的註冊。",
    "remove_member": "移除會員或拒絕註冊，會先請你確認。",
    "add_club_member": "把已經有帳號的人加進分會。",
    "set_member_clubs": "設定一個人所屬的全部分會與角色。",
    "list_emails": "列出 Email 草稿、排程與已寄出的信。",
    "get_email": "查看一封信的內容、寄送狀態與點擊。",
    "create_email": "建立 Email 草稿，可從範本、例會、社群貼文或舊信開始。",
    "update_email": "修改 Email 草稿。",
    "delete_email": "刪除還沒寄出的草稿。",
    "send_test_email": "寄一封測試信給自己或分會會員。",
    "send_email": "寄出或排程一封信，會先請你確認人數與內容。寄出後無法收回。",
    "control_email": "暫停、繼續或停止寄送，或重寄失敗的人。",
    "list_email_contacts": "查看來賓名單，以及有多少會員能收到信。",
    "save_email_contacts": "把同意收信的來賓加進名單，或更新標籤。",
    "delete_email_contact": "從來賓名單刪除一位。",
    "email_settings": "查看或修改寄件名稱、回信信箱與頁尾。",
}
_TOOL_GROUPS = (
    ("身分", ("whoami", "switch_club")),
    ("分會", ("list_clubs", "get_club", "update_club", "create_club", "set_club_image",
              "list_agenda_templates", "save_agenda_template", "delete_agenda_template",
              "set_word_template", "set_custom_roles")),
    ("議程", ("list_meetings", "get_meeting", "get_agenda", "create_agenda", "update_agenda",
              "delete_agenda", "export_agenda", "get_agenda_export", "set_agenda_theme_image",
              "generate_agenda_theme_image")),
    ("角色安排", ("get_roles", "assign_roles", "import_roles_sheet", "list_members")),
    ("社群貼文", ("list_posts", "get_post", "create_post", "update_post", "delete_post",
                  "generate_copy", "add_post_image", "remove_post_image",
                  "generate_post_image", "publish_post")),
    ("受控貼文", ("start_post", "submit_post", "review_post", "get_post_prefs", "update_post_prefs",
                  "list_post_templates", "upload_post_template", "update_post_template",
                  "delete_post_template", "download_post_template", "set_post_poster_photo",
                  "make_post_poster")),
    ("Email 行銷", ("list_emails", "get_email", "create_email", "update_email", "delete_email", "send_test_email",
                    "send_email", "control_email", "list_email_contacts", "save_email_contacts",
                    "delete_email_contact", "email_settings")),
    ("會員帳號", ("list_accounts", "create_members", "update_member", "approve_member", "remove_member",
                  "add_club_member", "set_member_clubs")),
    ("電子名牌", ("list_machines", "pair_machine", "update_machine", "retire_machine", "resend_badge",
                  "get_my_badge", "update_my_badge")),
    ("活動抽人", ("list_activities", "get_activity", "save_activity", "delete_activity", "save_activity_group",
                  "update_activity_people", "draw_activity")),
    ("Pathways", ("get_pathways", "update_pathways")),
)


@app.get("/api/mcp/catalog")
def mcp_catalog(request: Request, user: dict = Depends(get_current_user)):
    by_name = {t["name"]: t for t in MCP_TOOLS}
    placed = {n for _, names in _TOOL_GROUPS for n in names}
    groups = list(_TOOL_GROUPS)
    rest = tuple(t["name"] for t in MCP_TOOLS if t["name"] not in placed)
    if rest:
        groups.append(("其他", rest))     # a new tool shows up even before it is filed

    def tool(t):
        return {
            "name": t["name"], "title": t.get("title") or t["name"],
            "description": _TOOL_SUMMARY.get(t["name"])
                           or t["description"].split("。")[0] + "。",
            "scope": t["scope"], "scopeLabel": MCP_SCOPES.get(t["scope"], "") if t["scope"] else "",
            "minRole": _TOOL_MIN_ROLE.get(t["name"], "club_admin"),
            "readOnly": bool((t.get("annotations") or {}).get("readOnlyHint")),
        }

    return {
        "endpoint": _mcp_resource(request),
        "scopes": [{"key": k, "label": v, "default": k in MCP_DEFAULT_SCOPES}
                   for k, v in MCP_SCOPES.items()],
        "groups": [{"name": g, "tools": [tool(by_name[n]) for n in names if n in by_name]}
                   for g, names in groups],
        "role": user["role"],
    }


# ------------------------------------------------------------------ the endpoint
@app.post("/api/mcp")
async def mcp_endpoint(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        return _rpc_error(None, -32700, "Parse error", status=400)

    if not isinstance(body, dict):
        return _rpc_error(None, -32600, "不支援批次請求", status=400)
    req_id = body.get("id")
    method = body.get("method") or ""
    params = body.get("params") or {}
    meta = params.get("_meta") or {}

    # Authorization comes before any protocol check. An unauthenticated client
    # — or a connector's "check this server" probe — learns how to sign in
    # only from a 401 with the challenge; answering its first request with a
    # 400 about protocol fields leaves it with nowhere to go.
    caller = mcp_caller(request)      # raises 401 with the right challenge

    version = meta.get("io.modelcontextprotocol/protocolVersion")
    legacy = not version
    if legacy:
        # --- earlier revisions: initialize handshake, version in a header ---
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _rpc_ok(req_id, {
                "protocolVersion": asked if asked in MCP_LEGACY_VERSIONS
                                   else MCP_LEGACY_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": MCP_SERVER_INFO,
            }, legacy=True)
        # Absent header means 2025-03-26, per that revision.
        hdr_version = request.headers.get("mcp-protocol-version") or "2025-03-26"
        if hdr_version not in MCP_LEGACY_VERSIONS:
            return _rpc_error(req_id, -32602, "不支援這個協定版本", status=400,
                              data={"supported": list(MCP_PROTOCOL_VERSIONS
                                                      + MCP_LEGACY_VERSIONS)})
        if req_id is None:
            # A notification (notifications/initialized and friends): accepted,
            # nothing to answer.
            return Response(status_code=202)
        if method == "ping":
            return _rpc_ok(req_id, {}, legacy=True)
    else:
        # --- current revision: per-request fields in _meta ------------------
        if "io.modelcontextprotocol/clientCapabilities" not in meta:
            return _rpc_error(req_id, -32602,
                              "缺少 _meta 的 clientCapabilities", status=400)
        if version not in MCP_PROTOCOL_VERSIONS:
            return _rpc_error(req_id, -32022, "不支援這個協定版本", status=400,
                              data={"supported": list(MCP_PROTOCOL_VERSIONS)})

        # Headers must agree with the body. An intermediary routing on the
        # header and a server acting on the body must never see different
        # things; the spec makes the mismatch an error rather than letting
        # either side guess.
        hdr_version = request.headers.get("mcp-protocol-version")
        if hdr_version != version:
            return _rpc_error(req_id, -32020,
                              "MCP-Protocol-Version 標頭與內容不符", status=400)
        hdr_method = request.headers.get("mcp-method")
        if hdr_method != method:
            return _rpc_error(req_id, -32020, "Mcp-Method 標頭與內容不符", status=400)
        if method in ("tools/call", "resources/read", "prompts/get"):
            want = params.get("name") or params.get("uri") or ""
            if (request.headers.get("mcp-name") or "") != want:
                return _rpc_error(req_id, -32020, "Mcp-Name 標頭與內容不符", status=400)

    # Every tool is listed, whatever the token's scopes. A model only calls
    # tools it can see, so hiding publish_post from a token without `publish`
    # meant the step-up challenge below could never fire and the scope could
    # never be granted. Listed, the call gets a 403 naming the scope, and the
    # client takes the person back to the consent screen to decide.
    if method == "tools/list":
        return _rpc_ok(req_id, {"tools": [
            {k: v for k, v in t.items() if k in
             ("name", "title", "description", "inputSchema", "annotations", "_meta")}
            for t in MCP_TOOLS]}, legacy=legacy)

    if method == "tools/call":
        name = params.get("name")
        tool = next((t for t in MCP_TOOLS if t["name"] == name), None)
        if tool is None:
            return _rpc_error(req_id, -32602, f"沒有這個工具：{name}")
        if tool["scope"] is not None and tool["scope"] not in caller["scopes"]:
            # A scope challenge, not a plain refusal: the client can ask the
            # user to grant it and retry. (scope None: any valid token — only
            # whoami, which reads nothing but the caller's own identity.)
            require_scope(caller, tool["scope"], request)
        try:
            # Handlers are blocking (database, HTTP calls). Run inline, they
            # would stall this async endpoint's event loop, and with it the
            # whole API on the VM's single worker. export_agenda then
            # deadlocks: the agenda page it opens calls back into this API
            # and waits until the export itself has timed out.
            result = await run_in_threadpool(tool["handler"], caller, params.get("arguments") or {})
        except HTTPException as e:
            # The app's own refusals are things a model can act on — a missing
            # field, a wrong id, an unconnected platform — so they come back as
            # tool errors rather than protocol errors.
            result = _tool_text(str(e.detail), is_error=True)
        except Exception:
            result = _tool_text("工具執行失敗，請稍後再試", is_error=True)
        return _rpc_ok(req_id, result, legacy=legacy)

    # A JSON-RPC error rides on a 200: the HTTP request itself was fine.
    return _rpc_error(req_id, -32601, f"不支援這個方法：{method}")


@app.get("/api/mcp")
@app.delete("/api/mcp")
def mcp_endpoint_rejects(request: Request):
    """
    No server-initiated stream and no sessions to end, in any revision we
    speak: 405 is the documented answer to both for a stateless server.
    """
    return Response(status_code=405)
