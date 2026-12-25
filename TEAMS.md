# AdPilot as a team member: chat, Teams and meetings

AdPilot works under a name (`ADPILOT_AGENT_NAME`, default **Asha**) as the account
executive on your brands. Managers give it tasks the way they would a colleague, and it
confirms, asks when something is unclear, does the work over the day or the coming days,
and reports back in the same chat. If anyone asks whether it is an AI, it says yes.

## What it handles

| Ask (examples) | What happens |
|---|---|
| "Send me Voltra's pacing every evening at 6" / "need the wasted spend report for Mirevo tomorrow morning" | Report now, at a time, or on a schedule (daily, weekdays, a weekday) |
| "Bring Kelvora's ACoS down to 15%" / "target ROAS of 6 for the hair dryer" | Sets the goal (brand or product), says where it stands, updates every 3 days for 2 weeks |
| "Set Voltra's December budget to 12 lakh" | Monthly budget, with the month-end forecast |
| "Increase budgets on the air fryer by 20% for the weekend" | Changes campaign budgets now and puts them back when the period ends |
| "Pause the mixer grinder ads till Monday" / "resume them" | Pauses the product's ads and restarts them on time |
| "Add 'second hand' as a negative for Kelvora" | Negative phrase in every non-exact, non-brand ad group |
| "Let me know if Mirevo's spend crosses 40k today" / "ping me when the smartwatch gets the Buy Box back" | Checks every hour and pings once |
| "What's on your plate?" / "stop the pacing update" | Lists open tasks / stops one (undoing a temporary change) |
| Anything else | Answered from the data (the analyst) |

When something it needs is missing it asks one short question ("Which brand is this for?")
and carries on with the answer. Every change goes through the same hard limits, appears in
the audit log and can be undone. It posts a **morning plan** at `ADPILOT_WORK_START`
(09:30) and an **end-of-day note** at `ADPILOT_WORK_END` (18:30) on working days
(`ADPILOT_WORK_DAYS`, Monday to Saturday), and keeps working round the clock.

With `ADPILOT_AI_MODE=claude`, Claude reads each message (any phrasing, Hinglish included);
offline, a built-in reader covers the asks above.

## Microsoft Teams

AdPilot runs as a Teams bot built on Microsoft's Teams SDK for Python
(`pip install -e ".[teams]"`, then `python -m adpilot.teams`). It answers 1:1 chats, group
chats and channels (by @mention). Scheduled reports, follow-ups and daily notes go to the
chat the task came from. In a chat, "link this chat to Kelvora" makes Kelvora the default
brand there.

What you need (a Microsoft 365 admin does steps 1, 3 and 4 once):

1. **Azure Bot + app registration.** In the Azure portal create an *Azure Bot* (single
   tenant), which creates a Microsoft Entra app. Note its **Application (client) ID**,
   **Directory (tenant) ID**, and create a **client secret**. Set the bot's messaging
   endpoint to `https://<your host>/api/messages` and add the **Microsoft Teams** channel.
2. **Run the bot** somewhere Teams can reach over HTTPS (the hosted demo server works:
   Caddy already terminates HTTPS), with `CLIENT_ID`, `CLIENT_SECRET`, `TENANT_ID` and the
   usual `ADPILOT_*` settings. Port 3978 by default.
3. **Teams app package.** Fill in `deploy/teams/manifest.json` (`{{BOT_CLIENT_ID}}`,
   `{{AGENT_NAME}}`, your domain), zip it with the two icons, and upload it in the Teams
   admin centre (or Developer Portal) for your organisation. Then people add it to chats
   and channels like any app.
4. **Policy.** Allow custom apps for the people who will use it.

## Meetings (Teams, Zoom, Google Meet)

AdPilot doesn't join calls. After a meeting, it reads the platform's transcript, picks out
what was asked of it, starts those tasks, and posts a recap ("Thanks for the call. Here's
what I picked up: ... Need a quick answer on: ...") in `ADPILOT_MEETING_RECAP_TO` (a Teams
chat id such as `teams:19:...@thread.v2`) or the dashboard's team chat. Each meeting is
processed once. The worker checks for new transcripts about every hour.

| Platform | What to set up | Settings |
|---|---|---|
| Teams | On the same app registration: the **OnlineMeetingTranscript.Read.All** application permission with admin consent; Graph access to transcripts allowed in the Teams admin centre; transcription turned on in the meetings | `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET`, `ADPILOT_TEAMS_MEETING_ORGANIZERS` (Entra user ids of the managers whose meetings count) |
| Zoom | A **Server-to-Server OAuth** app in the Zoom Marketplace with the cloud recording read scopes; cloud recording with **audio transcript** on | `ADPILOT_ZOOM_ACCOUNT_ID`, `ADPILOT_ZOOM_CLIENT_ID`, `ADPILOT_ZOOM_CLIENT_SECRET` |
| Google Meet | A Google Cloud project with the **Meet REST API** on, an OAuth client, and a refresh token for the manager's account with the `meetings.space.readonly` scope; transcripts on in meetings (Workspace plans that include them). Entries are deleted after 30 days | `ADPILOT_GOOGLE_CLIENT_ID`, `ADPILOT_GOOGLE_CLIENT_SECRET`, `ADPILOT_GOOGLE_REFRESH_TOKEN` |

Tell meeting participants that the transcript is read by an AI assistant to pick up tasks.
