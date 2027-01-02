"""Email marketing: rendering, the list, the send queue and unsubscribing.

Nothing leaves the machine: Microsoft 365 is a fake that keeps what it is given.
"""
import email
import email.policy
import json
import os
import re
import uuid

import pytest

from api import _mail

BRAND = {"name": "測試分會", "logo": "", "footer": "台北市某路 1 號"}
DESIGN = _mail.clean_design({})


def html_of(blocks, **kw):
    return _mail.render("主旨", "", _mail.clean_blocks(blocks), DESIGN, BRAND, **kw)[0]


# ------------------------------------------------------------------ rendering (no database)
def test_text_is_escaped_and_marked_up():
    out = html_of([{"type": "text", "text": "<script>x</script> **粗** [官網](https://a.tw/?a=1&b=2)\n\n- 一\n- 二"}])
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<strong>粗</strong>" in out and 'href="https://a.tw/?a=1&amp;b=2"' in out and out.count("<li") == 2


@pytest.mark.parametrize("block", [
    {"type": "button", "label": "x", "url": "javascript:alert(1)"},
    {"type": "text", "text": "[x](javascript:alert)"},
    {"type": "image", "url": 'https://a.tw/"onerror=x'},
    {"type": "html", "text": "<b>"}])
def test_unsafe_blocks_are_refused(block):
    with pytest.raises(ValueError, match="第 1 個區塊"):
        _mail.clean_blocks([block])


def test_name_tag_and_tracked_links():
    blocks = [{"type": "text", "text": "{{姓名}} 您好 [一](https://a.tw)"}, {"type": "button", "label": "報名", "url": "https://b.tw"}]
    out = html_of(blocks, name="小華", track=lambda n: f"https://x/c/{n}")
    assert "小華 您好" in out and "https://x/c/0" in out and "https://x/c/1" in out and "https://b.tw" not in out
    assert "朋友 您好" in html_of(blocks)


def test_outlook_gets_both_sides_of_a_picture_and_cell_padding():
    blocks = [{"type": "image", "url": "https://a.tw/wide.png"}, {"type": "button", "label": "報名", "url": "https://b.tw"},
              {"type": "speakers", "items": [{"name": "甲", "photo": "https://a.tw/face.png"}]}]
    sizes = {"https://a.tw/wide.png": (1072, 520), "https://a.tw/face.png": (168, 168)}
    out = html_of(blocks, size=sizes.get)
    assert 'width="536" height="260"' in out and 'width="56" height="56"' in out and "mso-padding-alt:13px 30px" in out
    unread = html_of(blocks, size=lambda u: None)
    assert 'width="536" style' in unread and 'width="56" height="56"' in unread


def test_style_defaults_and_validation():
    assert _mail.clean_design({"logo": False}) == {"logo": False, "color": "#772432", "style": "classic"}
    with pytest.raises(ValueError, match="風格"):
        _mail.clean_design({"style": "unknown"})


def test_styles_change_layout_without_changing_content_or_links():
    blocks = _mail.clean_blocks([
        {"type": "heading", "text": "例會邀請"},
        {"type": "meeting", "rows": [{"label": "地點", "value": "會議室"}]},
        {"type": "button", "label": "報名", "url": "https://a.tw"},
    ])
    layouts, texts = set(), set()
    for style in _mail.STYLES:
        design = _mail.clean_design({"style": style, "color": "#125396"})
        out, plain = _mail.render("主旨", "", blocks, design, BRAND, unsubscribe="https://x/unsub",
                                  track=lambda i: f"https://x/c/{i}")
        assert all(x in out for x in ("例會邀請", "會議室", "#125396", "https://x/c/0", "https://x/unsub"))
        layouts.add(out)
        texts.add(plain)
    assert len(layouts) == len(_mail.STYLES) and len(texts) == 1


def styled(style, blocks):
    return _mail.render("主旨", "", _mail.clean_blocks(blocks), _mail.clean_design({"style": style}),
                        BRAND, name="小安", track=lambda n: f"https://x/c/{n}")


