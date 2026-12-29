"""MCP tools added with the PostGenerator merge, against a throwaway database.

Handlers are called the way the MCP endpoint calls them: (caller, args).
"""
import base64
import io
import json
import os
import uuid
import zipfile

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                                reason="TEST_DATABASE_URL not set")


@pytest.fixture(scope="module")
def index():
    import api.index as index
    return index


@pytest.fixture()
def env(index):
    tag = uuid.uuid4().hex[:8]
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO clubs (name, name_zh, fee, settings) VALUES (%s,%s,'NTD150',%s::jsonb)"
                        " RETURNING id", (f"MCP {tag}", f"MCP 分會{tag}",
                                         json.dumps({"venue": "會議室", "timeRange": "19:00 ~ 21:00"})))
            cid = cur.fetchone()[0]
            cur.execute("INSERT INTO users (username, password_hash, role, club_id, status)"
                        " VALUES (%s,'x','club_admin',%s,'active')", (f"off_{tag}", cid))
            cur.execute("INSERT INTO agendas (username, data, meeting_date, club_id) VALUES (%s,%s::jsonb,%s,%s)"
                        " RETURNING id", (f"off_{tag}", json.dumps({
                            "meetingDate": "2026-12-01", "meetingTheme": "希望 Hope", "tme": "Amy",
                            "timer": "Ben", "speeches": [{"speaker": "Cat"}], "evaluators": ["Dan"]}),
                                          "2026-12-01", cid))
            aid = cur.fetchone()[0]
            cur.execute("INSERT INTO club_post_prefs (club_id, prefs) VALUES (%s, %s::jsonb)",
                        (cid, json.dumps({"register_url": "https://example.org/r"})))
    officer = {"username": f"off_{tag}", "role": "club_admin", "club_id": cid, "memberships": {}}
    admin = {"username": "sysadmin_test", "role": "system_admin", "club_id": cid, "memberships": {}}
    yield {"cid": cid, "aid": aid, "officer": officer, "admin": admin}
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clubs WHERE id=%s", (cid,))
            cur.execute("DELETE FROM users WHERE username=%s", (f"off_{tag}",))


def call(index, name, caller, args):
    tool = next(t for t in index.MCP_TOOLS if t["name"] == name)
    return tool["handler"](caller, args)


def test_new_tools_are_registered_with_valid_scopes(index):
    names = {t["name"] for t in index.MCP_TOOLS}
    for n in ("start_post", "submit_post", "get_post_prefs", "update_post_prefs", "list_post_templates",
              "make_post_poster", "set_word_template", "set_custom_roles", "list_machines",
              "pair_machine", "update_machine", "set_post_poster_photo", "download_post_template"):
        assert n in names
    assert all(t["scope"] in (None, *index.MCP_SCOPES) for t in index.MCP_TOOLS)


def test_two_stage_post_with_the_callers_own_ai(index, env):
    from api._postgen.infrastructure.llm.fake import FakeLLMClient
    args = {"agenda_id": env["aid"], "kind": "recap", "role_notes": {"Cat": "講得很好"}}
    brief = call(index, "start_post", env["officer"], args)
    assert not brief["isError"]
    schema = brief["structuredContent"]["content_schema"]
    assert "roleHighlights" in schema["properties"]
    text = brief["content"][0]["text"]
    assert "三條不可違反的紅線" in text and "Cat" in text
    # The "user's AI" writes the content (here: the fake model, from the same prompt).
    system, user = text.split("=== 本次資料與任務（user）===")
    content = FakeLLMClient().generate("", user, {"name": "emit_canonical_content",
                                                 "input_schema": schema})
    out = call(index, "submit_post", env["officer"], {**args, "content": content})
    assert not out["isError"], out["content"][0]["text"]
    post = out["structuredContent"]["post"]
    assert post["reviewState"] == "pending"
    assert "Dan" in post["governance"]["aiWrittenHighlights"]
    assert "Cat" not in post["governance"]["aiWrittenHighlights"]


def test_submit_with_wrong_names_is_refused_not_saved(index, env):
    args = {"agenda_id": env["aid"], "kind": "recap"}
    content = {"postType": "POST_REVIEW", "opening": "x",
               "roleHighlights": [{"name": "冒名者", "roleType": "總主持人", "highlight": "x"}]}
    out = call(index, "submit_post", env["officer"], {**args, "content": content})
    assert out["isError"] and "沒有存檔" in out["content"][0]["text"]


