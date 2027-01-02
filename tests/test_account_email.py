"""Reset a password, and confirm a sign-up, by email. Nothing leaves the machine."""
import os
import re
import time

import pytest

from api import _mail
from tests.test_email import env, needs_db  # noqa: F401  (env is the fixture)

pytestmark = needs_db
DOMAIN = "toastmasters.org.tw"


@pytest.fixture()
def acc(env, monkeypatch):
    monkeypatch.setenv("MAIL_SYSTEM_SENDER", "noreply@example.org")
    monkeypatch.delenv("SIGNUP_EMAIL_DOMAIN", raising=False)
    run(env, "DELETE FROM account_tokens")
    env.post = lambda path, **body: env.web.post("/api/auth" + path, json=body)
    env.signup = lambda n="new", **kw: env.post("/register/email", **{
        "username": f"{n}_{env.tag}", "name_en": "New", "name_zh": "新人", "club_id": env.cid,
        "email": f"{n}-{env.tag}@{DOMAIN}", **kw})
    env.login = lambda n, pw: env.post("/login", username=f"{n}_{env.tag}", password=pw)
    return env


def run(e, sql, *args):
    with e.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else None


def link(e, n=-1):
    html, text = (e.fake.sent[n][2].get_body((k,)).get_content() for k in ("html", "plain"))
    got = re.search(r"https://club\.test/reset-password\?token=([\w-]{43})", text)
    assert got and got.group(0) in html
    return got.group(1)


def earlier(e):
    """As if the emails so far were sent a while ago."""
    run(e, "UPDATE account_tokens SET created_at = created_at - INTERVAL '2 minutes'")


def test_reset_changes_the_password_once_and_ends_old_logins(acc):
    old = acc.index.make_token(f"mem_{acc.tag}")
    me = lambda t: acc.web.get("/api/auth/verify", headers={"Authorization": f"Bearer {t}"}).status_code
    assert me(old) == 200
    assert acc.post("/forgot-password", account=acc.addr("mem").upper()).json() == {"ok": True}
    sender, to, _ = acc.fake.sent[0]
    assert (sender, to) == ("noreply@example.org", acc.addr("mem"))
    t = link(acc)
    for _ in range(2):                                         # looking does not use it up
        assert acc.post("/email-link", token=t).json()["purpose"] == "reset"
    assert acc.post("/email-link/complete", token=t, new_password="123").status_code == 400
    time.sleep(1.1)                                            # logins are dated to the second
    assert acc.post("/email-link/complete", token=t, new_password="newpass1").status_code == 200
    assert me(old) == 401
    r = acc.login("mem", "newpass1")
    assert r.status_code == 200 and me(r.json()["token"]) == 200
    assert acc.post("/email-link/complete", token=t, new_password="again123").status_code == 400
    assert t not in str(run(acc, "SELECT * FROM account_tokens"))


def test_forgot_tells_nothing(acc):
    acc.signup("wait")
    acc.fake.sent.clear()
    for who in ("nobody", f"noaddr_{acc.tag}", f"wait_{acc.tag}", f"wait-{acc.tag}@{DOMAIN}"):
        r = acc.post("/forgot-password", account=who)
        assert (r.status_code, r.json()) == (200, {"ok": True})
    assert acc.fake.sent == []


def test_links_expire_and_follow_the_address_on_file(acc):
    acc.post("/forgot-password", account=f"mem_{acc.tag}")
    t = link(acc)
    run(acc, "UPDATE users SET email=%s WHERE username=%s", acc.addr("moved"), f"mem_{acc.tag}")
    assert acc.post("/email-link", token=t).status_code == 400
    run(acc, "UPDATE users SET email=%s WHERE username=%s", acc.addr("mem"), f"mem_{acc.tag}")
    assert acc.post("/email-link", token=t).status_code == 200
    run(acc, "UPDATE account_tokens SET expires_at = NOW()")
    assert acc.post("/email-link/complete", token=t, new_password="newpass1").status_code == 400


def test_emails_are_limited(acc):
    ask = lambda: acc.post("/forgot-password", account=f"mem_{acc.tag}")
    ask(), ask()
    assert len(acc.fake.sent) == 1                             # one a minute
    for _ in range(8):
        earlier(acc), ask()
    assert len(acc.fake.sent) == acc.index.ACCOUNT_MAILS_PER_ADDRESS


