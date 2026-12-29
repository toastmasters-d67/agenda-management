import pytest
from api.index import _apply_agenda_fields, HTTPException


def test_workshop_patch_preserves_speech_slots_and_independent_awards_duration():
    data = {"speeches": [{"speaker": "A"}, {"speaker": "B", "duration": "60'"}]}
    _apply_agenda_fields(data, {"speeches": [None, {
        "sessionType": "workshop", "introduction": "Intro", "speakerBio": "現任\n－ Position"}],
        "durationOverrides": {"closingMins": 4, "awardsMins": 1}})
    assert data["speeches"][0]["speaker"] == "A"
    assert data["speeches"][1]["duration"] == "60'"
    assert data["speeches"][1]["speakerBio"] == "現任\n－ Position"
    assert data["durationOverrides"]["awardsMins"] == "1"
    with pytest.raises(HTTPException):
        _apply_agenda_fields(data, {"speeches": [{"sessionType": "invalid"}]})


def test_speaker_bold_is_stored_as_a_boolean():
    data = {"speeches": [{"speaker": "A"}]}
    _apply_agenda_fields(data, {"speeches": [{"speakerBold": True}]})
    assert data["speeches"][0]["speakerBold"] is True
    _apply_agenda_fields(data, {"speeches": [{"speakerBold": False}]})
    assert data["speeches"][0]["speakerBold"] is False
    with pytest.raises(HTTPException):
        _apply_agenda_fields(data, {"speeches": [{"speakerBold": "false"}]})


def test_upcoming_dates_is_an_agenda_text_field():
    data = {}
    assert _apply_agenda_fields(data, {"upcomingDates": "1/19、2/2"}) == ["upcomingDates"]
    assert data["upcomingDates"] == "1/19、2/2"
