# UART link protocol (controller ↔ CYD display)

Newline-delimited JSON, one message per line, over a dedicated UART (controller
`Serial2` on S3 GPIO 2 RX / 1 TX ↔ CYD `Serial2` on GPIO 22 RX / 27 TX,
cross-wired RX↔TX with a common GND). Both ends **19200 8N1**.

Each line is the JSON object followed by `*` and a four-hex-digit
CRC-16/CCITT-FALSE (init `0xFFFF`, poly `0x1021`) computed over the JSON text
only — not the `*`, the checksum, or the newline:

```
{"t":"state","running":true,...,"server":false}*3A7C
```

The reader accumulates until `\n`, trims anything before the first `{`, splits
at the **last** `*` (an SSID or password may legally contain one), verifies the
checksum, and only then parses with ArduinoJson. Lines over 512 chars reset the
buffer.

Three things this arrangement exists to survive, all measured on the bench:

- **Junk before the payload.** An RX pin floats whenever the other board is not
  transmitting, and noise on it fakes start bits, so frames arrive with 25-32
  bytes of `0xFF` in front. Trimming to the first `{` recovers them; a rising
  `rxTrimmed` means the line still floats and wants a 10k pull-up to 3V3.
- **Bit flips inside the payload.** A flipped bit turned `"target"` into
  `"targep"`, which still parsed as valid JSON — the absent key then fell back
  to its default and the display applied "not running, 0 seconds" for that
  frame, flicking to the idle screen and back. The checksum turns that into a
  detected drop, and `state` additionally requires all its fields to be present.
- **Mixed firmware.** The two boards are flashed separately. A board running an
  image from before the checksum sends unchecksummed lines, which this reader
  drops and counts in `rxNoCrc`. A dead link with `rxNoCrc` climbing means the
  other board still needs flashing — **flash both together.**

19200 rather than 115200: the link carries about 4 messages a second of ~120
bytes, under 500 B/s, so the higher rate bought nothing but noise sensitivity.
A slower bit is sampled further from its edges.

Receive counters live on `Link` (`rxLines`, `rxBad`, `rxUnknown`, `rxTrimmed`,
`rxCrcBad`, `rxNoCrc`, `rxDupes`, `txRetries`, `txDropped`) and the display's
`LOOP_DEBUG` build prints them once a second. `lastRxMs()` is stamped for every
complete line **before** parsing, so it answers "is the wire alive", not "is the
data good" — count outcomes instead.

## Acknowledgement and retransmission

The one-shot messages carry an `"id"` and are resent until acknowledged;
`state` and `ping` never are. The split is deliberate: another `state` follows in
250 ms, so resending a stale snapshot is worse than dropping it, while the
one-shots are single events whose loss is silent and permanent.

| message | reliable | why |
|---|---|---|
| `done` | yes | the session's only route to the SD card — a lost one is lost data |
| `started` | yes | the start cue — a lost one is a start the machine never announced |
| `settings` | yes | a full settings save or a controller settings snapshot |
| `network_settings` | yes | retries a save's unconfirmed network settings |
| `target` | yes | a rep count they just changed |
| `jogexit` | yes | a tap on the jog exit button |
| `time` | yes | a lost one leaves every later session logged with `?` for a time |
| `upload` / `uploaded` | yes | the catch-up sync; a lost one only delays it, the row stays on the card |
| `sets` | yes | the number a confirmed session would run toward |
| `confirm` | yes | the tap that starts the machine moving |
| `hello` | no | already re-sent every 3 s until settings arrive |
| `state` | no | superseded 4× a second |
| `ping` | no | superseded every second |
| `mic` | no | re-sent every second while the settings screen is open |
| `mute` | state echo | absolute AI microphone mute request, retried for up to 2 seconds |
| `miclevel` | no | superseded ten times a second |

The receiver replies `{"t":"ack","id":n}*CRC` and remembers the last 64 ids to
suppress duplicates. The ack is sent **before** the duplicate check on purpose: a
repeat means our previous ack was what got lost, so staying silent would keep the
sender retrying. The sender holds up to 10 unacknowledged messages, resends every
300 ms, and gives up after 8 tries (~2.4 s), counting that in `txDropped` — a
non-zero `txDropped` means a session row or a settings save really was lost, and
is worth surfacing rather than hiding.

Ids start from a random seed because a board that reboots would
otherwise restart into ids the peer still remembers and have its first messages
discarded as repeats.

## OTA status in both directions

Every 500 ms each board sends an `ota` frame. The original fields are `v`
(running build) and `f` (bit mask 1 ready, 2 requesting lock, 4 trial, 8 S3 grant,
16 CYD grant, 32 healthy, 64 peer seen). A grant expires after 1800 ms of silence.
The S3 arbitrates the single grant. A display echoes the S3 grant before S3 writes.

