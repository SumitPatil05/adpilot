"""Meeting transcripts from Teams, Zoom and Google Meet, read without the real services."""
from datetime import datetime

import httpx

from adpilot.meetings import Meeting, candidate_asks, parse_vtt
from adpilot.meetings.sources import MeetSource, TeamsSource, ZoomSource

TEAMS_VTT = """WEBVTT

0f3b-1
00:00:01.000 --> 00:00:05.000
<v Priya Shah>Morning everyone. Quick one on Voltra.</v>

0f3b-2
00:00:05.000 --> 00:00:09.000
<v Priya Shah>Asha, can you bring Voltra's ACoS down to 15% this month?</v>

0f3b-3
00:00:09.000 --> 00:00:12.000
<v Asha>Sure, I'll do that.</v>
"""
ZOOM_VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
Rohan Mehta: Please pause the mixer grinder ads till Monday.

2
00:00:04.000 --> 00:00:06.000
Rohan Mehta: And send me Kelvora's pacing every evening at 6.
"""


def test_vtt_both_styles():
    t = parse_vtt(TEAMS_VTT)
    assert t[0][0] == "Priya Shah" and "ACoS down to 15%" in t[0][1]  # merged by speaker
    assert t[1] == ("Asha", "Sure, I'll do that.")
    z = parse_vtt(ZOOM_VTT)
    said = ("Please pause the mixer grinder ads till Monday. And send me Kelvora's pacing "
            "every evening at 6.")
    assert z == [("Rohan Mehta", said)]
    asks = candidate_asks(Meeting("teams", "1", "Weekly", None, t), "Asha")
    assert asks == [("Priya Shah", "Asha, can you bring Voltra's ACoS down to 15% this month?")]


def _client(routes):
    def handler(req: httpx.Request):
        for key, body in routes.items():
            if key in str(req.url):
                if isinstance(body, str):
                    return httpx.Response(200, text=body)
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": str(req.url)})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_teams_source():
    http = _client({
        "getAllTranscripts": {"value": [{
            "id": "tr1", "meetingId": "m1", "createdDateTime": "2026-12-24T05:00:00Z",
            "transcriptContentUrl": "https://graph.microsoft.com/v1.0/users/u1/"
                                    "onlineMeetings/m1/transcripts/tr1/content"}]},
        "/transcripts/tr1/content": TEAMS_VTT,
        "/onlineMeetings/m1": {"subject": "Voltra weekly"},
    })
    ms = TeamsSource("t", "c", "s", ["u1"], http=http, token="tok").meetings_since(
        datetime(2026, 12, 23))
    assert ms[0].title == "Voltra weekly" and ms[0].started_at == datetime(2026, 12, 24, 10, 30)
    assert ms[0].utterances[0][0] == "Priya Shah"


def test_zoom_source():
    http = _client({
        "zoom.us/oauth/token": {"access_token": "z"},
        "/users/me/recordings": {"meetings": [{
            "uuid": "abc==", "topic": "Kelvora sync", "start_time": "2026-12-24T06:00:00Z",
            "recording_files": [{"file_type": "TRANSCRIPT", "status": "completed",
                                 "download_url": "https://zoom.us/rec/download/t1"}]}]},
        "/rec/download/t1": ZOOM_VTT,
    })
    ms = ZoomSource("a", "c", "s", http=http).meetings_since(datetime(2026, 12, 23))
    assert ms[0].id == "abc==" and ms[0].title == "Kelvora sync"
    assert "mixer grinder" in ms[0].utterances[0][1]


def test_meet_source():
    http = _client({
        "oauth2.googleapis.com/token": {"access_token": "g"},
        "/conferenceRecords/r1/participants": {"participants": [
            {"name": "conferenceRecords/r1/participants/p1",
             "signedinUser": {"displayName": "Neha Rao"}}]},
        "/conferenceRecords/r1/transcripts/t1/entries": {"transcriptEntries": [
            {"participant": "conferenceRecords/r1/participants/p1",
             "text": "Let me know if Mirevo's spend crosses 40k today."}]},
        "/conferenceRecords/r1/transcripts": {"transcripts": [
            {"name": "conferenceRecords/r1/transcripts/t1", "state": "FILE_GENERATED"}]},
        "/conferenceRecords": {"conferenceRecords": [
            {"name": "conferenceRecords/r1", "space": "spaces/abc-defg-hij",
             "startTime": "2026-12-24T04:30:00Z"}]},
    })
    ms = MeetSource("c", "s", "r", http=http).meetings_since(datetime(2026, 12, 23))
    assert ms[0].utterances == [("Neha Rao", "Let me know if Mirevo's spend crosses 40k today.")]


def test_claude_reads_into_the_same_request(monkeypatch):
    import json
    from types import SimpleNamespace

    from adpilot.ai import gateway
    from adpilot.assistant.understand import claude_read
    monkeypatch.setattr(gateway, "foreign_terms", lambda db, pid, text: [])  # no database here
    monkeypatch.setattr(gateway, "_log", lambda *a, **k: None)

    class Stub:
        def __init__(self):
            self.calls = []
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

        def create(self, **kw):
            self.calls.append(kw)
            out = {"kind": "budget_change", "brand": "Kelvora Kitchen", "sku": "KEL-AF1",
                   "report": None, "metric": None, "value": None, "pct": 0.25,
                   "amount": None, "term": None, "every": None, "at": None, "first": None,
                   "until": "2026-12-28T00:00:00", "above": None, "missing": []}
            return SimpleNamespace(stop_reason="end_turn", content=[
                SimpleNamespace(type="text", text=json.dumps(out))])

    st = Stub()
    r = claude_read(st, "claude-opus-5-5", "give the air fryer a quarter more budget over the "
                    "weekend", datetime(2026, 12, 24, 11), ["Kelvora Kitchen"],
                    {"KEL-AF1": ("Kelvora 4L air fryer", "Kelvora Kitchen")}, [],
                    db=None, profile_id=3_100_000_002)
    assert (r.kind, r.brand, r.params["pct"], r.params["sku"]) == (
        "budget_change", "Kelvora Kitchen", 0.25, "KEL-AF1")
    assert r.until == "2026-12-28T00:00:00"
    call = st.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["fallbacks"] == "default"
    assert call["output_config"]["format"]["type"] == "json_schema"
