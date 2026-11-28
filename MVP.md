# Airdesk Shop Copilot (VoiceOS)

**One line:** A voice copilot for repair shops. Approvals hold up under Ontario's 10% rule, callbacks chase themselves, and every tech's fix becomes shop memory. VoiceOS is the voice, Airdesk is the shop brain, and Shopmonkey and NHTSA are the real systems behind it.

## Problem (Impact, 25)

- In Ontario, a shop's final bill can't exceed the written estimate by more than 10%, and the shop can't charge for work the customer didn't authorize ([ontario.ca](https://www.ontario.ca/page/car-repair-shops-your-rights)). The "yes" for extra work is usually a phone call that nobody writes down.
- Techs have greasy hands, so callbacks get forgotten and approvals stall cars on hoists.
- Roughly 13 of every 100 calls to auto service businesses don't connect. This is a vendor figure ([Marchex](https://www.marchex.com/up-to-21-percent-of-automotive-service-customer-calls-go-unanswered-creating-significant-revenue-leakage/)), so label it as such on the slide.
- A real quote from a shop owner beats both of these. Get one before the demo.

## Feature set (final)

| # | Feature | VoiceOS surface | Backend |
|---|---|---|---|
| 1 | **Book by voice** | Slots glance card, then a confirmation card | Local scheduler (bays, skills, shifts, holidays), mirrored to **Shopmonkey** when a key is set |
| 2 | **Extra-work approval** (hero) | Card comparing the estimate with the revised total, flagged against the Ontario 10% cap, then a confirmation card | `approvals` table: item, amount, estimate, revised total |
| 3 | **Self-chasing callback** | VoiceOS speaks on its own, with buttons [I called] [Snooze 15m] | Follow-up worker. It waits for the customer's CRTC calling window. |
| 4 | **Record approval** | Confirmation card, then a "recorded" card | Who, what, amount, when, session: the audit trail |
| 5 | **Tech plan and notes** | Plan glance card | Jobs, status, notes |
| 6 | **VIN and recalls** | Vehicle card and recalls card | **NHTSA** vPIC and recalls APIs (free, no key) |
| 7 | **Shop memory** | "Anyone seen a P0301 on a 2014 Escape?" returns a card of past fixes | Search over past notes |
| 8 | **Booking reminder, take a message** | Spoken reminders | Follow-ups |
| 9 | **Dashboard** | n/a | Live sessions and what was said, decision-tree path, approvals audit trail, schedule by bay, follow-up queue, soul files (read-only), rules (JSON editor), compliance |

**Cut:** phone line, AI calling, browser call-in, all paid voice and LLM APIs, PartsTech (partner-only, no sandbox), eBay parts pricing, SMS and email, logins, multiple shops.

**Services used:** VoiceOS (required), NHTSA (free, no key), Shopmonkey (optional, uses the shop's own key). That's it.

## Demo script (3:00)

| Time | Beat |
|---|---|
| 0:00 | Hook: the Ontario 10% rule, plus the owner quote. "The 'yes' for extra work is a phone call nobody writes down." |
| 0:20 | **Front desk:** "Jordan Lee called, grinding brakes, wants a morning slot." Slots appear, then "Book the first one." Confirm. The dashboard shows the booking, with an SM badge if Shopmonkey is on. |
| 0:50 | **Tech** (VoiceOS set to Dave): "What's on my plan?" Then "Run recalls on the Escape." The recalls card appears. |
| 1:15 | **Hero:** "Civic needs rotors, 180 bucks, get approval." The card shows $380 → $560, **47% over, exceeds Ontario's 10% cap**. Confirm. |
| 1:35 | Shop memory: "Anyone seen a P0301 on a 2014 Escape?" The answer: "Dave, 2023: coil pack #2, $140." |
| 1:55 | **VoiceOS speaks up on its own:** "Jordan hasn't approved the rotors on the Civic… Call them now?" Press **I called**, then say "Jordan approved the rotors." The record card appears. |
| 2:20 | **Dashboard:** the approvals trail with the 10% bar and "Approved by Jordan Lee · 2:41 PM · session #12", the session transcript, the tree path, the follow-up queue with the CRTC chip. |
| 2:50 | Close: "Every shop with a hoist and a phone. Canada first, because the rules are built in." |

Before going on stage:
- Set `REMINDER_DEMO_MINUTES=5` so the booking reminder doesn't cut into the hero.
- Set `DEMO_MODE=1` only if you're presenting outside the CRTC calling window. The override is logged.
- Press **Reset demo**, then rehearse 3 times in the real VoiceOS.
- Have a backup video ready.

## Rubric plan

| Category | Pts | How we earn it |
|---|---|---|
| Technical execution | 30 | No paid services in the critical path. The core loop is tested end to end with a scripted VoiceOS client, and there's a reset button. A Shopmonkey or NHTSA failure never blocks a booking. |
| Impact | 25 | A real legal and financial problem, tied to Ontario law. Shopmonkey and NHTSA are systems shops already use. |
| Innovation | 20 | VoiceOS speaks first, with buttons, about an obligation with money attached. Past VoiceOS hackathon projects didn't show this. Calling rules in the customer's own time zone. Shop memory. |
| Design / UX | 15 | Voice first, with confirmation cards before every write. The dashboard approvals trail reads like a legal record. |
| Pitch | 10 | The script above. |

## Architecture

```
 Shop laptop                                  VPS (Canadian region) or localhost
 VoiceOS ─stdio─ voiceos/server.ts ──HTTPS + X-Airdesk-Key──► app.py (FastAPI)
   (STT, agent, TTS, cards, reminders)   ◄── poll 2 s reminders ──  ├ tools.py → SQLite
                                                                    ├ shopmonkey.py → Shopmonkey v3 API (optional)
 Browser ── static/index.html ── (Caddy basic auth) ──────────────► ├ NHTSA vPIC + recalls
                                                                    └ follow-up worker + compliance.py
```

- **Why the bridge runs on the laptop:** reminders are sent from our side to VoiceOS (`voiceos/reminders/trigger`), so they need the live stdio connection VoiceOS launches. The bridge only forwards calls; all logic is on the server.
- `tools.py` is the single source of tools. `voiceos/gen_manifest.py` generates the VoiceOS manifest from it.
- **Transcripts:** every tool takes an `utterance` argument, which the agent fills with what the user said.
  - `shortcut:` only turns that lead to a tool call are captured. Upgrade to VoiceOS's `transcript` hooks once their SDK can be installed.

## Canadian rules

| Rule | Product behaviour |
|---|---|
| CRTC Unsolicited Telecommunications Rules | Callback reminders wait for 9:00–21:30 on weekdays and 10:00–18:00 on weekends, in the **customer's** time zone. The demo override is logged. |
| Internal DNC | "Stop calling me" adds the number to the do-not-call list and cancels pending follow-ups. |
| Ontario CPA (motor vehicle repair) | No price promises by voice. Extra work creates an approval record. The revised total is flagged when it goes more than 10% over the written estimate. |
| PIPEDA | Collect only what's needed. Canadian hosting. Name an accountable person. |
| CASL | Out of scope, since there's no SMS or email. |

This is product design, not legal advice.

## Run it

```bash
uv sync && cp .env.example .env
uv run uvicorn app:app --port 8000                 # dashboard at http://localhost:8000
cd voiceos && npm install && python3 gen_manifest.py   # Node >= 22.18 (runs server.ts directly)
# VoiceOS → Settings → Agent Mode → Integrations → Install from folder → voiceos/
# preferences: AIRDESK_URL, AIRDESK_API_KEY, "Who uses this computer"
```

To deploy on the VPS:
- Use `deploy/Caddyfile` (TLS, plus basic auth on the dashboard) and `deploy/airdesk.service`.
- Set `AIRDESK_API_KEY`.
- Run `AIRDESK_DOMAIN=your.domain python3 voiceos/gen_manifest.py`.