Build 3 adds `s` (OtaPolicy::Stage), `p` (download percent), `w` (idle seconds
remaining, 255 unavailable), `n` (verified offer), `r` (rollback indication),
`a` (CYD allows automatic updates), and `q` (CYD request or S3 acknowledgement).
Zero clears the request, 1 probes only, and higher numbers select an offered
S3 build. The display retransmits until echoed or five seconds elapse. The
echo acknowledges receipt only. The stage reports the outcome. CYD installs
are requested locally. Both boards verify the signed manifest again and wait
for the idle interlock before installation. No firmware bytes travel over UART.

## Display → Controller

- `{"t":"network_settings","ssid":..,"pass":..,"server":..,"code":..}`
  — retry after a save without a matching settings reply. The controller keeps
  its current or deferred timing and target values and echoes a normal `settings`
  snapshot. A peer that predates this message ignores it. Both message types
  share a retransmission slot, so a newer save supersedes an older snapshot.

- `{"t":"settings","ssid":..,"pass":..,"server":..,"code":..,"maxtravel":..,"lift":..,"lower":..,"hold":..,"rest":..,"target":..}`
  — save from the settings screen. The controller clamps `maxtravel` to 1-20,
  `lift`/`lower` to 1-`maxtravel`, `hold`/`rest` to 1-60 and `target` to 0-99,
  then persists to NVS and reconnects Wi-Fi. A message that arrives mid-session
  is held until the session ends — the NVS commit and the Wi-Fi restart must not
  happen with a relay energized — so a SAVE during a session takes effect once
  the leg is down.

  **A field this message omits means "keep whatever the controller already
  has", not "set this to zero" — this matters because the two boards are
  flashed separately, so a display running an image older than a given field
  can send a `settings` message without it.** The two fields use different
  sentinels for "absent" because they have different legal ranges:
  - `maxtravel`, `lift`, `lower`, `hold`, `rest` — none of these has a legal
    value of 0, so a plain `0` (or an omitted key, which ArduinoJson also
    reads as `0`) means "absent, keep current".
  - `target` — 0 is legal (run until STOP), so it cannot double as the
    "absent" sentinel without losing that value. The controller instead
    decodes an omitted key as the out-of-range value `0xFFFF`
    (`LINK_TARGET_ABSENT` in `link.h`) and treats that as "absent, keep
    current". A real `target` is always 0-99, so `0xFFFF` can never collide
    with one.
- `{"t":"target","reps":n}` — live rep-target change from the main screen.
  Applied immediately, including mid-session; the NVS write is deferred to the
  end of the session. Unlike `settings` it is never held, because that path
  commits NVS and restarts Wi-Fi.
- `{"t":"sets","prompt":p,"reps":n}` updates the pending target only for the
  current confirmation. The controller assigns a new nonzero 32-bit `prompt`
  on each entry and includes it in every confirming `state` frame.
- `{"t":"confirm","prompt":p,"ok":true,"reps":n}` commits the displayed
  value even if the last edit was lost. Values must be integers from 0 to 99.
  A cancellation sends `ok:false` without reps. The display drops queued edits
  and decisions on a prompt change or state timeout. New target values replace
  older unacknowledged values of the same kind.
  Upgrade both boards together. A new controller ignores untagged screen
  approvals and edits from older displays. Untagged cancellation still works.
- `{"t":"jogexit"}` — the **ออกจากโหมด** button on the jog screen. The controller
  leaves jog mode and lowers the leg in full, the same as the two-button panel
  exit; ignored when jog mode is not on.
- `{"t":"time","epoch":unixUTC}` — the date and time typed on the CYD's
  **วันและเวลา** screen. The controller sets its system clock and, when a
  DS3231 answers, the chip too. Values outside 2023-11..2100 are refused.
- `{"t":"upload","seq":n,"uid":s,"when":s,"code":s,"dur":n,"reps":n,"fault":bool}`
  — one `sessions.csv` row the server has not confirmed yet, sent only while the
  state message reports `"server":true`. `seq` is the byte offset just past the
  row; `when` is the card's local time or `?`. The controller posts it to
  `/api/device/session` (never while a session runs) and answers `uploaded`. With
  no server address set it drops the message.
- `{"t":"hello"}` — CYD boot; asks the controller for current settings + state.
- `{"t":"ping"}` — 1 Hz keepalive that feeds the controller's UART watchdog.
  It carries `"ai":true` while the settings screen's **AI ทำงานทันที** toggle is
  on ("AI starts directly"); absent means confirm with the button. The toggle
  lives in the CYD's RAM, so every CYD boot clears it, and the controller only
  mirrors the latest ping. Riding the ping instead of an acknowledged message
  means a controller reboot picks the mode up again within a second.
- `{"t":"mute","on":true}` closes the AI conversation and disables wake, check-in,
  live preview and microphone uploads. The S3 continues to check for a local
  stop during motion. Send `false` to enable the assistant again. The S3
  stores this preference in NVS. The CYD waits for a matching `muted` state
  and cancels retries on link loss. A missing field disables the toggle.
- `{"t":"mic","on":bool}` — the settings screen's mic meter. `on:true` is
  re-sent every second while the screen is open, and `on:false` goes once when
  it closes. A board with the mic streams `miclevel` while the last `on:true`
  is under ~2.5 s old. The S3 voice firmware ignores meter requests.

