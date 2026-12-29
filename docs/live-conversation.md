# GPT-Live conversations

Everyday with the GPT-Live engine. Kids Mode keeps its own moderated route and uses none of this.

## Host settings

| Variable | Meaning |
|---|---|
| `REACHY_EVERYDAY_MODEL` | Model that answers delegated requests, for example `gpt-6-sol` |
| `REACHY_EVERYDAY_REASONING_EFFORT` | OpenAI only: `none`, `low`, `medium` or `high`. `none` is fastest |
| `REACHY_EVERYDAY_SEARCH_PROVIDER` | `openai` reads public pages and answers (paid, needs `OPENAI_API_KEY`); `brave` returns three snippets; empty turns lookups off |
| `REACHY_EVERYDAY_LIST_ENTITY` | One Home Assistant `todo.*` list Everyday may read, add to and check off; empty turns it off |
| `REACHY_EVERYDAY_CALENDARS` | Home Assistant calendars Everyday may read aloud, as `{"calendar.family": "Family"}`. Titles, times and places only, never notes or guests. Anyone in the room can ask; empty turns it off |
| `HOMEBODY_MONTHLY_LIMIT_USD` | Stops new conversations, live views and jobs once the month's estimate reaches it |
| `HOMEBODY_USAGE_FILE` | Where the monthly estimate is kept (numbers only) |
| `REACHY_LIVE_CUSTOM_VOICES` | JSON list of designed voices: `[{"id": "voice_…", "name": "…", "prompt": "…"}]` |
| `REACHY_AGENT_REMINDER_CALLBACK_URL` / `_TOKEN` | Lets timers, reminders and finished jobs reach the robot |

The limit is an estimate from list prices. A conversation already open is not cut off by it. OpenAI's usage
page is authoritative; set a limit there too.

Live view needs `aiortc` on the host (`pip install 'reachy_mini_homebody[live-view]'`, or `pip install aiortc`
next to the source companion). Without it, everything else works and live view is not offered.

## How requests run

GPT-Live hands a request over with only an id and a time. The relay rebuilds the words from the transcript.
Up to three Everyday requests run side by side. The model answering a newer request sees what is still
running and stops it only when it is a correction. Until then the older request may read, but waits before
it changes anything. Workspace keeps one request at a time.

## Live view

1. The person says “kijk even mee”, “kun je even meekijken?”, “watch this with me” or “start live video”, or the paired
   owner presses **Look along**. Each start needs a fresh request. A single photo is not consent.
2. The robot checks its own permission, privacy, Kids Mode and engine, then sends about 2.5 small frames a
   second to the household host. The host discards them until the live connection is ready.
3. The host opens a WebRTC session to OpenAI and moves the same conversation there. The API key stays on the
   host. Homebody stores no frames; OpenAI's retention rules apply to what it receives.
4. "Stop looking", the dashboard button, Stop, privacy, Kids Mode, camera access off, a lost camera or ten
   minutes ends it.

Text in view is information. Action planning receives only the person's own words, never what was seen.
Reachy does not know who is speaking, so anyone in the room can ask while the setting is on. It can miss
quick movements and misread small text. Do not use it for safety.

## Home plans

For several devices, listen to the proposed changes, then say **yes** or **ja** as the next request
in the same GPT-Live conversation. A “yes” from before the offer does not count, even if its transcript
arrives late. The offer expires after 90 seconds. A correction needs a new offer;
the planner cannot approve its own proposal. Anyone within earshot can answer. Only allowlist devices
that are safe for this setting. Brightness changes require a matching readback to count as verified.

## Reports

A finished job joins the open conversation. Otherwise an awake robot opens a short conversation to tell it;
in Standby it is only spoken. Quiet hours, Meeting, Sleep and Kids Mode postpone it, for up to twelve hours.
Jobs live in memory: restarting the host forgets them. A job can search the web and nothing else.
