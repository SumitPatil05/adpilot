"""Where meeting transcripts come from. Each source lists meetings that ended since a time
and returns them with their transcript. All three need an admin to allow it once (see
TEAMS.md); none of them joins the call itself.

* ``TeamsSource``: Microsoft Graph, app-only (the bot's own app registration) with the
  ``OnlineMeetingTranscript.Read.All`` application permission, for the organisers listed in
  ``ADPILOT_TEAMS_MEETING_ORGANIZERS`` (Entra user ids). Transcription must be on in the
  meeting, and Graph access to transcripts allowed in the Teams admin centre.
* ``ZoomSource``: a Zoom Server-to-Server OAuth app (account id, client id and secret) with
  the ``cloud_recording:read`` scopes; cloud recording with audio transcript turned on.
* ``MeetSource``: Google Meet REST API with a user's OAuth refresh token and the
  ``meetings.space.readonly`` scope; transcripts turned on in the meeting. Google deletes
  transcript entries 30 days after the call.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import httpx

from adpilot.meetings import Meeting, parse_vtt

IST = timezone(timedelta(hours=5, minutes=30))


def _local(iso: str | None) -> datetime | None:
    if not iso:
        return None
    d = datetime.fromisoformat(iso)
    return d.astimezone(IST).replace(tzinfo=None) if d.tzinfo else d


def _utc(d: datetime) -> str:
    return d.replace(tzinfo=IST).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class TeamsSource:
    name = "teams"
    GRAPH = "https://graph.microsoft.com/v1.0"

    def __init__(self, tenant_id: str, client_id: str, client_secret: str,
                 organizers: list[str], http: httpx.Client | None = None, token=None):
        self.tenant, self.cid, self.secret = tenant_id, client_id, client_secret
        self.organizers = organizers
        self.http = http or httpx.Client(timeout=60)
        self._token = token

    def token(self) -> str:
        if self._token:
            return self._token() if callable(self._token) else self._token
        r = self.http.post(
            f"https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0/token",
            data={"grant_type": "client_credentials", "client_id": self.cid,
                  "client_secret": self.secret,
                  "scope": "https://graph.microsoft.com/.default"})
        r.raise_for_status()
        return r.json()["access_token"]

    def meetings_since(self, since: datetime) -> list[Meeting]:
        h = {"Authorization": f"Bearer {self.token()}"}
        out = []
        for org in self.organizers:
            url = (f"{self.GRAPH}/users/{org}/onlineMeetings/getAllTranscripts("
                   f"meetingOrganizerUserId='{org}',startDateTime={_utc(since)})")
            while url:
                r = self.http.get(url, headers=h)
                r.raise_for_status()
                body = r.json()
                for t in body.get("value", []):
                    content = self.http.get(t["transcriptContentUrl"], headers=h,
                                            params={"$format": "text/vtt"})
                    content.raise_for_status()
                    title = "Teams meeting"
                    try:
                        mt = self.http.get(f"{self.GRAPH}/users/{org}/onlineMeetings/"
                                           f"{t['meetingId']}", headers=h)
                        if mt.status_code == 200:
                            title = mt.json().get("subject") or title
                    except httpx.HTTPError:
                        pass
                    out.append(Meeting("teams", t["id"], title, _local(t.get("createdDateTime")),
                                       parse_vtt(content.text)))
                url = body.get("@odata.nextLink")
        return out


class ZoomSource:
    name = "zoom"
    API = "https://api.zoom.us/v2"

    def __init__(self, account_id: str, client_id: str, client_secret: str,
                 http: httpx.Client | None = None):
        self.acct, self.cid, self.secret = account_id, client_id, client_secret
        self.http = http or httpx.Client(timeout=60)

    def token(self) -> str:
        r = self.http.post("https://zoom.us/oauth/token",
                           params={"grant_type": "account_credentials",
                                   "account_id": self.acct},
                           auth=(self.cid, self.secret))
        r.raise_for_status()
        return r.json()["access_token"]

    def meetings_since(self, since: datetime) -> list[Meeting]:
        tok = self.token()
        h = {"Authorization": f"Bearer {tok}"}
        params = {"from": since.date().isoformat(), "page_size": 100}
        out = []
        while True:
            r = self.http.get(f"{self.API}/users/me/recordings", headers=h, params=params)
            r.raise_for_status()
            body = r.json()
            for mt in body.get("meetings", []):
                start = _local(mt.get("start_time"))
                if start and start < since:
                    continue
                for f in mt.get("recording_files", []):
                    if f.get("file_type") != "TRANSCRIPT" or f.get("status") != "completed":
                        continue
                    v = self.http.get(f["download_url"], headers=h, follow_redirects=True)
                    v.raise_for_status()
                    out.append(Meeting("zoom", str(mt.get("uuid") or mt.get("id")),
                                       mt.get("topic") or "Zoom meeting", start,
                                       parse_vtt(v.text)))
            if not body.get("next_page_token"):
                break
            params["next_page_token"] = body["next_page_token"]
        return out


class MeetSource:
    name = "meet"
    API = "https://meet.googleapis.com/v2"

    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 http: httpx.Client | None = None):
        self.cid, self.secret, self.refresh = client_id, client_secret, refresh_token
        self.http = http or httpx.Client(timeout=60)

    def token(self) -> str:
        r = self.http.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "refresh_token", "client_id": self.cid,
            "client_secret": self.secret, "refresh_token": self.refresh})
        r.raise_for_status()
        return r.json()["access_token"]

    def _pages(self, url: str, key: str, h: dict, params: dict | None = None):
        params = dict(params or {})
        while True:
            r = self.http.get(url, headers=h, params=params)
            r.raise_for_status()
            body = r.json()
            yield from body.get(key, [])
            if not body.get("nextPageToken"):
                return
            params["pageToken"] = body["nextPageToken"]

    def meetings_since(self, since: datetime) -> list[Meeting]:
        h = {"Authorization": f"Bearer {self.token()}"}
        out = []
        recs = self._pages(f"{self.API}/conferenceRecords", "conferenceRecords", h,
                           {"filter": f'end_time>="{_utc(since)}"'})
        for rec in recs:
            people = {p["name"]: (p.get("signedinUser") or p.get("anonymousUser") or
                                  p.get("phoneUser") or {}).get("displayName", "Someone")
                      for p in self._pages(f"{self.API}/{rec['name']}/participants",
                                           "participants", h)}
            for tr in self._pages(f"{self.API}/{rec['name']}/transcripts", "transcripts", h):
                if tr.get("state") not in (None, "FILE_GENERATED", "ENDED"):
                    continue
                utt: list[tuple[str, str]] = []
                for e in self._pages(f"{self.API}/{tr['name']}/entries", "transcriptEntries",
                                     h):
                    who = people.get(e.get("participant"), "Someone")
                    if utt and utt[-1][0] == who:
                        utt[-1] = (who, utt[-1][1] + " " + e.get("text", ""))
                    else:
                        utt.append((who, e.get("text", "")))
                title = (rec.get("space") or "Google Meet call").split("/")[-1]
                out.append(Meeting("meet", tr["name"], f"Google Meet {title}",
                                   _local(rec.get("startTime")), utt))
        return out


def configured(s) -> list:
    """The sources the settings have credentials for."""
    import os
    out = []
    tenant, cid = os.environ.get("TENANT_ID"), os.environ.get("CLIENT_ID")
    secret = os.environ.get("CLIENT_SECRET")
    if tenant and cid and secret and s.teams_meeting_organizers:
        out.append(TeamsSource(tenant, cid, secret, [
            o.strip() for o in s.teams_meeting_organizers.split(",") if o.strip()]))
    if s.zoom_account_id and s.zoom_client_id and s.zoom_client_secret:
        out.append(ZoomSource(s.zoom_account_id, s.zoom_client_id,
                              s.zoom_client_secret.get_secret_value()))
    if s.google_client_id and s.google_client_secret and s.google_refresh_token:
        out.append(MeetSource(s.google_client_id, s.google_client_secret.get_secret_value(),
                              s.google_refresh_token.get_secret_value()))
    return out


def poll(assistant, now: datetime, since: datetime, sources: list | None = None,
         conversation: str | None = None) -> list[str]:
    """Process meetings that ended since ``since``; returns the recaps posted."""
    from adpilot.meetings import process
    recaps = []
    for src in sources if sources is not None else configured(assistant.s):
        for m in src.meetings_since(since):
            r = process(assistant, m, now, conversation or assistant.s.meeting_recap_to)
            if r:
                recaps.append(r)
    return recaps