def test_generate_copy_reports_the_governed_post_instead_of_blanking_it(index, env):
    created = call(index, "create_post", env["officer"], {"club_id": env["cid"], "kind": "promo",
                                                          "agenda_id": env["aid"]})
    pid = created["structuredContent"]["id"] if "id" in created["structuredContent"] else created["structuredContent"]["postId"]
    out = call(index, "generate_copy", env["officer"], {"post_id": pid})
    assert not out["isError"], out["content"][0]["text"]
    post = call(index, "get_post", env["officer"], {"post_id": pid})["structuredContent"]
    assert post["reviewState"] == "pending"
    assert "希望" in post["variants"]["facebook"]["text"] and post["body"]


def test_post_prefs_tools(index, env):
    out = call(index, "update_post_prefs", env["officer"],
               {"prefs": {"brand_signature": "一起說話。", "fixed_hashtags": ["#MCP"]}})
    assert not out["isError"]
    got = call(index, "get_post_prefs", env["officer"], {})["structuredContent"]
    assert got["prefs"]["brand_signature"] == "一起說話。" and got["prefs"]["fixed_hashtags"] == ["#MCP"]
    tpls = call(index, "list_post_templates", env["officer"], {})["structuredContent"]["templates"]
    assert any(t["source"] == "builtin" for t in tpls)


def _docx(text: str) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml",
                   f'<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return base64.b64encode(buf.getvalue()).decode()


class _FakeR2:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = (Body, ContentType)


def test_word_template_tool_checks_then_stores(index, env, monkeypatch):
    fake = _FakeR2()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    bad = call(index, "set_word_template", env["admin"],
               {"club_id": env["cid"], "file_base64": _docx("{{#演講}}{{講題}} {{總主持人")})
    assert bad["isError"] and not fake.objects
    ok = call(index, "set_word_template", env["admin"],
              {"club_id": env["cid"], "file_base64": _docx("{{#演講}}{{講題}}{{/演講}} {{總主持人}}")})
    assert not ok["isError"] and len(fake.objects) == 1
    club = call(index, "get_club", env["admin"], {"club_id": env["cid"]})["structuredContent"]
    assert club["settings"]["word_template_url"] == ok["structuredContent"]["url"]
    cleared = call(index, "set_word_template", env["admin"], {"club_id": env["cid"], "clear": True})
    assert not cleared["isError"]
    # A club admin manages their own club's template, not another club's.
    own = call(index, "set_word_template", env["officer"],
               {"club_id": env["cid"], "lang": "en", "file_base64": _docx("{{總主持人}}")})
    assert not own["isError"]
    with pytest.raises(index.HTTPException):
        call(index, "set_word_template", env["officer"], {"club_id": env["cid"] + 999, "clear": True})


def test_custom_roles_keep_their_ids(index, env):
    first = call(index, "set_custom_roles", env["admin"],
                 {"club_id": env["cid"], "roles": [{"zh": "攝影師"}, {"zh": "  "}]})
    roles = first["structuredContent"]["roles"]
    assert len(roles) == 1 and roles[0]["id"].startswith("r")
    renamed = call(index, "set_custom_roles", env["admin"],
                   {"club_id": env["cid"], "roles": [{"id": roles[0]["id"], "zh": "攝影組", "en": "Photo"}]})
    assert renamed["structuredContent"]["roles"][0]["id"] == roles[0]["id"]


def test_update_club_takes_the_display_switches_as_booleans(index, env):
    out = call(index, "update_club", env["admin"], {"club_id": env["cid"], "settings": {"show_logo": False}})
    assert not out["isError"]
    assert out["structuredContent"]["settings"]["show_logo"] is False


def test_update_club_takes_default_durations_as_minutes(index, env):
    out = call(index, "update_club", env["admin"], {"club_id": env["cid"], "settings": {
        "defaultReceptionMins": 15, "defaultIntermissionMins": "10", "defaultTopicsMins": ""}})
    assert not out["isError"]
    st = out["structuredContent"]["settings"]
    assert st["defaultReceptionMins"] == "15" and st["defaultIntermissionMins"] == "10"
    assert "defaultTopicsMins" not in st          # blank = back to auto
    with pytest.raises(index.HTTPException):
        call(index, "update_club", env["admin"], {"club_id": env["cid"], "settings": {"defaultTopicsMins": "十五"}})


