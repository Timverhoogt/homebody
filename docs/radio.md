# Everyday radio

Tap **Play radio** on the paired Everyday dashboard, or ask Reachy. Play uses the saved station and speaker, works
Awake and in Standby, and never wakes Reachy. During a conversation the music waits until it ends. Choosing a
station while nothing plays only saves it.

Say **“Turn on the radio”** or **“Zet de radio aan”** in Everyday. Homebody uses
**Lo-fi** (laut.fm Lofi) by default. To change it, choose **Lo-fi** or **NPO Radio 2**
on the paired Everyday dashboard. When idle, this only saves the station. During
playback, it switches and saves once the new stream has decoded. No change to
volume, mute, dance mode or power. **Stop radio** works while connecting.

For this session only, say **“Play NPO Radio 2”**, **“Zet NPO Radio 2 aan”**,
**“Switch to Lo-fi”** or **“Zet lo-fi aan”**. An unnamed request keeps the current
station if already playing. **“Turn off the radio”** / **“Zet de radio uit”** stops it.
A failed switch ends playback, keeps the saved station and never auto-retries.

The robot connects directly to the chosen third-party station, disclosing its
network address, not conversation content. Programming, ads and availability
are controlled by [laut.fm](https://laut.fm/lofi) and [NPO Radio 2](https://www.nporadio2.nl/).
The only sources are `https://stream.laut.fm/lofi` and `https://icecast.omroep.nl/radio2-bb-mp3`.

## Choose a speaker

Reachy is the default. To use a Bluetooth speaker, pair it with the computer
running Homebody first. In the paired **Everyday** dashboard, stop any playing
radio, then open **Radio → Play on** and select the speaker. This saves
the choice without connecting or starting music. Check the speaker's own volume
before saying **“Turn on the radio”**. To switch back, stop the radio and choose
**Reachy**. No Bluetooth connection is needed to switch back.

Only radio uses the selected speaker. Reachy's voice and announcements stay on
Reachy, and its volume and mute controls do **not** control the external speaker.
**Radio volume** adjusts only the Bluetooth stream, before or during playback.
Use the slider or **− / +** (five points). The setting is remembered; 50% is the
original level, 0% is silent and 100% sends the full signal. The speaker's own
volume still sets the final loudness. Start low.

The selected speaker stays the default for **“Turn on the radio”**. Try
**“Play the radio on the Bluetooth speaker”** or **“Zet de radio aan via Bluetooth”**.
An explicit Bluetooth request requires a Bluetooth speaker selected in **Play on**;
it never pairs, picks a nearby device, or falls back to Reachy. Radio still pauses for voice,
but dance is unavailable on Bluetooth. If the speaker is unavailable or drops
out, radio stops rather than switching to another output. Check power, input and
whether the speaker is busy with another device, then ask for radio again.

## Movement and speaker controls (built-in speaker)

On the paired Everyday dashboard, **Radio** appears during playback, including
when paused for a conversation. Use **− / +** to change the same speaker volume as in
Settings. **Still** is the default. **Gentle** and **Groovy** scale the local audio
movement without restarting the decoder or changing separate, one-off dances. Buttons
remember the choice for future radio sessions. **Stop radio** ends this playback.

For this playback only, say **“Dance along”** / **“Dans mee”** or **“Stop dancing”** /
**“Stop met dansen”**. A voice turn briefly pauses the music for listening and the reply.
Only an already awake robot with motors enabled, head unfolded and both movement
permissions can dance. No movement setting powers up or unfolds a robot. Use Still
unless someone is present with room for movement and access to Stop.

## Behaviour and boundaries

- Pipeline, Realtime and Live advertise the same robot-local `start_reachy_radio`,
  `stop_reachy_radio`, `set_reachy_radio_dance` and `get_reachy_radio` contract. Mutations use the existing
  per-request mutation budget. Only Start accepts an optional `station` (`lofi` or
  `npo_radio_2`) and optional `output` (`bluetooth` only). No arbitrary URL, file, command or station name.
- A successful Start means actual PCM has decoded. Reachy gives a brief confirmation,
  then closes the voice session before music resumes; radio is not streamed into
  an intentionally open cloud conversation. New wake conversations pause and drain
  radio first. Announcements yield the same speaker ownership.
- Normal voice-session closure and a new wake do not erase device-scoped radio.
  Stop, privacy, Kids, profile changes, explicit power transitions and app shutdown
  cancel it. Nothing automatically restarts radio after an app restart.
- In Standby, the normal end-of-conversation fold still runs. Only after verified
  folded pose and disabled torque may radio resume the audio pipeline. Standby
  is audio-only even with a previously saved movement preference.
- Built-in radio stays at half amplitude before Reachy's mixer. Bluetooth radio
  scales both channels together (0–100%, initially 50%) without changing either
  hardware mixer. The Settings volume and mute controls apply only to Reachy.
- One decoder worker, four backpressured (non-dropping) appsink buffers and at most
  40 ms PCM sends. A 120 ms decoded prefill and sample-count deadline pacing absorb
  short source/send jitter without adding send time to every chunk's sleep. The
  application PCM deque is bounded by that reserve plus one validated decoder buffer
  of at most one second. Decoder startup/no-data failure is bounded; no reconnect loop.
  A longer stall causes rebuffering, not an unbounded catch-up burst. Pause/resume
  discards old queued application PCM before a fresh prefill.
  SDK queue depth is opaque. A held SDK push fences a later voice start and a new
  radio session; Stop cancels immediately and that producer clears any late audio.
- Camera and microphone permissions are unchanged. Local wake detection still uses
  the microphone as before; this feature does not power it down while playing music.
- Decoded, queued and heard are distinct: status explicitly reports
  `audible_verified: false`. Speaker quality, wake-word detection over music and
  acoustic echo cancellation require a supervised physical test.

## Runtime and deployment

Update both the host bridge (including the shared manifest) and the robot app.
For a confirmed Live radio handoff, the app now drains after a sustained quiet
PCM tail instead of waiting for packets to stop. A six-second limit on additional
confirmation audio also covers a noisy tail; existing audio still drains. Neither
limit applies to normal voice turns, to a pending result or after new user speech.
This addresses one reproducible cause of long delays, not every possible decoder,
network or acoustic problem.

From 0.5.50, radio scheduling accounts for decode/send overhead and keeps a small
bounded software reserve. Its scheduling clock is independent of GStreamer's sink
clock (`sync=false`); `drop=false` preserves PCM continuity through backpressure.
Software queue estimates are not measurements of SDK/hardware buffering. Silent
synthetic and real-stream/fake-speaker probes establish scheduling behavior, not
acoustic acceptance. This change targets music gaps, not cloud voice handoff latency.

From 0.5.49, Live handoff also handles a preface that finishes before the local
radio result, with no second spoken reply. It waits for the backend result and
drained audio, allows a short continuation grace, and bounds a missing
continuation rather than leaving radio paused until the conversation timeout.
New speech defers that handoff. Categorical logs distinguish connecting, decoded,
paused, resumed, first SDK enqueue, failure and worker cleanup without utterances
or native exception bodies.

On a headless Linux daemon sandbox, `GSETTINGS_BACKEND=memory` in the service
environment avoids desktop dconf cache writes under a hidden `/run/user`.
Keep explicit desktop settings and the existing sandbox permissions intact.
This is a deployment configuration, not an automatic change to an owner's
desktop or a remedy for an expired Hugging Face cloud login.

The decoder uses optional PyGObject/GStreamer `uridecodebin`/`appsink`, with the
robot's existing MP3 and HTTPS source plugins. Unsupported hosts return an explicit
unavailable error; the app does not install packages. The built-in option pushes
float32 mono PCM at the actual SDK sample rate through `PlaybackGate`.

Optional Bluetooth output requires BlueZ with A2DP enabled, a powered adapter,
a bonded Audio Sink and BlueALSA with the A2DP source profile on the system bus
(`org.bluealsa`; tested with BlueALSA 4.1.1 and SBC). Some Jetson images disable
A2DP in a vendor Bluetooth service override. Check the effective service flags
and the daemon user's bus access; do not redirect the system default or run
Homebody as root. The worker requests only the selected A2DP profile and opens
its exact stereo S16LE PCM at 44.1 or 48 kHz. No desktop session, discovery,
pairing UI, incoming audio or change to the voice tool manifest is required.

For initial radio setup, deploy both the household/bridge canonical manifests and the robot package.
Changing the host alone does not install a radio player; changing only the robot
can leave the older host unaware of its newly advertised canonical names. Preserve
managed updater ownership, approved release identity and saved settings. Publication,
installation and supervised acoustic acceptance are separate steps.

## Checks

`tests/test_owner_radio_bluetooth.py` covers owner access, stereo output,
unsupported formats, connection loss, voice pause and Stop without real audio.
`tests/test_radio_bluetooth_browser.py` checks the picker and controls on phone
and desktop. `tests/test_owner_radio_stations.py` covers remembered choices, voice overrides,
failed switches, stale requests, delayed reads and Stop during tuning.
`tests/test_radio.py` uses the real player worker/runtime with synthetic PCM and
silent fake media, including held-push and held-connection Stop races, device-scoped
lifetime, safe-Standby audio restoration, validation and shared budgets. Live-loop
coverage checks closure after confirmation drains, with transcript recording intact.
A silent target probe can run `GstRadioDecoder` and a counting fake playback gate;
it must not import or connect a robot, play a test sound, record, or move motors.