def test_signup_is_active_once_the_mailbox_is_confirmed(acc):
    assert acc.signup().status_code == 200
    assert acc.login("new", "").status_code == 401
    row = lambda: next(u for u in acc.api(acc.officer, "GET", "/users").json() if u["username"] == f"new_{acc.tag}")
    assert row()["status"] == "pending" and row()["verifyEmail"] == f"new-{acc.tag}@{DOMAIN}" and not row()["email"]
    t = link(acc)
    info = acc.post("/email-link", token=t).json()
    assert info["purpose"] == "verify" and info["clubName"] == f"A {acc.tag}"
    assert acc.post("/email-link/complete", token=t, new_password="newpass1").status_code == 200
    got = acc.login("new", "newpass1").json()
    assert got["role"] == "club_member" and got["club_id"] == acc.cid and got["must_change_pw"] is False
    assert row()["status"] == "active" and row()["email"] == f"new-{acc.tag}@{DOMAIN}"
    assert acc.signup("other", email=f"new-{acc.tag}@{DOMAIN}").status_code == 400


@pytest.mark.parametrize("email", [
    "a@gmail.com", "a@toastmasters.org.tw.evil.com", "a@eviltoastmasters.org.tw", "a@x.toastmasters.org.tw",
    "a+1@toastmasters.org.tw", "a@b@toastmasters.org.tw", "", "@toastmasters.org.tw"])
def test_signup_needs_a_mailbox_of_ours(acc, email):
    assert acc.signup(email=email).status_code == 400
    assert acc.fake.sent == [] and not run(acc, "SELECT 1 FROM users WHERE username=%s", f"new_{acc.tag}")


def test_signup_can_be_sent_again_but_not_taken_over(acc):
    acc.signup()
    assert acc.signup().status_code == 429
    earlier(acc)
    assert acc.signup(email=f"thief-{acc.tag}@{DOMAIN}").status_code == 400
    assert acc.signup(club_id=acc.other_cid).status_code == 200
    assert run(acc, "SELECT club_id FROM club_memberships WHERE username=%s", f"new_{acc.tag}") == [(acc.other_cid,)]
    assert acc.post("/email-link", token=link(acc)).status_code == 200
    earlier(acc)
    assert acc.signup("mem").status_code == 400                # an existing account


def test_two_signups_with_one_mailbox(acc):
    same = f"same-{acc.tag}@{DOMAIN}"
    acc.signup("one", email=same)
    earlier(acc)
    acc.signup("two", email=same)
    first, second = link(acc, 0), link(acc, 1)
    assert acc.post("/email-link/complete", token=first, new_password="newpass1").status_code == 200
    assert acc.post("/email-link/complete", token=second, new_password="newpass1").status_code == 409
    assert run(acc, "SELECT status FROM users WHERE username=%s", f"two_{acc.tag}") == [("pending",)]


def test_admin_can_still_decide(acc):
    acc.signup()
    t = link(acc)
    assert acc.api(acc.officer, "DELETE", f"/users/new_{acc.tag}/reject").status_code == 200
    assert acc.post("/email-link", token=t).status_code == 400
    acc.signup("yes")
    assert acc.api(acc.officer, "PUT", f"/users/yes_{acc.tag}/approve").status_code == 200
    assert acc.post("/email-link/complete", token=link(acc), new_password="newpass1").status_code == 200
    assert acc.login("yes", "newpass1").status_code == 200


def test_a_failed_send_can_be_tried_again_at_once(acc):
    to = f"new-{acc.tag}@{DOMAIN}"
    acc.fake.errors = {to: [_mail.MailError("config", "沒有權限")]}
    assert acc.signup().status_code == 502
    acc.fake.errors = {}
    assert acc.signup().status_code == 200 and acc.fake.to() == [to]


def test_email_never_repeats_what_a_stranger_typed(acc):
    acc.signup(username=f"evil.com_{acc.tag}", name_zh="<b>中獎 https://evil.com")
    m = acc.fake.sent[0][2]
    for kind in ("html", "plain"):
        assert "evil" not in m.get_body((kind,)).get_content() and "中獎" not in m.get_body((kind,)).get_content()