def test_cover_promotes_only_first_content_and_preserves_tracking_indices():
    blocks = [{"type": "text", "text": "[原文](https://page.tw)"},
              {"type": "heading", "text": "{{姓名}} <邀請>"},
              {"type": "image", "url": "https://a.tw/1.jpg?a=1&b=2", "link": "https://photo.tw"},
              {"type": "image", "url": "https://a.tw/2.jpg"},
              {"type": "button", "label": "立即報名", "url": "https://join.tw"},
              {"type": "meeting", "rows": [{"label": "時間", "value": "19:00"}]},
              {"type": "button", "label": "更多資訊", "url": "https://more.tw"}]
    out, plain = styled("cover", blocks)
    assert plain == styled("classic", blocks)[1]
    assert 'background="https://a.tw/1.jpg?a=1&amp;b=2"' in out and 'src="https://a.tw/2.jpg"' in out
    assert out.index("小安 &lt;邀請&gt;") < out.index("立即報名") < out.index("19:00") < out.index("原文")
    assert out.count("立即報名") == 1 and out.count("更多資訊") == 1
    assert all(f'href="https://x/c/{i}"' in out for i in range(4))
    assert "小安 &lt;邀請&gt;" in styled("cover", blocks[:2])[0]


def test_alternating_pairs_leave_standalone_images_and_text_intact():
    image = {"type": "image", "url": "https://a.tw/photo.jpg"}
    out, _ = styled("alternating", [image, {"type": "heading", "text": "副標題", "level": 2},
                                   {"type": "text", "text": "**第一段**"}, image,
                                   {"type": "text", "text": "第二段"}, image])
    assert out.index('dir="ltr" class="feature"') < out.index('dir="rtl" class="feature"')
    assert out.count('src="https://a.tw/photo.jpg"') == 3
    assert "副標題" in out and "<strong>第一段</strong>" in out and out.count("第二段") == 1


@pytest.mark.parametrize("count", [1, 2, 3, 12])
def test_speaker_pairs_preserve_odd_last_speaker_and_escape_copy(count):
    items = [{"name": f"林老師{i}", "title": "<分享>", "photo": "https://a.tw/p.png" if i % 2 else ""}
             for i in range(count)]
    out, _ = styled("cards", [{"type": "text", "text": "開場"}, {"type": "speakers", "items": items}])
    assert out.count('class="pair"') == (count + 1) // 2
    assert out.count("&lt;分享&gt;") == count and out.count('src="https://a.tw/p.png"') == count // 2
    assert ">林</td>" in out and out.index(f"林老師{count-1}") < out.index("開場")


def test_new_styles_keep_spacing_on_cells_for_word():
    blocks = [{"type": "image", "url": "https://a.tw/1.jpg"}, {"type": "heading", "text": "標題"},
              {"type": "button", "label": "報名", "url": "https://b.tw"},
              {"type": "meeting", "rows": [{"label": str(i), "value": "值"} for i in range(4)]},
              {"type": "image", "url": "https://a.tw/2.jpg"}, {"type": "text", "text": "內文"},
              {"type": "speakers", "items": [{"name": "林", "title": "講題", "note": "DL1"}]}]
    for style in ("cover", "alternating", "cards"):
        out, _ = styled(style, blocks)
        assert not re.findall(r'<div style="[^"]*padding', out)     # Word ignores padding on <div>
        assert 'align="left" class="cta"' not in out                # Word floats it over the heading
        assert out.count("table-layout:fixed;border-radius:10px") == 1                # one panel, however many rows


def test_color_default_follows_style_and_a_chosen_color_is_kept():
    assert _mail.clean_design({"style": "cards"})["color"] == "#22155e"
    blocks = _mail.clean_blocks([{"type": "button", "label": "報名", "url": "https://b.tw"}])
    for style in ("alternating", "cards"):
        design = _mail.clean_design({"style": style, "color": "#772432"})
        assert 'bgcolor="#772432"' in _mail.render("主旨", "", blocks, design, BRAND)[0]


def test_light_brand_keeps_button_color_and_readable_links():
    blocks = _mail.clean_blocks([{"type": "text", "text": "[官網](https://a.tw)"},
                                 {"type": "button", "label": "報名", "url": "https://b.tw"}])
    out, _ = _mail.render("主旨", "", blocks, _mail.clean_design({"color": "#ffff99"}), BRAND)
    assert 'bgcolor="#ffff99"' in out and "color:#000000;" in out
    assert 'href="https://a.tw" style="color:#273449;' in out


