"""A club's agenda templates (議程版型), against a throwaway database."""
import json
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                                reason="TEST_DATABASE_URL not set")


@pytest.fixture(scope="module")
def index():
    import api.index as index
    return index


@pytest.fixture()
def club(index, monkeypatch):
    deleted = []
    monkeypatch.setattr(index, "R2_PUBLIC_URL", "https://r2.example")
    monkeypatch.setattr(index, "_store_delete", deleted.append)
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO clubs (name, template_key, settings) VALUES (%s,'standard',%s::jsonb)"
                        " RETURNING id", (f"TPL {uuid.uuid4().hex[:8]}", json.dumps({"venue": "會議室"})))
            cid = cur.fetchone()[0]
    yield {"id": cid, "deleted": deleted,
           "admin": {"username": "o", "role": "club_admin", "club_id": cid, "memberships": {}}}
    with index.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clubs WHERE id=%s", (cid,))


def url(cid, name):
    return f"https://r2.example/media/clubs/{cid}/{name}.docx"


def save(index, club, default=None, templates=(), user=None):
    req = index.AgendaTemplatesRequest(default={"name": "一般例會", **(default or {})}, templates=list(templates))
    return index.save_agenda_templates(club["id"], req, user or club["admin"])


def stored(index, cid):
    return next(c for c in index.list_clubs() if c["id"] == cid)


def test_a_club_admin_saves_templates_and_ids_stay(index, club):
    cid = club["id"]
    out = save(index, club, {"template_key": "china", "word_template_url_en": url(cid, "en")},
               [{"name": "演講比賽", "word_template_url": url(cid, "contest")}, {"name": "特別活動"}])
    ids = [t["id"] for t in out["templates"]]
    assert len(set(ids)) == 2 and all(ids)
    c = stored(index, cid)
    assert c["template_key"] == "china"
    assert c["settings"]["venue"] == "會議室"                      # other settings untouched
    assert c["settings"]["word_template_url_en"] == url(cid, "en")
    # Renaming keeps the id (agendas refer to it); dropping one deletes its file only.
    out = save(index, club, {"word_template_url_en": url(cid, "en")}, [{"id": ids[1], "name": "聯合例會"}])
    assert out["templates"][0]["id"] == ids[1]
    assert club["deleted"] == [f"media/clubs/{cid}/contest.docx"]


def test_bad_input_is_refused(index, club):
    cid = club["id"]
    for default, templates in [
        ({}, [{"name": "一般例會"}]),                                              # duplicate name
        ({}, [{"name": "  "}]),
        ({"template_key": "nope"}, []),
        ({"word_template_url": url(cid + 999, "x")}, []),                          # another club's file
        ({}, [{"name": "x", "word_template_url": "https://evil.example/x.docx"}]),
        ({}, [{"name": f"t{i}"} for i in range(21)]),
    ]:
        with pytest.raises(index.HTTPException) as e:
            save(index, club, default, templates)
        assert e.value.status_code == 400
    with pytest.raises(index.HTTPException) as e:
        save(index, club, user={**club["admin"], "club_id": cid + 999})
    assert e.value.status_code == 403


def test_saving_the_club_page_leaves_templates_alone(index, club):
    cid = club["id"]
    save(index, club, {"word_template_url": url(cid, "zh")}, [{"name": "演講比賽"}])
    before = stored(index, cid)["settings"]
    # A page opened before the templates were set sends stale values for them.
    index.update_club(cid, index.ClubRequest(name=f"TPL {uuid.uuid4().hex[:8]}", settings={
        "venue": "新地點", "word_template_url": None, "agenda_templates": []}), club["admin"])
    after = stored(index, cid)["settings"]
    assert after == {**before, "venue": "新地點"}
    assert club["deleted"] == []


def test_an_agendas_own_template_decides_its_layout(index):
    settings = {"agenda_templates": [{"id": "tabc", "name": "x", "template_key": "entrepreneur"}]}
    assert index._agenda_template_key({"templateId": "tabc"}, "china", settings) == "entrepreneur"
    assert index._agenda_template_key({"templateId": "tgone"}, "china", settings) == "china"
    assert index._agenda_template_key({}, None, None) == "standard"