## Controller → Display

- `{"t":"state","running":bool,"phase":int,"elapsed":int,"reps":int,"target":int,"wifi":bool,"server":bool,"jog":bool,"now":unixUTC|0}`
  — ~4 Hz. Adds `"cd":n` while an AI-requested start counts down on the confirm
  screen: n is the seconds left before it confirms itself, and the CYD shows it
  in place of the expiry timer. `jog` is true while the panel jog mode is on; a display reading an
  older controller that omits it treats it as false. `now` is the controller's
  clock (DS3231, else the system clock once SNTP or the CYD has set it), 0 when
  nobody knows the time; the CYD shows it in its status corner. The optional
  `voice` field reports connecting (1), listening (2), speaking (3) or light
  sleep (4). An absent value means idle. The separate boolean `muted` reports
  the applied microphone setting, including when idle.
- `{"t":"cap","a":0,"n":1,"s":"สวัสดี"}` carries a live transcript for the CYD.
  `a` is 0 for the user's speech and 1 for the reply. `n` is an 8-bit turn
  counter. Each message replaces the corresponding line with the latest
  84 bytes or fewer of complete UTF-8 characters. No acknowledgement or retry
  is required. State, control and safety messages take priority. Discard captions
  when the link or conversation ends or after 15 seconds without a new caption.
- `{"t":"settings", ...current...}` — reply to `hello`, so the CYD settings
  screen pre-fills and the main screen can show the device code. Carries the
  same fields as the `settings` message above, including `lift`, `lower` and
  `target`.
- `{"t":"uploaded","seq":n}` — the server took the row ending at `seq`; the CYD
  moves its mark in `/synced.txt` there and offers the next row.
- `{"t":"done","elapsed":int,"reps":int,"epoch":unixUTC|0,"fault":bool,"uid":s}` — sent
  once at session end (clean stop or FAULT); the display logs it to SD. `epoch`
  is UTC seconds from the controller's clock — the DS3231 first, the SNTP system
  clock if the RTC is absent or unset — and 0 when neither has a time. See Notes
  for what that means for a datetime read off the card.
- `{"t":"started"}` — sent once when a session's first Lift begins (after the
  recovery lowering, when there is one); the display plays the start cue on it.
  The cue used to be guessed from `running` rising in the state stream, which
  could not tell a session from a lowering: `running` is already true through a
  recovery lowering, and a jog-exit lowering raises it with no session at all.
- `{"t":"miclevel","peak":0-100}` — the mic's peak level, about ten times a
  second while the display wants it (see `mic`). The settings screen draws it as
  a bar, red from 90 up (clipping), and shows "no signal" 1.5 s after the last
  one. Only the ESP32-S3 controller will send it. Until then, the
  `UI_TEST_HOOK` command `mic N` fakes one.

## Notes

- `phase` is the `Phase` enum ordinal: 0=Idle, 1=Lift, 2=Hold, 3=Lower, 4=Rest,
  5=SafeLower, 6=Fault, 7=Confirm. Confirm means waiting for a human to confirm
  the sets; relays off, nothing committed.
- `done.epoch` is UTC seconds from the controller's DS3231, falling back to the
  SNTP-synced system clock when the RTC is absent or unset, and 0 when neither
  has a time. A datetime on the card is therefore not proof of battery-backed
  hardware: on a machine with no RTC fitted it came from the network, and it is
  `?` whenever that machine booted offline.
- `done.fault` is latched when the session ends, not read back off the live
  phase.
- The top and bottom limit switches are gone. Travel is timed: LIFT drives the
  UP relay for `lift` seconds and LOWER drives DOWN for `lower`, both editable.
  `maxtravel` is no longer a phase terminator — it is the actuator's per-stroke
  energize cap, and the ceiling `lift`/`lower` are clamped to. The travel-timeout
  FAULT this used to produce no longer exists; FAULT now comes only from the
  actuator cap being hit and from the UART watchdog below.
- Run control is on two physical NO panel buttons wired to the controller —
  START (GPIO 25) and STOP (GPIO 26) — so it does not travel over UART. There is
  no RESET button. STOP's effect depends on what the machine is doing: from a
  running session it ends the session (lowering first if the leg might be up);
  from a latched FAULT it lowers the leg and clears the latch once it gets
  there; while the machine is already idle it zeroes the rep count instead.
- A session ends by itself when `reps` reaches `target`. `target` 0 means run
  until STOP.
- UART loss is still a safety event: if the controller sees no line for ~2 s
  during a session it requests a stop — which lowers the leg first unless it is
  already down — as defense-in-depth (the physical STOP button remains the
  primary stop).
- That watchdog is armed by the first line ever received, not by boot. A
  controller that has never heard from a display is running standalone — the
  bench setup in `firmware/README.md`, or a machine with the CYD unplugged —
  and stops on its panel STOP button instead. Arming it from boot would make
  "silent for 2 s" true from the first instant on those machines, and no session
  could start at all.