def test_empty_meeting_panel_is_omitted_in_both_versions():
    blocks = _mail.clean_blocks([{"type": "meeting", "title": "例會資訊", "rows": [{"label": "日期", "value": " "}]}])
    for version in _mail.render("主旨", "", blocks, DESIGN, BRAND):
        assert "例會資訊" not in version


def test_formats_outlook_cannot_show_are_reported():
    image = lambda u: [{"type": "image", "url": u}]
    assert _mail.problems("主旨", image("https://a.tw/x.webp"))
    assert not _mail.problems("主旨", image("https://a.tw/x.PNG"))


def test_starter_text_must_be_replaced():
    assert _mail.problems("主旨", [{"type": "text", "text": "（請填寫內容）"}])
    assert not _mail.problems("主旨", [{"type": "text", "text": "內容"}])


def test_mime_headers_survive():
    url = "https://clubtools.toastmasters.org.tw/api/email/u/" + "a" * 22
    raw = _mail.build_mime("club@example.org", "測試分會, Club", "a@b.tw", "王小明", "很長的主旨" * 15, "<p>嗨</p>", "嗨",
                           "r@example.org", url)
    assert f"<{url}>".encode() in raw            # whole: a wrapped or encoded URL is no unsubscribe link
    m = email.message_from_bytes(raw, policy=email.policy.default)
    assert m["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click" and m["Reply-To"] == "r@example.org"
    assert m["Subject"] == "很長的主旨" * 15 and m["From"].addresses[0].display_name == "測試分會, Club"
    assert m.get_body(("html",)).get_content().strip() == "<p>嗨</p>"
    sneaky = _mail.build_mime("c@e.org", "x\r\nBcc: z@z.tw", "a@b.tw", "", "s\r\nBcc: z@z.tw", "x", "x")
    assert email.message_from_bytes(sneaky)["Bcc"] is None


# ------------------------------------------------------------------ with a database
needs_db = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


class FakeM365:
    def __init__(self):
        self.sent, self.errors = [], {}

    def send(self, sender, mime):
        m = email.message_from_bytes(mime, policy=email.policy.default)
        to = m["To"].addresses[0].addr_spec
        if self.errors.get(to):
            raise self.errors[to].pop(0) if isinstance(self.errors[to], list) else self.errors[to]
        self.sent.append((sender, to, m))

    def to(self):
        return [t for _, t, _ in self.sent]


@pytest.fixture()
def env(monkeypatch):
    import api.index as index
    from fastapi.testclient import TestClient
    fake = FakeM365()
    monkeypatch.setattr(index, "_mail_client", fake)
    monkeypatch.setenv("MAIL_SENDER_DOMAIN", "example.org")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://club.test")
    monkeypatch.delenv("VERCEL", raising=False)
    tag = uuid.uuid4().hex[:8]

    class Env:
        pass
    e = Env()
    e.index, e.fake, e.tag = index, fake, tag
    with index.get_db() as conn:
        with conn.cursor() as cur:
            # Leftovers of a failed test must not be this one's queue.
            cur.execute("UPDATE email_campaigns SET status='cancelled' WHERE status IN ('scheduled','sending','paused')")
            ids = []
            for n in "AB":
                cur.execute("INSERT INTO clubs (name, name_zh, fee, settings) VALUES (%s,%s,'NT$150',"
                            " '{\"venue\": \"會議室\"}'::jsonb) RETURNING id", (f"{n} {tag}", f"{n}分會{tag}"))
                ids.append(cur.fetchone()[0])
            e.cid, e.other_cid = ids
            for name, cid, role, addr in (("off", e.cid, "club_admin", "Off"), ("mem", e.cid, "club_member", "mem"),
                                          ("noaddr", e.cid, "club_member", None), ("far", e.other_cid, "club_admin", "far")):
                cur.execute("INSERT INTO users (username, password_hash, role, club_id, status, name_zh, email)"
                            " VALUES (%s,'x',%s,%s,'active',%s,%s)",
                            (f"{name}_{tag}", role, cid, name, addr and f"{addr.lower()}_{tag}@example.org"))
                index._ensure_membership(cur, f"{name}_{tag}")
            cur.execute("INSERT INTO agendas (username, data, meeting_date, club_id) VALUES (%s,%s::jsonb,'2027-02-03',%s)"
                        " RETURNING id", (f"off_{tag}", json.dumps({
                            "meetingDate": "2027-02-03", "timeRange": "19:00 ~ 21:00", "meetingTheme": "勇氣",
                            "speeches": [{"speaker": "Cat, DL1", "title": "破冰"}]}), e.cid))
            e.aid = cur.fetchone()[0]
            cur.execute("INSERT INTO club_post_prefs (club_id, prefs) VALUES (%s, %s::jsonb)",
                        (e.cid, json.dumps({"register_url": "https://example.org/r"})))
    user = lambda n, role, cid: {"username": f"{n}_{tag}", "role": role, "club_id": cid, "memberships": {cid: role}}
    e.officer, e.far = user("off", "club_admin", e.cid), user("far", "club_admin", e.other_cid)
    e.member = user("mem", "club_member", e.cid)
    e.admin = {"username": "sysadmin", "role": "system_admin", "club_id": None, "memberships": {}}
    e.addr = lambda n: f"{n}_{tag}@example.org"
    e.web = TestClient(index.app)

    def api(user, method, path, body=None):
        index.app.dependency_overrides[index.get_current_user] = lambda: user
        try:
            return e.web.request(method, "/api" + path, json=body)
        finally:
            index.app.dependency_overrides.clear()
    e.api = api

    def tool(user, tool_name, **args):
        handler = next(t for t in index.MCP_TOOLS if t["name"] == tool_name)["handler"]
        try:
            return handler(user, args)
        except index.HTTPException as err:
            return index._tool_text(str(err.detail), is_error=True)
    e.tool = tool

    def drain(limit=50):
        for _ in range(limit):
            if index._mail_tick() == 5:
                return
        raise AssertionError("the queue never emptied")
    e.drain = drain
    assert api(e.admin, "PUT", f"/email-settings?club_id={e.cid}", {"sender_email": f"club{tag}@example.org"}).status_code == 200
    yield e
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clubs WHERE id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM users WHERE username LIKE %s", (f"%\\_{tag}",))


def draft(e, **fields):
    r = e.api(e.officer, "POST", "/emails", {})
    eid = r.json()["id"]
    body = {"subject": "嗨 {{姓名}}", "blocks": [{"type": "text", "text": "內容"}, {"type": "button", "label": "報名", "url": "https://go.tw/x"}],
            "audience": {"members": True, "contacts": True}, **fields}
    assert e.api(e.officer, "PUT", f"/emails/{eid}", body).status_code == 200
    return eid


def guests(e, *names, **kw):
    return e.api(e.officer, "POST", "/email-contacts",
                 {"contacts": [{"email": e.addr(n), "name": n, **kw} for n in names], "consent": True, "source": "例會"})


def send(e, eid, **kw):
    code = e.api(e.officer, "GET", f"/emails/{eid}/preflight").json()["confirm"]
    return e.api(e.officer, "POST", f"/emails/{eid}/send", {"confirm": code, **kw})


def get(e, eid):
    return e.api(e.officer, "GET", f"/emails/{eid}").json()


@needs_db
def test_send_reaches_everyone_once(env):
    guests(env, "g1", "mem")                                   # mem is a member too
    eid = draft(env)
    assert send(env, eid).json()["count"] == 3
    assert env.fake.sent == []                                 # the request itself sends nothing
    env.drain()
    assert sorted(env.fake.to()) == sorted(map(env.addr, ("off", "mem", "g1")))
    sender, _, m = env.fake.sent[0]
    assert sender == f"club{env.tag}@example.org" and m["Subject"] == "嗨 mem"
    got = get(env, eid)
    assert got["status"] == "sent" and got["counts"]["sent"] == 3
    env.drain()
    assert len(env.fake.sent) == 3
    assert send(env, eid).status_code == 409
    assert env.api(env.officer, "PUT", f"/emails/{eid}", {"subject": "x"}).status_code == 409
    assert env.api(env.officer, "DELETE", f"/emails/{eid}").status_code == 409


@needs_db
def test_changed_email_or_list_needs_confirming_again(env):
    eid = draft(env)
    code = env.api(env.officer, "GET", f"/emails/{eid}/preflight").json()["confirm"]
    guests(env, "late")
    assert env.api(env.officer, "POST", f"/emails/{eid}/send", {"confirm": code}).status_code == 409
    code = env.api(env.officer, "GET", f"/emails/{eid}/preflight").json()["confirm"]
    env.api(env.officer, "PUT", f"/emails/{eid}", {"subject": "改了"})
    assert env.api(env.officer, "POST", f"/emails/{eid}/send", {"confirm": code}).status_code == 409


@needs_db
def test_unsubscribe_holds_from_then_on(env):
    guests(env, "g1", "g2")
    eid = draft(env, audience={"contacts": True})
    send(env, eid)
    env.index._mail_tick()                                     # g1 has it, g2 is still waiting
    link = env.fake.sent[0][2]["List-Unsubscribe"].strip("<>").replace("https://club.test", "")
    assert "確定取消訂閱" in env.web.get(link).text
    people = lambda: {c["name"]: c["unsubscribed"] for c in env.api(env.officer, "GET", "/email-contacts").json()["contacts"]}
    assert people() == {"g1": False, "g2": False}              # opening the link is not enough
    assert env.web.post(link, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    assert people()["g1"] is True
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO email_suppressions (club_id, email) VALUES (%s,%s)", (env.cid, env.addr("g2")))
    env.drain()
    assert env.fake.to() == [env.addr("g1")]                   # g2 left the list while queued
    assert guests(env, "g1").json()["unsubscribed"] == 1       # importing again changes nothing
    assert env.api(env.officer, "GET", f"/emails/{draft(env, audience={'contacts': True})}/preflight").json()["count"] == 0
    env.web.post(link, data={"undo": "1"})
    assert people()["g1"] is False
    assert env.web.get("/api/email/u/nope").status_code == 404


@needs_db
def test_clicks_count_and_only_go_where_the_email_said(env):
    guests(env, "g1")
    eid = draft(env, audience={"contacts": True})
    send(env, eid)
    env.drain()
    body = env.fake.sent[0][2].get_body(("html",)).get_content()
    link = body.split("https://club.test/api/email/c/")[1].split('"')[0]
    for _ in range(2):
        r = env.web.get("/api/email/c/" + link, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "https://go.tw/x"
    assert env.web.get("/api/email/c/" + link[:-1] + "7", follow_redirects=False).status_code == 404
    got = get(env, eid)
    assert got["counts"]["clicked"] == 1 and got["links"] == [{"url": "https://go.tw/x", "people": 1}]


@needs_db
def test_errors_from_microsoft(env):
    err = _mail.MailError
    guests(env, "busy", "bad", "lost", "ok")
    env.fake.errors = {env.addr("busy"): [err("retry", "太快", 7)], env.addr("bad"): [err("failed", "地址不存在")],
                       env.addr("lost"): err("unknown", "斷線")}
    eid = draft(env, audience={"contacts": True})
    send(env, eid)
    assert env.index._mail_tick() == 7                         # told to slow down: wait, then the same one
    env.drain()
    assert sorted(env.fake.to()) == sorted([env.addr("busy"), env.addr("ok")])
    got = get(env, eid)
    assert got["status"] == "sent" and (got["counts"]["failed"], got["counts"]["unknown"]) == (1, 1)
    env.api(env.officer, "POST", f"/emails/{eid}/action", {"action": "retry_failed"})
    env.drain()
    assert env.addr("bad") in env.fake.to() and env.addr("lost") not in env.fake.to()


@needs_db
def test_setup_error_pauses_and_resumes(env):
    guests(env, "g1")
    eid = draft(env, audience={"contacts": True})
    env.fake.errors = {env.addr("g1"): [_mail.MailError("config", "沒有權限")]}
    send(env, eid)
    env.drain()
    got = get(env, eid)
    assert (got["status"], got["error"], got["counts"]["queued"]) == ("paused", "沒有權限", 1)
    env.api(env.officer, "POST", f"/emails/{eid}/action", {"action": "resume"})
    env.drain()
    assert get(env, eid)["status"] == "sent" and len(env.fake.sent) == 1


@needs_db
def test_schedule_and_stop(env):
    guests(env, "g1")
    eid = draft(env, audience={"contacts": True})
    assert send(env, eid, scheduled_at="2020-01-01T09:00").status_code == 400
    from datetime import datetime, timedelta
    assert send(env, eid, scheduled_at=(datetime.now() + timedelta(days=3)).isoformat()).status_code == 202
    env.drain()
    assert get(env, eid)["status"] == "scheduled" and not env.fake.sent
    env.api(env.officer, "POST", f"/emails/{eid}/action", {"action": "stop"})
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE email_campaigns SET scheduled_at=NOW() - INTERVAL '1 hour' WHERE id=%s", (eid,))
    env.drain()
    assert get(env, eid)["counts"]["cancelled"] == 1 and not env.fake.sent


@needs_db
def test_a_copy_cut_off_by_a_restart_is_not_sent_twice(env):
    guests(env, "g1")
    eid = draft(env, audience={"contacts": True})
    send(env, eid)
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE email_campaigns SET status='sending' WHERE id=%s", (eid,))
            cur.execute("UPDATE email_recipients SET status='sending', claimed_at=NOW() - INTERVAL '1 hour'"
                        " WHERE campaign_id=%s", (eid,))
    env.drain()
    got = get(env, eid)
    assert got["status"] == "sent" and got["counts"]["unknown"] == 1 and not env.fake.sent


@needs_db
def test_who_may_do_what(env):
    eid = draft(env)
    assert env.api(env.member, "GET", "/emails").status_code == 403
    for method, path in (("GET", ""), ("DELETE", ""), ("GET", "/preflight"), ("POST", "/test")):
        assert env.api(env.far, method, f"/emails/{eid}{path}", {} if method == "POST" else None).status_code == 404
    assert env.api(env.officer, "GET", f"/email-contacts?club_id={env.other_cid}").status_code == 403
    put = lambda who, body, cid=env.cid: env.api(who, "PUT", f"/email-settings?club_id={cid}", body).status_code
    assert put(env.officer, {"sender_email": "boss@example.org"}) == 403
    assert put(env.officer, {"footer": "地址"}) == 200
    assert put(env.admin, {"sender_email": "x@gmail.com"}) == 400
    assert put(env.admin, {"sender_email": f"club{env.tag}@example.org"}, env.other_cid) == 400     # taken
    assert env.api(env.officer, "POST", "/email-contacts", {"contacts": [{"email": "a@b.tw"}]}).status_code == 400
    assert env.api(env.officer, "POST", f"/emails/{eid}/test", {"to": "stranger@example.org"}).status_code == 400
    assert env.api(env.officer, "POST", f"/emails/{eid}/test", {}).json()["to"] == env.addr("off")
    assert env.fake.sent[0][2]["Subject"].startswith("[測試]")


@needs_db
def test_starting_from_a_meeting_and_a_post(env):
    made = env.api(env.officer, "POST", "/emails", {"template": "invite", "agenda_id": env.aid}).json()["id"]
    got = get(env, made)
    assert "勇氣" in got["subject"]
    assert got["design"]["style"] == "classic"
    design = {**got["design"], "style": "journal"}
    assert env.api(env.officer, "PUT", f"/emails/{made}", {"design": design}).status_code == 200
    assert get(env, made)["design"] == design
    rows = {r["label"]: r["value"] for b in got["blocks"] if b["type"] == "meeting" for r in b["rows"]}
    assert rows["日期"] == "2027/2/3（三）" and rows["地點"] == "會議室" and rows["費用"] == "NT$150"
    assert [b["items"][0]["name"] for b in got["blocks"] if b["type"] == "speakers"] == ["Cat"]
    assert "請填寫" in "".join(env.api(env.officer, "GET", f"/emails/{made}/preflight").json()["problems"])
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO social_posts (club_id, kind, title, body, review_state) VALUES (%s,'promo','宣傳｜來吧',"
                        " '文案','pending') RETURNING id", (env.cid,))
            pid = cur.fetchone()[0]
    assert env.api(env.officer, "POST", "/emails", {"post_id": pid}).status_code == 403
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE social_posts SET review_state='approved' WHERE id=%s", (pid,))
    got = get(env, env.api(env.officer, "POST", "/emails", {"post_id": pid}).json()["id"])
    assert got["subject"] == "來吧" and any(b.get("text") == "文案" for b in got["blocks"])
    for template in ("blank", "recap", "newsletter"):
        assert env.api(env.officer, "POST", "/emails", {"template": template}).status_code == 201
    assert env.api(env.far, "POST", "/emails", {}).status_code == 403        # no mailbox of its own yet
    assert env.api(env.admin, "PUT", f"/email-settings?club_id={env.other_cid}",
                   {"sender_email": f"far{env.tag}@example.org"}).status_code == 200
    assert env.api(env.far, "POST", "/emails", {"agenda_id": env.aid}).status_code == 400


@needs_db
def test_a_club_without_a_mailbox_cannot_use_email(env):
    eid = draft(env)
    assert env.api(env.admin, "PUT", f"/email-settings?club_id={env.cid}", {"sender_email": ""}).status_code == 200
    assert guests(env, "g1").status_code == 403
    assert env.api(env.officer, "POST", "/emails", {}).status_code == 403
    assert env.api(env.officer, "PUT", f"/emails/{eid}", {"subject": "x"}).status_code == 403
    assert env.tool(env.officer, "create_email", subject="x")["isError"]


# ------------------------------------------------------------------ MCP
@needs_db
def test_mcp_send_takes_two_steps(env):
    guests(env, "g1")
    made = env.tool(env.officer, "create_email", template="blank", subject="主旨", blocks=[{"type": "text", "text": "內容"}],
                    audience={"contacts": True})
    eid = made["structuredContent"]["id"]
    first = env.tool(env.officer, "send_email", email_id=eid)["structuredContent"]
    env.drain()
    assert first["needsConfirmation"] and first["count"] == 1 and not env.fake.sent
    assert env.tool(env.officer, "send_email", email_id=eid, confirm="wrong")["isError"]
    assert not env.tool(env.officer, "send_email", email_id=eid, confirm=first["confirm"])["isError"]
    env.drain()
    assert env.fake.to() == [env.addr("g1")]
    bad = env.tool(env.officer, "create_email", blocks=[{"type": "nope"}])
    assert bad["isError"] and len(env.tool(env.officer, "list_emails")["structuredContent"]["emails"]) == 1


@needs_db
def test_new_abilities_need_new_consent(env):
    scope = {t["name"]: t["scope"] for t in env.index.MCP_TOOLS}
    assert scope["send_email"] == scope["send_test_email"] == "email:send"
    assert scope["list_email_contacts"] == "email:write" and scope["list_accounts"] == "members:write"
    assert not set(env.index.MCP_SENSITIVE_SCOPES) & set(env.index.MCP_DEFAULT_SCOPES)


@needs_db
def test_mcp_members(env):
    t = env.tag
    assert env.tool(env.member, "list_accounts")["isError"]
    made = env.tool(env.officer, "create_members", members=[{"name_zh": "新人", "name_en": f"New {t}"}])["structuredContent"]
    new = made["results"][0]["username"]
    assert len(made["temporaryPassword"]) >= 10
    assert not env.tool(env.officer, "update_member", username=new, email=f"new_{t}@example.org")["isError"]
    row = next(a for a in env.tool(env.officer, "list_accounts")["structuredContent"]["accounts"] if a["username"] == new)
    assert row["email"] == f"new_{t}@example.org" and row["nameZh"] == "新人"       # the name was left alone
    assert env.tool(env.far, "update_member", username=new, level="DL1")["isError"]
    first = env.tool(env.officer, "remove_member", username=new)
    assert first["structuredContent"]["needsConfirmation"]
    assert env.tool(env.officer, "remove_member", username=new, confirm_username=new)["structuredContent"]["removed"] == "account"
    assert env.tool(env.officer, "set_member_clubs", username=f"mem_{t}", memberships=[])["isError"]
    assert not env.tool(env.admin, "set_member_clubs", username=f"mem_{t}", memberships=[
        {"club_id": env.cid}, {"club_id": env.other_cid, "role": "club_admin"}])["isError"]
    with env.index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET status='pending' WHERE username=%s", (f"noaddr_{t}",))
    assert [a["username"] for a in env.tool(env.officer, "list_accounts", pending=True)["structuredContent"]["accounts"]] == [f"noaddr_{t}"]
    assert not env.tool(env.officer, "approve_member", username=f"noaddr_{t}")["isError"]
    assert not env.tool(env.far, "add_club_member", who=f"noaddr_{t}")["isError"]


@needs_db
def test_mcp_activities(env):
    t = env.tag
    assert env.tool(env.member, "list_activities")["isError"]
    assert env.tool(env.officer, "save_activity", name="   ")["isError"]
    aid = env.tool(env.officer, "save_activity", name="聯合例會", status="ACTIVE")["structuredContent"]["activityId"]
    gid = env.tool(env.officer, "save_activity_group", activity_id=aid, name="紅隊")["structuredContent"]["groupId"]
    people = {"activity_id": aid, "usernames": [f"mem_{t}", f"off_{t}"]}
    assert env.tool(env.officer, "update_activity_people", **people, checked_in=True)["isError"]      # not in it yet
    assert not env.tool(env.officer, "update_activity_people", **people, add=True, checked_in=True, group_id=gid)["isError"]
    act = env.tool(env.officer, "get_activity", activity_id=aid)["structuredContent"]
    assert [(p["groupId"], bool(p["checkedInAt"]), p["problem"]) for p in act["participants"]] == [(gid, True, "NO_BADGE")] * 2
    assert env.tool(env.officer, "draw_activity", activity_id=aid)["isError"]                          # nobody has a badge
    assert env.tool(env.far, "get_activity", activity_id=aid)["isError"]
    env.tool(env.officer, "update_activity_people", activity_id=aid, usernames=[f"mem_{t}"], remove=True)
    env.tool(env.officer, "save_activity_group", activity_id=aid, group_id=gid, delete=True)
    assert env.tool(env.officer, "delete_activity", activity_id=aid)["structuredContent"]["needsConfirmation"]
    assert not env.tool(env.officer, "delete_activity", activity_id=aid, confirm_name="聯合例會")["isError"]
    assert env.tool(env.officer, "get_activity", activity_id=aid)["isError"]


@needs_db
def test_mcp_pathways_and_badge(env):
    before = env.tool(env.member, "get_pathways")["structuredContent"]
    p = before["projects"][0]
    assert env.tool(env.officer, "update_pathways", projects=[{"en": p["en"], "zh": "x"}])["isError"]
    assert env.tool(env.admin, "update_pathways", projects=[{"en": "No Such Project", "zh": "x"}])["isError"]
    assert not env.tool(env.admin, "update_pathways", projects=[{"en": p["en"], "zh": "測試名稱"}])["isError"]
    after = env.tool(env.member, "get_pathways")["structuredContent"]
    assert after["projects"][0]["zh"] == "測試名稱"
    env.tool(env.admin, "update_pathways", projects=[{"en": p["en"], "zh": p["zh"]}])
    assert env.tool(env.member, "get_pathways")["structuredContent"] == before                       # nothing else moved
    assert env.tool(env.member, "get_my_badge")["structuredContent"] == {"badge": None}
    assert env.tool(env.member, "update_my_badge", fields={"name": "x"})["isError"]
    names = env.tool(env.officer, "list_members")["structuredContent"]["members"]
    assert all("username" in m for m in names)
    assert all("username" not in m for m in env.tool(env.member, "list_members")["structuredContent"]["members"])


@needs_db
def test_a_club_always_sends_under_its_own_name(env):
    club = lambda **kw: {"name": f"A {env.tag}", "name_zh": f"A分會{env.tag}", **kw}
    path = f"/email-settings?club_id={env.cid}"
    assert env.api(env.officer, "PUT", path, {"sender_name": f"B分會{env.tag}", "footer": "x"}).status_code == 200
    guests(env, "g1")
    send(env, draft(env, audience={"contacts": True}))
    env.drain()
    assert env.fake.sent[0][2]["From"].addresses[0].display_name == f"A分會{env.tag}"
    rename = lambda **kw: env.api(env.officer, "PUT", f"/clubs/{env.cid}", club(**kw)).status_code
    for field in ("name", "name_zh", "name_en"):
        assert rename(**{field: f" b分會{env.tag} "}) == 400 and rename(**{field: f"B {env.tag}"}) == 400
    assert rename() == 200 and rename(name_zh=f"新A{env.tag}") == 200