def test_update_agenda_sets_and_clears_block_durations(index, env):
    out = call(index, "update_agenda", env["officer"], {"agenda_id": env["aid"], "fields": {
        "durationOverrides": {"receptionMins": 15, "topicsMins": "15"}}})
    assert not out["isError"]
    out = call(index, "update_agenda", env["officer"], {"agenda_id": env["aid"], "fields": {
        "durationOverrides": {"receptionMins": None}}})
    assert not out["isError"]
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM agendas WHERE id=%s", (env["aid"],))
            do = cur.fetchone()[0]["durationOverrides"]
    assert do["receptionMins"] == "" and do["topicsMins"] == "15" and do["intermissionMins"] == ""
    for bad in ({"lunchMins": 5}, {"topicsMins": -1}):
        with pytest.raises(index.HTTPException):
            call(index, "update_agenda", env["officer"], {"agenda_id": env["aid"], "fields": {"durationOverrides": bad}})


def test_machine_tools(index, env):
    out = call(index, "list_machines", env["officer"], {})
    assert not out["isError"] and out["structuredContent"]["machines"] == []
    with pytest.raises(index.HTTPException):
        call(index, "pair_machine", env["officer"], {"code": "000000", "username": env["officer"]["username"]})


def test_catalogue_lists_the_new_tools(index, env):
    from fastapi.testclient import TestClient
    token = index.make_token(env["officer"]["username"])
    r = TestClient(index.app).get("/api/mcp/catalog", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert "start_post" in json.dumps(r.json(), ensure_ascii=False)


def test_members_cannot_use_the_officer_only_machine_tools(index, env):
    member = {**env["officer"], "role": "club_member"}
    for name, args in (("pair_machine", {"code": "123456", "username": "x"}),
                       ("update_machine", {"machine_id": 1, "name": "x"}),
                       ("list_machines", {})):
        with pytest.raises(index.HTTPException) as e:
            call(index, name, member, args)
        assert e.value.status_code == 403


def test_review_post_follows_the_web_rules(index, env):
    from api._postgen.infrastructure.llm.fake import FakeLLMClient
    args = {"agenda_id": env["aid"], "kind": "recap"}
    brief = call(index, "start_post", env["officer"], args)
    user = brief["content"][0]["text"].split("=== 本次資料與任務（user）===")[1]
    content = FakeLLMClient().generate("", user, {"name": "emit_canonical_content",
                                                 "input_schema": brief["structuredContent"]["content_schema"]})
    post = call(index, "submit_post", env["officer"], {**args, "content": content})["structuredContent"]["post"]
    tool = next(t for t in index.MCP_TOOLS if t["name"] == "review_post")
    assert tool["scope"] == "publish" and tool["annotations"]["destructiveHint"]
    with pytest.raises(index.HTTPException) as e:
        call(index, "review_post", env["officer"], {"post_id": post["id"], "action": "approve"})
    assert e.value.status_code == 400
    names = post["governance"]["aiWrittenHighlights"]
    out = call(index, "review_post", env["officer"],
               {"post_id": post["id"], "action": "approve", "confirmed": names})
    assert out["structuredContent"]["post"]["reviewState"] == "approved"
    member = {**env["officer"], "role": "club_member"}
    with pytest.raises(index.HTTPException):
        call(index, "review_post", member, {"post_id": post["id"], "action": "reject"})


def _pptx_b64(text: str) -> str:
    from pptx import Presentation
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = text
    buf = io.BytesIO()
    prs.save(buf)
    return base64.b64encode(buf.getvalue()).decode()


def test_poster_template_tools(index, env, monkeypatch):
    fake = _FakeR2()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    with pytest.raises(index.HTTPException):                 # missing required marks → refused, nothing stored
        call(index, "upload_post_template", env["officer"],
             {"use": "PRE_EVENT", "file_base64": _pptx_b64("{{HEADLINE}}")})
    assert not fake.objects
    marks = " ".join("{{%s}}" % k for k in ("HEADLINE", "THEME", "DATE", "TIME", "VENUE", "FEE", "REGISTER_URL"))
    out = call(index, "upload_post_template", env["officer"],
               {"use": "PRE_EVENT", "name": "我們的海報", "file_base64": _pptx_b64(marks + " {{WHATEVER}}")})
    row = out["structuredContent"]
    assert row["source"] == "upload" and len(fake.objects) == 1 and row["warnings"]
    (key,) = fake.objects
    assert key.startswith(f"media/clubs/{env['cid']}/")
    up = call(index, "update_post_template", env["officer"], {"template_id": row["id"], "enabled": False})
    assert up["structuredContent"]["enabled"] is False
    call(index, "delete_post_template", env["officer"], {"template_id": row["id"]})
    names = [t["id"] for t in call(index, "list_post_templates", env["officer"], {})["structuredContent"]["templates"]]
    assert row["id"] not in names


class _FakeR2Reads(_FakeR2):
    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key][0])}