def test_off_until_the_sender_is_set(acc, monkeypatch):
    assert acc.web.get("/api/auth/email/config").json() == {"reset": True, "signupDomain": DOMAIN}
    monkeypatch.delenv("MAIL_SYSTEM_SENDER")
    assert acc.web.get("/api/auth/email/config").json() == {"reset": False, "signupDomain": ""}
    assert acc.post("/forgot-password", account="x").status_code == 503
    assert acc.signup().status_code == 503


def test_club_admin_cannot_redirect_another_admins_reset(acc):
    run(acc, "UPDATE club_memberships SET role='club_admin' WHERE username=%s", f"noaddr_{acc.tag}")
    put = lambda n, addr: acc.api(acc.officer, "PUT", f"/users/{n}_{acc.tag}",
                                  {"name_en": "A", "name_zh": "甲", "level": "TM", "email": addr}).status_code
    assert put("noaddr", acc.addr("mine")) == 403
    assert put("noaddr", "") == 200                            # unchanged: the form always sends it
    run(acc, "UPDATE users SET role='system_admin' WHERE username=%s", f"mem_{acc.tag}")
    assert put("mem", acc.addr("mine")) == 403 and put("mem", acc.addr("mem")) == 200
    assert put("off", acc.addr("off2")) == 200                 # their own


# ------------------------------------------------------------------ a club's own sending mailbox
def ask_code(e, who, addr):
    return e.api(who, "POST", "/email-settings/sender", {"email": addr})


def enter(e, who, code):
    return e.api(who, "POST", "/email-settings/sender/confirm", {"code": code})


def code_in(e):
    return re.search(r"^(\d{6})\s*$", e.fake.sent[-1][2].get_body(("plain",)).get_content(), re.M).group(1)


def sender_of(e, who):
    return e.api(who, "GET", "/email-settings").json()["senderEmail"]


def test_a_club_sets_its_mailbox_with_a_code(acc):
    new = acc.addr("clubbox")
    assert ask_code(acc, acc.member, new).status_code == 403
    assert ask_code(acc, acc.officer, new).status_code == 200
    assert acc.fake.to() == [new] and sender_of(acc, acc.officer) != new
    code = code_in(acc)
    assert enter(acc, acc.far, code).status_code == 400        # another club's admin
    wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
    assert enter(acc, acc.officer, wrong).status_code == 400
    assert enter(acc, acc.officer, code).status_code == 200
    assert sender_of(acc, acc.officer) == new and sender_of(acc, acc.far) == ""
    assert enter(acc, acc.officer, code).status_code == 400    # once


def test_sender_codes_cannot_be_guessed_or_kept(acc):
    before = sender_of(acc, acc.officer)
    ask_code(acc, acc.officer, acc.addr("box"))
    code = code_in(acc)
    for n in range(1, acc.index.SENDER_CODE_TRIES + 1):
        enter(acc, acc.officer, f"{(int(code) + n) % 10 ** 6:06d}")
    assert enter(acc, acc.officer, code).status_code == 400
    assert ask_code(acc, acc.officer, acc.addr("box")).status_code == 429
    run(acc, "UPDATE email_sender_codes SET created_at = created_at - INTERVAL '2 minutes'")
    assert ask_code(acc, acc.officer, acc.addr("box")).status_code == 200
    run(acc, "UPDATE email_sender_codes SET created_at = created_at - INTERVAL '16 minutes'")
    assert enter(acc, acc.officer, code_in(acc)).status_code == 400
    assert sender_of(acc, acc.officer) == before


def test_which_mailboxes_a_club_may_ask_for(acc, monkeypatch):
    for addr in ("x@gmail.com", "", "noreply@example.org", f"club{acc.tag}@example.org"):
        assert ask_code(acc, acc.far, addr).status_code == 400
    assert acc.fake.sent == []
    monkeypatch.delenv("MAIL_SYSTEM_SENDER")
    assert ask_code(acc, acc.far, acc.addr("box")).status_code == 503


def test_mailbox_taken_while_the_code_was_on_its_way(acc):
    box = acc.addr("box")
    ask_code(acc, acc.far, box)
    code = code_in(acc)
    assert acc.api(acc.admin, "PUT", f"/email-settings?club_id={acc.cid}", {"sender_email": box}).status_code == 200
    assert enter(acc, acc.far, code).status_code == 400 and sender_of(acc, acc.far) == ""
