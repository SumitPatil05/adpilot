# AdPilot demo script (10 to 12 minutes)

## Before the meeting

```bash
docker compose up -d          # Postgres
python -m adpilot.demo        # builds the demo (about 12 minutes), then opens it
```

Build it shortly before the meeting and leave it running. `python -m adpilot.demo
--reuse` reopens the last build instantly, but then Revert (step 3) won't work, because
the simulated Amazon account starts over.

The dashboard opens at http://localhost:8501. Everything is simulated: three fictional
brands (Voltra electronics, Kelvora Kitchen appliances, Mirevo Grooming) on a mock of the
Amazon Ads API that behaves like the real one. Say so at the start; it builds trust.

Pick the opening that fits the room:

- **Agency:** leave the sidebar on *Agency: all brands*. The pitch is one agent running
  every client account around the clock, so each executive handles more brands.
- **Brand:** switch the sidebar to *Single brand* and pick Voltra. The pitch is an
  always-on performance executive for your own account.

## The story: what happened while you slept (2 minutes)

1. Open the dashboard. The alerts at the top are this morning's news:
   - **Kelvora 750W mixer grinder is out of stock** since 03:00. AdPilot paused its ads
     within the hour, at 3 am, with nobody logged in. *"How much would that have cost
     you by the time someone checked at 10?"*
   - **Voltra Fit smartwatch lost the Buy Box** at 07:00 to another seller, with their
     price. Amazon stops showing ads for a product without the Buy Box, so the fix is
     price, stock or delivery, and AdPilot says so instead of fiddling with bids.
   - **Mirevo's brand-defence campaign has room to grow.** It is protected, so AdPilot
     doesn't touch it, but it flags the missed sales. *"It knows the rules you set."*
2. Point at **Today so far**: live hourly numbers from Amazon Marketing Stream. ACoS is
   marked *early* because most orders land hours after the click.

## Working with Asha (3 minutes)

The pitch: Asha does the job of an account executive. You talk to her the way you would
to the person on your team.

- **Team chat** page. Show the story from the week: Priya asked for a daily pacing update
  at 6 pm (it arrives every evening, "as promised"); asked to bring ACoS down to 14%, Asha
  asked "which brand?", set Mirevo's goal and sent progress updates; after the Kelvora
  Zoom call Asha posted a recap and did what was asked (a negative keyword, a 2-day
  budget push on the air fryer that ended on time, a report the next morning); Neha asked
  "are you a bot?" and got a straight answer.
- The **Tasks** panel on the right: everything pending, with a Stop button.
- Live: type "let me know if Voltra's spend crosses 20k today" or "send me Kelvora's
  wasted spend report now". Then "what's on your plate?".
- The **morning plan** and **end-of-day note** in the chat, like a colleague's stand-up.
- Same thing in Microsoft Teams (TEAMS.md), and tasks from Teams, Zoom or Google Meet
  meeting transcripts.

## What it did and why (3 minutes)

3. **Team chat** tab. Scroll to this morning's brief for each brand, then open one of
   AdPilot's change posts. Every change has a plain-English reason and a Revert button.
   Revert one live to show it: the change is undone on Amazon and logged.
4. **Audit log** tab: every change, the before and after, the reason, and Amazon's
   request id. *"Nothing happens that you can't see or undo."*
5. **Decisions** tab: changes AdPilot considered and *didn't* make, and why (waiting for
   data, cool-down after a recent change, blocked by a hard limit).

## You stay in control (2 minutes)

6. **Goals and limits** tab: each brand steers by its own KPI (Voltra by ACoS, Kelvora by
   ROAS, Mirevo by TACoS), with campaign-level goals. Hard limits (largest bid step, daily
   spend ceiling, protected campaigns) are enforced in code, and the kill switch stops
   all changes for a brand instantly while monitoring carries on.
7. **Rules** tab: add your own rule, for example "pause any keyword with 30 clicks and no
   orders", and AdPilot applies it with the same limits and audit trail.

## Does it work? (2 minutes)

8. **Impact** tab: each change is judged on equal windows before and after, once sales
   have settled, as helped, no clear difference or hurt.
9. The month-long simulation in the README (`proof-run-v2.png`): against a diligent
   executive reviewing once a day, AdPilot made 35% more ad sales and wasted 75% less on
   search terms that never sell. Its ACoS was higher (11.6% vs 9.9%) because it spends up
   to each brand's goal; the extra spend came in at 16% ACoS, inside every goal.

## What agencies ask for (optional, 2 minutes)

10. **Budgets and pacing**: each brand's month-to-date spend against its monthly budget,
    with the month-end forecast. Kelvora is heading over; AdPilot is trimming its least
    efficient campaigns. The New Year sale flight switches its campaign on and off by date.
11. **Share of voice**: Kelvora's top-of-search share on its own brand name fell when a
    rival started bidding on it (planted from day 2). AdPilot raised those bids and
    alerted the team. Below that, Brand Analytics shows each brand's share of impressions,
    clicks and purchases per search.
12. **Reports**: prepare a brand's one-page PDF and Excel workbook, ready to send a client.
13. If they use AI agents of their own: AdPilot is also an MCP server, so their agent
    can read its data and act through it, inside the same limits and audit log.

## Questions you will get

- **Is this live on Amazon?** Not yet: this is the mock API. The real connection is
  built and starts read-only (shadow mode: it decides and logs but sends nothing) until
  you switch changes on. It is waiting for Amazon API partner access.
- **What about Flipkart?** Amazon first; Flipkart is next once its ads API is confirmed.
- **What if it does something wrong?** Hard limits cap every step, everything is
  logged, any change reverts in one click, and the kill switch stops it.
- **Does it use AI?** Decisions are rules and statistics you can audit. Claude writes the
  explanations, briefs and chat answers (offline templates in this demo).
- **Is Asha a person?** No, and she says so when asked. She works under a name so the
  team can talk to her naturally.
- **What can't it do yet?** Join a live call (it reads the transcript afterwards); DSP
  and Amazon Marketing Cloud; organic rank tracking (Amazon has no official API for it,
  so share of voice uses Brand Analytics instead); Slack (Teams first).

## Close

Ask for one account to run in shadow mode for two weeks once API access lands: AdPilot
shows what it would have done, at no risk, and the Impact numbers make the case.