def _jpeg_b64():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "blue").save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def test_poster_photos_through_mcp(index, env, monkeypatch):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    fake = _FakeR2Reads()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    monkeypatch.setattr(index, "R2_PUBLIC_URL", "https://r2.example")
    created = call(index, "create_post", env["officer"], {"club_id": env["cid"], "kind": "recap",
                                                          "agenda_id": env["aid"]})
    pid = created["structuredContent"]["postId"]
    call(index, "generate_copy", env["officer"], {"post_id": pid})
    gov = call(index, "get_post", env["officer"], {"post_id": pid})["structuredContent"]["governance"]
    call(index, "review_post", env["officer"], {"post_id": pid, "action": "approve",
                                                "confirmed": gov["aiWrittenHighlights"]})

    bad = call(index, "set_post_poster_photo", env["officer"],
               {"post_id": pid, "role": "冒名者", "image_base64": _jpeg_b64()})
    assert bad["isError"] and "Cat" in bad["content"][0]["text"]
    assert not fake.objects                                  # refused before uploading
    for args in ({"slot": "PHOTO_GROUP"}, {"role": "Cat"}):
        out = call(index, "set_post_poster_photo", env["officer"],
                   {"post_id": pid, "image_base64": _jpeg_b64(), **args})
        assert not out["isError"], out["content"][0]["text"]
    post = call(index, "get_post", env["officer"], {"post_id": pid})["structuredContent"]
    assert post["images"] == []                              # never attached to the post itself
    assert set(post["governance"]["posterPhotos"]["rolePhotos"]) == {"Cat"}
    assert all("/poster-photos/" in k for k in fake.objects)

    # No photos given: the saved ones are used, and kept.
    out = call(index, "make_post_poster", env["officer"], {"post_id": pid})
    assert not out["isError"] and "2 張照片" in out["content"][0]["text"]
    data = next(b for k, (b, _) in fake.objects.items() if k.endswith(".pptx"))
    slides = list(Presentation(io.BytesIO(data)).slides)
    pics = [sum(sh.shape_type == MSO_SHAPE_TYPE.PICTURE for sh in s.shapes) for s in slides]
    assert pics[0] == 1 and pics[-1] == 1 and sum(pics) == 3
    gov = call(index, "get_post", env["officer"], {"post_id": pid})["structuredContent"]["governance"]
    assert set(gov["posterPhotos"]["rolePhotos"]) == {"Cat"}

    out = call(index, "set_post_poster_photo", env["officer"], {"post_id": pid, "role": "Cat", "clear": True})
    assert out["structuredContent"]["rolePhotos"] == {}
    with pytest.raises(index.HTTPException):                 # someone else's file
        call(index, "make_post_poster", env["officer"],
             {"post_id": pid, "photos": {"PHOTO_GROUP": "https://elsewhere.example/a.jpg"}})


def test_download_post_template_and_copy_model_check(index, env, monkeypatch):
    fake = _FakeR2()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    out = call(index, "download_post_template", env["officer"], {"template_id": "recap_yellow_v1"})
    assert not out["isError"] and out["structuredContent"]["url"].endswith("recap_yellow_v1.pptx")
    ((key, (body, _)),) = fake.objects.items()
    assert key.startswith(f"media/clubs/{env['cid']}/templates/") and body[:2] == b"PK"
    assert call(index, "download_post_template", env["officer"], {"template_id": "nope"})["isError"]

    created = call(index, "create_post", env["officer"], {"club_id": env["cid"], "kind": "promo",
                                                          "agenda_id": env["aid"]})
    out = call(index, "generate_copy", env["officer"],
               {"post_id": created["structuredContent"]["postId"], "provider": "openai",
                "model": "claude-sonnet-5-5"})
    assert out["isError"] and "gpt-6-luna" in out["content"][0]["text"]


def test_free_copy_goes_through_the_engine_clients(index, monkeypatch):
    from api._postgen.core.exceptions import LLMError

    class Boom:
        def generate(self, system, user, tool):
            assert tool["name"] == "emit_social_copy" and tool["input_schema"]["type"] == "object"
            raise LLMError("Claude 拒絕產生這則內容", "請調整補充指示後再試。")

    monkeypatch.setattr(index, "_engine_llm", lambda *a: Boom())
    with pytest.raises(index.HTTPException) as e:
        index._write_copy("anthropic", "k", "sys", "user", {"type": "object", "properties": {}},
                          {"id": "claude-haiku-4-5"})
    assert e.value.status_code == 502 and "拒絕" in e.value.detail


def test_platform_list_is_the_shared_file(index):
    import json as _json
    spec = _json.load(open(os.path.join(os.path.dirname(index.__file__), "..", "lib",
                                        "socialPlatforms.json"), encoding="utf-8"))
    assert index.SOCIAL_PLATFORMS == tuple(p["key"] for p in spec["platforms"])


class _FakeR2Deletes(_FakeR2):
    def __init__(self):
        super().__init__()
        self.deleted = []

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)


def test_word_templates_per_language_and_old_files_are_deleted(index, env, monkeypatch):
    fake = _FakeR2Deletes()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    monkeypatch.setattr(index, "R2_PUBLIC_URL", "https://r2.example")
    doc = _docx("{{總主持人}}")
    zh = call(index, "set_word_template", env["admin"], {"club_id": env["cid"], "file_base64": doc})
    en = call(index, "set_word_template", env["admin"], {"club_id": env["cid"], "lang": "en", "file_base64": doc})
    club = call(index, "get_club", env["admin"], {"club_id": env["cid"]})["structuredContent"]
    assert club["settings"]["word_template_url"] == zh["structuredContent"]["url"]
    assert club["settings"]["word_template_url_en"] == en["structuredContent"]["url"]
    # Replacing the English one deletes its old file and leaves the Chinese one.
    call(index, "set_word_template", env["admin"], {"club_id": env["cid"], "lang": "en", "file_base64": doc})
    assert fake.deleted == [en["structuredContent"]["url"].split("https://r2.example/")[1]]
    call(index, "set_word_template", env["admin"], {"club_id": env["cid"], "clear": True})
    assert zh["structuredContent"]["url"].split("https://r2.example/")[1] in fake.deleted


def test_saving_the_club_without_a_template_deletes_only_this_clubs_file(index, monkeypatch):
    fake = _FakeR2Deletes()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    monkeypatch.setattr(index, "R2_PUBLIC_URL", "https://r2.example")
    before = {"word_template_url": "https://r2.example/media/clubs/7/a.docx",
              "word_template_url_en": "https://r2.example/media/clubs/8/someone-elses.docx"}
    index._drop_replaced_word_templates(7, before, {})
    assert fake.deleted == ["media/clubs/7/a.docx"]
    fake.deleted.clear()
    index._drop_replaced_word_templates(7, before, dict(before))      # unchanged → nothing deleted
    assert fake.deleted == []


def test_word_render_says_unavailable_without_libreoffice(index, env, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert index.word_render_status(user=env["officer"]) == {"available": False}
    with pytest.raises(index.HTTPException) as e:
        index.word_render(index.WordRenderRequest(docx=_docx("x")), user=env["officer"])
    assert e.value.status_code == 503


def test_agenda_templates_through_mcp(index, env, monkeypatch):
    fake = _FakeR2Deletes()
    monkeypatch.setattr(index, "_r2", lambda: fake)
    monkeypatch.setattr(index, "R2_PUBLIC_URL", "https://r2.example")
    who = env["officer"]

    def templates():
        return call(index, "list_agenda_templates", who, {})["structuredContent"]["templates"]

    assert [(t["id"], t["isDefault"]) for t in templates()] == [("default", True)]
    call(index, "set_word_template", who, {"club_id": env["cid"], "file_base64": _docx("{{總主持人}}")})
    default_url = templates()[0]["word_template_url"]

    bad = call(index, "save_agenda_template", who, {"name": "演講比賽", "file_base64": _docx("{{總主持人")})
    assert bad["isError"] and len(templates()) == 1
    made = call(index, "save_agenda_template", who, {"name": "演講比賽", "file_base64": _docx("{{總主持人}}")})
    t = made["structuredContent"]["template"]
    # A refused save leaves no file behind.
    stored = set(fake.objects)
    with pytest.raises(index.HTTPException):
        call(index, "save_agenda_template", who, {"name": "演講比賽", "file_base64": _docx("{{總主持人}}")})
    assert set(fake.objects) - stored == set(fake.deleted)

    # An agenda picks it by name; an unknown name lists what there is.
    made = call(index, "create_agenda", who, {"fields": {"meetingDate": "2026-12-08"}, "template": "演講比賽"})
    aid = made["structuredContent"]["agendaId"]
    assert "演講比賽" in made["content"][0]["text"]
    tid = lambda: call(index, "get_agenda", who, {"agenda_id": aid})["structuredContent"]["data"]["templateId"]
    assert tid() == t["id"]
    with pytest.raises(index.HTTPException) as e:
        call(index, "update_agenda", who, {"agenda_id": aid, "template": "沒有這個"})
    assert "演講比賽" in e.value.detail
    assert not call(index, "update_agenda", who, {"agenda_id": aid, "template": "default"})["isError"]
    assert tid() == ""
    call(index, "update_agenda", who, {"agenda_id": aid, "template": t["id"]})

    # Renaming keeps the id and the file; the default's Word file is untouched throughout.
    call(index, "save_agenda_template", who, {"template": "演講比賽", "name": "聯合例會", "template_key": "china"})
    now = templates()
    assert now[1] == {**t, "name": "聯合例會", "template_key": "china", "isDefault": False}
    assert now[0]["word_template_url"] == default_url
    assert call(index, "save_agenda_template", who, {"template": "default", "clear_word": True})["isError"]

    assert call(index, "delete_agenda_template", who, {"template": "default"})["isError"]
    gone = call(index, "delete_agenda_template", who, {"template": "聯合例會"})
    assert gone["structuredContent"]["agendasAffected"] == 1
    assert [x["word_template_url"] for x in templates()] == [default_url]
    assert t["word_template_url"].split("https://r2.example/")[1] in fake.deleted

    member = {**who, "role": "club_member"}
    assert not call(index, "list_agenda_templates", member, {})["isError"]
    for name, args in (("save_agenda_template", {"name": "x"}), ("delete_agenda_template", {"template": "x"})):
        with pytest.raises(index.HTTPException) as e:
            call(index, name, member, args)
        assert e.value.status_code == 403
    with pytest.raises(index.HTTPException):
        call(index, "save_agenda_template", who, {"club_id": env["cid"] + 999, "name": "x"})


def test_machine_reasons_and_retiring(index, env):
    serial = f"MCP-{uuid.uuid4().hex[:8]}"
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO machines (serial, club_id) VALUES (%s, %s) RETURNING id", (serial, env["cid"]))
            mid = cur.fetchone()[0]
    who = env["officer"]
    row = lambda: call(index, "list_machines", who, {})["structuredContent"]["machines"][0]
    try:
        call(index, "update_machine", who, {"machine_id": mid, "status": "disabled", "reason": "DEVICE_LOST",
                                            "description": "忘在會場"})
        assert (row()["status"], row()["statusReason"], row()["statusNote"]) == ("disabled", "DEVICE_LOST", "忘在會場")
        with pytest.raises(index.HTTPException) as e:
            call(index, "update_machine", who, {"machine_id": mid, "status": "active", "reason": "found it"})
        assert e.value.status_code == 400
        call(index, "update_machine", who, {"machine_id": mid, "status": "active"})
        assert row()["statusReason"] == "ADMIN_ACTION"

        args = {"machine_id": mid, "reason": "DAMAGED"}
        for extra in ({}, {"confirm_serial": "wrong"}):
            asked = call(index, "retire_machine", who, {**args, **extra})
            assert asked["structuredContent"]["needsConfirmation"] and row()["status"] == "pending"
            assert "無法復原" in asked["structuredContent"]["message"]
        done = call(index, "retire_machine", who, {**args, "confirm_serial": serial})
        assert done["structuredContent"]["status"] == "RETIRED" and row()["status"] == "retired"
        assert call(index, "retire_machine", who, {**args, "confirm_serial": serial})["isError"]
        with pytest.raises(index.HTTPException) as e:
            call(index, "retire_machine", {**who, "role": "club_member"}, args)
        assert e.value.status_code == 403
    finally:
        with index.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM machines WHERE id=%s", (mid,))
