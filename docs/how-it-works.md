# How it works

This page explains how the add-on tracks the TV and decides what to do. It is meant for curious
users and for anyone changing the code. Function and constant names refer to
`resources/lib/cec_power.py` unless another file is named. The engineering history behind these
choices, including the tested TV's CEC quirks, is in [CHANGELOG.md](../CHANGELOG.md).

## Files

| File | Role |
|---|---|
| `addon.xml` | Declares the service (`xbmc.service`, `start="login"`) and the script (`xbmc.python.script`, listed as a program). |
| `resources/lib/service_entry.py` | Kodi starts the service through this file. |
| `resources/lib/script_entry.py` | `RunScript` and the Programs launch go through this file. |
| `resources/lib/cec_common.py` | The names both share, and the `RunScript` handling. It imports only Kodi's own modules, so a `RunScript` never loads the service code. |
| `resources/lib/cec_power.py` | The service. |
| `resources/settings.xml`, `resources/language/…/strings.po` | The settings and their labels. |

The two start files are tiny on purpose. Kodi compiles a start file from source every time,
while modules it imports are cached as bytecode.

## Threads

- **Kodi's service thread** runs `main()`. It creates `CECMonitor` (the service) and `CECPlayer`
  (player events), then waits. Once a minute it cleans up finished `cec-ctl` processes.
- **The CEC follower** (`_follower_supervisor`, `_follower_loop`) reads the CEC bus, records
  what it sees, and passes TV remote keys on to Kodi.
- **The TV power watchdog** (`_power_watch_loop`) wakes once a second, or at once when another
  part of the add-on asks it to. It is the only thread that checks the TV's power, and the one
  that decides the mute for the TV state. (During a speaker-wake boost, the boost applies that
  decision when it ends.) It also runs the second step of the TV-off actions, and the check
  that a channel tuned in again has started.
- **Short-lived threads:**
  - the standby countdown (`_standby_worker`), one per screensaver;
  - the periodic active-source questions (`_periodic_probe_loop`);
  - the debounce timer that runs pause, resume and tune-in decisions (`_pause_eval`, one at a
    time under `_eval_lock`);
  - the speaker-wake tap timer and boost (`_speaker_wake_worker`).
- **Kodi's callbacks** report settings changes, the screensaver starting and closing,
  notifications (speaker wake, volume changes, Kodi quitting) and player events (playback
  started, changed, stopped, ended, resumed).

**Shutdown** (`shutdown()`):
1. It sets a stopping flag, so no new mute or pause action starts.
2. It signals the watchdog, the follower, the standby countdown and the active-source loop.
3. It waits for them, and for a running speaker-wake boost, against one 4-second deadline.
   Kodi gives a stopping service 5 seconds. A boost ends on Kodi's own stop request and restores
   the volume.
4. It gives back a mute the add-on holds, then cancels the debounce and tap timers.

When Kodi itself is quitting, the mute is left for the next start to clean up, because Kodi has
already saved its settings by then.

## Being the CEC stack

1. **Opening the device.** The follower opens the CEC device (`/dev/cec0` by default) read-write
   and non-blocking. It asks the kernel for mode `0x21`: initiator plus exclusive follower.
   - Of the messages addressed to Kodi or broadcast, the follower alone receives the ones the
     kernel doesn't answer itself, except replies that a sender is waiting for. The kernel still
     answers basic questions, such as the device name and vendor ID.
   - The add-on never sends on this handle. Sends go through `cec-ctl`, or through the power
     check's own handle.
   - This mode needs no special Linux capability.
2. **Configuring the adapter.** Each time the follower starts in exclusive mode (at start, and
   after every reopen), the add-on sets up the adapter with `cec-ctl`:
   ```
   cec-ctl -d <device> --playback --osd-name Kodi --no-rc-passthrough
           --rc-src-dev-root --rc-src-dev-setup --rc-src-contents
           --rc-src-media-top --rc-src-media-context
   ```
   - This makes Kodi a Playback device called "Kodi" and adds the remote-control profile
     flags; with them, the tested TV also forwards its SUBTITLE key.
   - `--no-rc-passthrough` stops the kernel from also turning the TV's keys into keyboard
     events, which Kodi would read on top of the add-on's buttons.
   - Power checks wait until this setup has finished.
3. **When the device is busy.** The add-on first retries every half second for up to 5
   seconds, logging `<device> is busy -> retrying for up to 5 s (a previous copy of this add-on
   may still be stopping)`.
   - Why: when Kodi updates or reinstalls the add-on, it waits up to 5 seconds for the old copy
     to stop before it starts the new one (`PythonInvoker.cpp`, `PYTHON_SCRIPT_TIMEOUT`). An
     old copy that took longer can still hold the device for a moment.
   - If the device comes free, the log says `<device> is free again after N.N s -> exclusive
     follower`.
   - If the add-on is stopped during the wait, it closes the device and doesn't start.

   If another program still holds the device after 5 seconds, usually Kodi's own CEC Adapter,
   the add-on:
   - falls back to mode `0x11` (initiator plus ordinary follower);
   - logs an error and shows one notification;
   - leaves the adapter setup alone.

   In that state the kernel passes bus messages only to the exclusive follower (CHANGELOG,
   "Stack findings"), so the add-on receives nothing. The TV remote, input tracking and smart
   standby don't work, and mute-while-off is switched off.
4. **Recovering from errors.** If opening or reading the device fails, the follower tries again
   after 1 second, doubling the wait up to 30 seconds. Each start logs the adapter's real
   physical address and asks for a power check.

## Messages the add-on sends

Everything except the regular power check goes through `cec-ctl` (`/usr/bin/cec-ctl`):
- **Sends** (wake, input switch, standby, the active-source question, the power answer) each run
  as their own short process. A non-zero exit is logged at the next clean-up, as
  `<label>: cec-ctl failed (exit N)`.
- **The adapter setup** logs its own failure line straight away.
- **The fallback power check** reads `cec-ctl`'s printout; its exit code isn't logged.
- **What the exit code shows.** `cec-ctl` exits non-zero only for problems like a device it
  can't open. These all exit 0, so they aren't logged:
  - an unconfigured adapter (nothing is sent);
  - a message the kernel refuses;
  - a failed logical-address claim during the setup;
  - a message nobody received.

| Purpose | Command |
|---|---|
| Wake the TV (`<Image View On>`) | `cec-ctl -d <device> --image-view-on --to 0` |
| Switch the TV to Kodi (`<Active Source>`) | `cec-ctl -d <device> --active-source phys-addr=<Physical address setting>` |
| TV standby (`<Standby>`) | `cec-ctl -d <device> --standby --to 15` (broadcast), or `--to 0` when "Use broadcast for TV standby" is off |
| Ask which device is showing (`<Request Active Source>`) | `cec-ctl -d <device> -n --request-active-source` (see [The active-source question](#the-active-source-question)) |
| Answer a power-status question | `cec-ctl -d <device> --to <asking device> --report-power-status pwr-state=on` |
| Power check, fallback only | `cec-ctl -d <device> -s --to 0 --give-device-power-status --timeout <ms>` |

The regular power check doesn't start a process; see [The TV's power](#the-tvs-power).

## Messages the add-on reacts to

| Message | From | What the add-on does |
|---|---|---|
| `<Active Source>`, `<Routing Change>`, `<Set Stream Path>` | the TV | Counts the TV as on. |
| `<User Control Pressed>` / `<User Control Released>` | the TV | Counts the TV as on. A press is a remote key: see [TV remote](#tv-remote-and-speaker-wake). |
| `<Report Power Status>` "on" or "going on" | the TV | Counts the TV as on. Other values: power check 3 seconds later. |
| `<Standby>` | the TV | Power check 3 seconds later. |
| `<Give Device Power Status>` | the TV | No conclusion: the tested TV also asks this while in standby. |
| any other message | the TV, while believed off | Power check, at most once every 10 seconds. |
| `<Give Device Power Status>` sent to Kodi | any device | Answers "on" (Kodi is running). The tested TV only forwards remote keys to a device that answers. |
| `<Active Source>`, `<Set Stream Path>`, `<Routing Change>` | any device | Records the announced address as the input on screen (except an `<Active Source>` ignored as a late answer; see [The active-source question](#the-active-source-question)). If `<Set Stream Path>` or `<Routing Change>` names Kodi's address, the add-on answers `<Active Source>`. |
| `<Standby>` | another device | Ignored. A console sends one when it stops being the active source, and that must not pause Kodi. |

## The TV's power

The add-on keeps the TV's power as unknown (at start), on, or off.
- **On:** TV messages (above) or a power check can show it.
- **Off:** only a power check can set it. Not every TV announces that it is going off, so the
  add-on doesn't rely on it. A `<Standby>` from the TV, or a power report other than "on" or
  "going on", only brings a check forward to 3 seconds later.
- **The tested TV and `<Standby>`.** In the 2026-11-26 logs, the tested Philips sent `<Standby>`
  before each of the add-on's 8 "off" verdicts that day, 0.9–2.3 seconds earlier. The
  CHANGELOG's older quirk 2 says it sent none.

### The power check

**What it sends.** It is `<Give Device Power Status>` to the TV, waiting for
`<Report Power Status>`. Since 0.9.0 it is sent from inside the add-on (`_probe_power_inprocess`):
- It uses its own blocking handle on the CEC device, opened and closed by the watchdog thread.
- It first reads the add-on's logical address (`CEC_ADAP_G_LOG_ADDRS`), then makes one
  `CEC_TRANSMIT`. This is the same message `cec-ctl` would send.
- It waits 500 ms on the fast path and 1000 ms otherwise.
- Its flags are 0, so a reply is not also handed to the follower, where it would look like
  the TV talking by itself.

**Results:**

| Result | When |
|---|---|
| On | The TV answers "on" (`0x00`) or "going on" (`0x02`). |
| Off | The TV answers "standby" (`0x01`) or "going to standby" (`0x03`); or the TV took the message but didn't answer; or nothing acknowledged at address 0. |
| Unknown | Anything else, for example when the adapter isn't set up. Never acted on. |

These readings match how the add-on read `cec-ctl`'s printout before 0.9.0. A test compares the
two for every combination of send status, receive status and reply.

**Rules:**
- **One check at a time,** from the watchdog thread only, because the kernel gives a reply to
  the first one waiting.
- **Skipped when the TV just talked:** if the TV sent a message showing it is on in the last 3
  seconds, no check is made. Holding a key floods the bus and delays the TV's answer.
- **Fallback to `cec-ctl`.** The add-on uses the `cec-ctl` check for the rest of the session
  after `ENOTTY` or `EFAULT`, or after `EINVAL` three times with no completed transmit in between.
  Other errors count as unknown.
- **Slowing down.** After 5 unknown results in a row, the regular interval becomes at least
  10 seconds. Requested checks, and the re-checks after an "off" verdict, still run when due.

### The "off" verdict

The TV becomes "off" only after two checks in a row say off: the first, then a confirming check
with a 1000 ms wait (both in `_run_power_probe`). `_commit_off_verdict` then rejects the verdict
when any of these happened:
- the TV sent a message showing it is on since the first check started, or within the last 3
  seconds;
- the add-on sent `<Image View On>` within the last 8 seconds (the tested TV needed 1.1–5.8
  seconds to answer again after a wake);
- the add-on recorded a different input during the checks, or switched the TV to Kodi itself
  (a device repeating the input already recorded doesn't count).

Once the TV is believed off, a single "off" result keeps it off. The exception is a video
playing on Kodi's input with a TV-off choice other than "Keep playing": then the full two-check
verdict runs again.

### When the TV is checked

The watchdog decides on every pass:

| Situation | Check interval |
|---|---|
| A video plays on Kodi's input and its TV-off choice isn't "Keep playing" | every second (500 ms first wait) |
| "Mute Kodi while the TV is off" is on, the TV isn't believed off, and something audible plays that the mute would silence | every second (500 ms first wait) |
| "Mute Kodi while the TV is off" is on, or there is something the TV-off choice would still act on: a video playing while the input on screen isn't Kodi's, or a paused video with a Stop choice | TV unknown: every second · on: every 10 s · off: every 30 s (1000 ms waits) |
| After an "off" verdict | two extra checks, 3 and 10 seconds later |
| The start-up switch is waiting (see below) | one check each about 10, 20 and 30 seconds after the add-on started, whatever the rows above say |
| None of the above | no regular checks |

**Extra checks on request:**
- when the bus reader starts;
- 5 seconds after the add-on's own standby;
- when playback starts or resumes while the TV is believed off (not for music that is kept
  audible);
- when the screensaver closes while the TV is believed off;
- after the TV messages listed above.

When none of the rows applies, a requested check still runs if a TV-off choice isn't "Keep
playing" or "Switch TV back to Kodi when playback resumes" is on. Otherwise it is dropped.

## The input on screen

The add-on keeps one value for the input the TV shows (`_displayed_pa`). It is:
- **unknown** at start, unless the previous copy of the add-on handed it over (see "When the
  add-on restarts in a running Kodi");
- **an address** from the latest `<Active Source>`, `<Routing Change>` or `<Set Stream Path>`
  on the bus (except an `<Active Source>` ignored as a late answer), Kodi's own address when the add-on switches the TV to Kodi itself, or the
  previous value when a wrong "off" is undone;
- **"off"** in two cases:
  - an "off" verdict finds a video playing with a choice other than "Keep playing";
  - the second TV-off step is about to act.

  It is set before the pause or stop is tried, and kept even if nothing is done, for example
  in gaming mode.

Two rules fix up a stale value:
- **Leftover "off".** The TV has been on for 10 seconds without saying which input it shows,
  but the value is still "off". It becomes unknown, quietly, with no pause or resume, so the
  next TV-off is acted on again.
- **Remote key.** The TV forwards a remote key while the value is "off" or unknown. The TV only
  forwards keys to the input it shows, so the value becomes Kodi's address.

**Debounced decisions.** A change of the value starts a debounce timer ("Input-switch
debounce", 400 ms by default). There are four exceptions: the leftover-"off" reset, the second
TV-off step's own mark, an input taken over from the previous copy of the add-on, and any change
while the add-on is stopping. When the timer runs out,
the latest value decides (`_pause_eval`):

| New value | Action |
|---|---|
| Kodi's address | Tune in a remembered channel, or else resume the add-on's own pause (`_maybe_resume`). |
| "off" | First TV-off step: pause (`_tv_off_stage1`). |
| another address | Input-switch pause (`_maybe_pause`). |
| unknown | Nothing. |

## The start-up switch

When the add-on starts, it sets the Home window property `service.cec.power.started`. The
property lasts as long as Kodi runs. It is not a Kodi start if either holds:
- the property is already set: the add-on was updated or reinstalled in a running Kodi;
- Kodi's own process has been running for more than 3 minutes (`_KODI_START_MAX_AGE_S`, read
  from Linux's `/proc`): for example the add-on was installed, enabled, or updated from a
  version older than 0.9.2 in a running Kodi. The margin is wide because Kodi can take most of
  a minute to start its add-ons, for example while the system mounts disks.

In that case nothing happens; with "Switch the TV to Kodi if it is on" on, the add-on logs
`start-up switch: not a Kodi start (add-on restarted) -> skipped`. Otherwise, with the setting
on, the watchdog takes over:

1. **On every pass** (about once a second) it ends the switch, with a log line, when:
   - the input is known (`start-up switch: not needed, the TV shows X`);
   - gaming mode is on, the setting is off, or another CEC stack holds the device
     (`start-up switch: skipped (…)`);
   - Kodi is quitting or the add-on is stopping (no log line).

   A reading of the TV as off doesn't end it here: a TV still booting at Kodi start answers no
   power question for a few seconds, and one still going to standby could answer "on".
2. **It checks** about 10, 20 and 30 seconds after the add-on started
   (`_STARTUP_SWITCH_SETTLE_S`, `_STARTUP_SWITCH_STEP_S`). It makes its own power check then,
   even if nothing else would check the TV.
3. **Right after each check** (`_finish_startup_check`) it reads the input and power again and
   applies the rules of step 1, plus:
   - **the check answered "on", and the input is still unknown:** it sends `<Active Source>`
     (logged as `start-up switch: TV is on, input unknown -> switching it to Kodi (active
     source)`) and records Kodi's input as shown. Only an "on" from this check counts, not a
     stored state. It never sends `<Image View On>`, the wake command. While the bus reader is
     restarting, it waits for the next check instead, so the TV's reaction isn't missed; at
     the 30-second check it gives up instead;
   - **the TV is off:** `start-up switch: TV is off -> leaving it off`;
   - **after the 30-second check, with neither:** `start-up switch: no fresh "on" answer in
     30 s -> giving up`.
4. **Once per Kodi start:** after any of these outcomes it doesn't run again, whatever the TV
   does later.

## When the add-on restarts in a running Kodi

An update, a reinstall, or turning the add-on off and on stops the running copy and starts a new
one while Kodi keeps running. Kodi stops the old copy first, giving it up to 5 seconds, then starts
the new one. The gap between the two was under a second in tests.

**The hand-over.** The old copy leaves what it knows in the Home window property
`service.cec.power.handover`, which lasts as long as Kodi runs (`_write_handover`, in
`shutdown()`):
- the input on screen, if it is an address (not unknown or "off");
- the deadline of a screensaver countdown that is still waiting, read once the countdown has
  stopped (one that ran out just before the stop runs its standby decision instead, so it can't
  run twice);
- the last moment its CEC follower knew it had read everything on the bus: the start of its last
  wait for a message that ended with nothing to read.

It writes nothing when Kodi quits, when its follower didn't stop within the stop budget, when it
never held the device as sole follower, or when it has neither an input nor a waiting countdown.
Log: `handed over to the next start of this add-on: input X, standby countdown N s left`.

**Taking it over.** The new copy reads the property once and clears it, when its follower first
starts and before the follower counts as ready, so no power check runs in between
(`_adopt_handover`). It uses it only if, in all, nobody listened to the bus for 5 seconds at most
(`_HANDOVER_MAX_GAP_S`): the time since the old copy last read everything, plus any such time
the input already carried from an earlier hand-over. Quick restarts add up. Any input message on
the bus (`<Active Source>`, `<Routing Change>`, `<Set Stream Path>`), the add-on's own switch to
Kodi, or a TV-remote key while Kodi's input, unknown or "off" is recorded resets that time. It
isn't used either when another CEC stack holds the device, or when the new copy can't hear the
bus: the adapter setup (`cec-ctl --playback`) failed, or the device has no physical address. Then
it logs `… from the previous copy of this add-on not used: …`, the input stays unknown, and a
countdown is dropped: no standby until the screensaver starts again.
- **The input** is taken only if the new copy hasn't learned one yet, and quietly: no debounce,
  and no pause, resume or TV-off step follows, since the old copy already acted on it. It counts
  neither as a bus observation nor as the add-on's own switch. Log: `input handed over by the
  previous copy of this add-on: X (nothing listened for N.N s)`.
- **The countdown** continues with the time it had left once the follower is ready, if the
  screensaver still runs and standby is on: `screensaver countdown handed over: TV standby in N
  s`. A countdown that already ran out, was cancelled, or had no delay isn't handed over, so a
  screensaver session still gets at most one standby decision.
- With verbose logging it also notes a hand-over it couldn't read, an input it already knew,
  and a countdown whose screensaver had closed.

**Why 5 seconds.** An input change while nobody listens is missed, and the new copy keeps the
old input until the next input message; the limit keeps that blind window short. A restart's own
gap, as measured, is the time between the two copies (under a second) plus up to 1 second from
the follower's last wait.

**The mute at an add-on restart.**
- **Kodi 21's restored mute.** The workaround (see "Mute while the TV is off") toggles the mute
  once or twice, which only makes sense right after Kodi starts. The Home window property
  `service.cec.power.mute_checked` records that it ran, or that there was no marker to check. A
  later copy skips the toggles; where it would log `cleared …`, it logs `startup: add-on
  restarted while Kodi runs -> nothing to clear`.
- **A mute the add-on holds** (TV off) is given back by the old copy: Kodi runs the unmute right
  after the stop. The new copy mutes again a few seconds later (`startup: TV off -> Kodi
  muted`). Your unmute while the TV is off is kept.

**Not carried over:** a live channel stopped while the TV was off, and a pause to resume. The
first update from 0.9.2 or older hands nothing over, because the old copy doesn't write it, and
still toggles the mute once. The start-up switch doesn't run at an add-on restart.

## The TV-off actions

Playback is controlled through JSON-RPC:
- **What is playing:** `Player.GetActivePlayers` finds the video player, and `Player.GetItem`
  tells whether the item is a live TV channel (type `channel`) and which one.
- **Pause and resume:** `Player.PlayPause` with `play: false` / `play: true`. A pause is only
  attempted when Kodi says the stream can be paused (`Player.PauseEnabled`).
- **Stop:** `Player.Stop`.
- **Tune in again:** `Player.Open` with `{"item": {"channelid": <id>}}`. If no playback starts
  within 15 seconds (`_RETUNE_START_S`) and Kodi isn't playing live TV, the watchdog logs it
  once (`_check_retune_started`). It only logs: a retry could hit the same failing stream add-on
  again. Any playback that starts meanwhile, or Kodi stopping the add-on, cancels the check.

**First step, pause** (`_tv_off_stage1`, after the debounce).
- **When it runs:** after an "off" verdict that found a video playing with a choice other than
  "Keep playing", while the input wasn't already "off".
- **What it does:** it pauses the video if it is still playing. A stream that can't be paused
  keeps playing until the second step.
- **When it does nothing:** gaming mode is on, the add-on is stopping, Kodi is quitting, or the
  TV was found on again meanwhile.

**Second step, stop** (`_settle_tv_off`).
- **When it runs:** at the 3- and 10-second re-checks, when they find the TV still off, within
  15 seconds of the change to "off".
- **When it does nothing:** gaming mode is on, the add-on is stopping, or Kodi is quitting.
- **Vetoes.** Before acting, it checks the verdict's vetoes again (`_stage2_veto`). It does
  nothing if:
  - the TV is on again;
  - the TV sent a message showing it is on since the check started, or within the last 3
    seconds;
  - the add-on woke the TV within the last 8 seconds;
  - the add-on recorded a different input, or switched the TV to Kodi itself, since the check
    started;
  - it did either after the TV went off, and the recorded input is no longer "off".
- **Stop choices** stop the video, paused or not. For live TV with "Stop, and tune in again",
  the channel id is remembered.
- **"Pause"** pauses anything still playing. If it can't be paused, it is stopped instead, and
  a live channel is remembered.

**Screensaver token.** Kodi closes the screensaver on every stop. Without care, that close would
look like "someone is back" and wake the TV. So right before a stop, if the screensaver is on
and the TV is believed off, the add-on notes that the next screensaver close within 30 seconds
is its own (`_own_stop_token`). That close then leaves the TV off. The note is cleared when the
screensaver starts again.

**A wrong "off".** If the 3-second re-check gets an "on" answer, or the TV proves it is on
before then, the TV never went off. Then `_undo_wrong_off` puts the previous input back, which
resumes the add-on's pause when that input was Kodi's. Later "on" answers are left to the TV's
own messages, because by then a real off-and-on is possible.

**Coming back** (`_maybe_resume`, when the input becomes Kodi's address):
1. A remembered channel is taken, then tuned in once, unless:
   - gaming mode is on;
   - the add-on is stopping, or Kodi is quitting;
   - something is playing or opening.
2. Otherwise, the add-on's own pause is resumed if "Resume when the TV switches back to Kodi"
   is on.

New playback, the user resuming, or a stop by the add-on clears its claim on the pause.

## The screensaver: standby and wake

**When the screensaver starts** (`onScreensaverActivated`):
1. Any old countdown is cancelled, and the screensaver token is cleared.
2. With standby enabled, a countdown runs for the delay, in 1-second steps. With a delay of 0
   the decision is made at once.
3. During the countdown, the periodic active-source questions run if they are enabled, except
   while the TV is believed off.

**The decision** (`_evaluate_and_fire_standby`) goes through these checks in order. The log
shows each outcome as `standby decision: <code>`. A standby sent without the input check (row
4) only logs `screensaver still active after <N> min -> TV standby`.

| Check | Outcome |
|---|---|
| Gaming mode on | `SUPPRESS_GAMING` |
| Screensaver no longer active | `SUPPRESS_DEACTIVATED` |
| A check found the TV off within 60 s | `SKIP_TV_OFF` |
| "Only standby when Kodi is the active HDMI source" off | standby |
| Otherwise: the active-source question (if enabled), then gaming and the screensaver are checked again | `SUPPRESS_GAMING` / `SUPPRESS_DEACTIVATED` |
| Input unknown | `SUPPRESS_UNKNOWN`, or `FIRE` with "Send standby even when active source is unknown" |
| Input is another address, or "off" | `SUPPRESS_OTHER_ACTIVE` |
| Input is Kodi's address | `FIRE` |

After the standby message the add-on asks for a power check 5 seconds later. It runs when any
feature needs the TV's power, and mutes Kodi then (if that is on).

**When the screensaver closes** (`onScreensaverDeactivated`):
1. The countdown and the periodic questions stop.
2. If Kodi is quitting, nothing else happens.
3. If the TV is believed off, a power check is requested.
4. If the close comes from the add-on's own stop (the token), the TV stays off.
5. If "Wake TV when screensaver is dismissed" is off, nothing more happens.
6. **Music with the TV off.** This step applies when all of these hold: the TV is believed off,
   both mute settings are on, the add-on is in sole charge of the device, and Kodi's "Disable
   screensaver when playing audio" is on. Then:
   - Loaded music leaves the TV off. A loaded video goes on to step 7.
   - If nothing is loaded yet, the decision waits (`_settle_pending_wake`) until music or a
     video appears. If nothing plays or opens, it decides after 1 second. It never waits
     longer than 15 seconds.
7. Otherwise the TV is woken: `<Image View On>`, plus `<Active Source>` when "Also switch HDMI
   input to Kodi" is on.

### The active-source question

**What it does.** The add-on runs `cec-ctl -d <device> -n --request-active-source` at these
times:
- before a standby decision, when "Only standby when Kodi is the active HDMI source" and "Probe
  CEC bus for active source before standby" are both on;
- during the countdown, when "Probe CEC bus for active source before standby" is on and the
  interval *N* is above 0. It runs once when the countdown starts, then *N* seconds after the
  previous question's watch (up to 2 seconds) ended. It is skipped while the TV is believed
  off.

`-n` tells `cec-ctl` not to wait for an answer. By the CEC standard the device on screen
answers with `<Active Source>`, an ordinary broadcast that the add-on's bus reader records.
Whether the tested TV answers is still to be confirmed live. The add-on watches for up to 2
seconds (`_probe_active_source`), checking every quarter second, and ends the watch at the
first check after an input message was recorded (`probe: fresh observation phys-addr=X
dt=Nms`, where X is the recorded input). Nobody answers for Kodi, so while Kodi is showing the
watch normally runs the full 2 seconds (`probe: no fresh observation within 2.0s`).

Two rules keep answers from misleading the add-on:
- **An `<Active Source>` right after Kodi took the input is ignored.** If the add-on switched
  the TV to Kodi itself after the question went out (for example you came back during the
  watch), any `<Active Source>` (from any device, the TV included) arriving within 2 seconds of
  the question is taken for a late answer and ignored. It is logged as `bus: ACTIVE_SOURCE (LA
  n) X ignored: it answers the active-source question asked before Kodi took the input`. A
  real switch announced in that window is missed until the next input message.
- **An answer repeating the recorded input is no input change.** It ends the watch, but it
  doesn't count as an input change for the "off" verdict and the second TV-off step.

**Before 0.9.1.** The command was `cec-ctl -d <device> --request-active-source -n`. Found on
2026-11-26 from the installed `cec-ctl` manual, the `cec-ctl` source and the Linux kernel
source:
- **`cec-ctl` waited for the answer itself.** Its manual says `-n` applies to the messages that
  *follow* it, so placed after the message it did nothing. `cec-ctl` waited up to 1 second.
- **The kernel gave the answer to `cec-ctl` only.** While a sender waits, the kernel takes the
  first matching message as its reply: for this broadcast question, the first `<Active Source>`
  from any device. It hands the reply to that sender and, bus monitors aside, to no one else,
  unless the sender asks for `CEC_MSG_FL_REPLY_TO_FOLLOWERS` (`cec-ctl --reply-to-followers`).
- **So the answer almost never reached the add-on.** A device's own `<Active Source>` sent in
  that second (for example a console that was just switched on) was missed too, if it was the
  first `<Active Source>` in that second, which it always was while Kodi was showing.

## Mute while the TV is off

**What the watchdog wants** (`_mute_desired`):

| Situation | Wanted state |
|---|---|
| "Mute Kodi while the TV is off" off, or another CEC stack holds the device | not muted by the add-on |
| TV power unknown, or the bus reader is restarting | no change |
| TV on | not muted by the add-on |
| TV off, "Keep music playing out loud" on, and music loaded (playing or paused), or music within the last 10 s and no video | not muted by the add-on |
| TV off, otherwise | muted |

**What it changes** (`_reconcile_mute`). It brings Kodi in line, touching only the add-on's own
mute:
- It mutes only an unmuted Kodi, and from then on counts that mute as its own.
- It unmutes only a mute it still owns.
- If someone else unmutes Kodi while the TV is off, the add-on leaves the sound alone until the
  TV has been on again.

**How it mutes.** It uses Kodi's `Mute` built-in, reading the real state before and after. It
doesn't use JSON-RPC `Application.SetMute`: during an AirPlay session Kodi forwards that to the
sending phone or Mac, and it keeps the volume bar on screen. A mute change that doesn't take is
retried 10 seconds later.

**Never waiting on Kodi's main thread.** The built-in is posted to Kodi's main thread, followed
by `SetProperty(service.cec.power.sync,<token>,home)`. Kodi runs posted built-ins in order, so
once that Home window property shows the token, the toggle has run (`_post_mute`,
`_wait_mute_post`). The add-on waits for that at most 2 seconds, polling, and never runs a
built-in with "wait".
- **Why:** while Kodi stops the add-on (turned off, updated, reinstalled), its main thread waits
  for the add-on. A waiting built-in holds Python's shared lock meanwhile, and Kodi hung for
  good (fixed in 0.9.3; see the changelog).
- **Kodi slow:** a toggle Kodi hasn't run within 2 seconds counts as unconfirmed. The add-on
  sends no other toggle and the watchdog decides nothing about the mute until Kodi has run it.
- **Kodi stuck:** if the marker still hasn't shown after 30 seconds (`_MUTE_POST_LOST_S`), the
  add-on posts a fresh marker behind it, and again every 30 seconds. Log: `a posted mute toggle
  hasn't run in Kodi for 30 s -> checking that Kodi runs posted commands`.
  - Once a marker shows, nothing the add-on posted is still waiting in Kodi, and it reads the
    mute afresh: `Kodi runs posted commands again -> reading the mute afresh`.
  - Until then, where the toggle leaves the mute counts as unknown. Kodi drops posted messages
    only while it quits.
- **In the start-up check after a Kodi start** (before the Kodi 21 workaround below has run in
  this Kodi run), a toggle may only clear Kodi's restored mute flag. So the add-on doesn't assume
  where that toggle leaves the mute until Kodi has run it.
- **Once Kodi stops the add-on** (`abortRequested`), the watchdog changes no mute, and the add-on
  starts no pause, resume or tune-in: `Player.PlayPause` waits on Kodi's main thread, and so can
  `Player.Open` with a channel. A stop that begins during the one frame a pause is in flight
  costs a 5-second freeze, which Kodi recovers from.

**Across restarts.** Kodi saves its mute state with its settings before add-ons are told to stop.
So the add-on keeps a marker file, `tv_off_muted`, in its data folder:
- `held` is written before it mutes (in the start-up check, right after);
- `released` is written when it gives the mute back;
- `override` is added while the user has unmuted during the current TV-off period.

**When the add-on stops while it holds the mute**, it works from the state Kodi will be in,
counting a toggle that is still waiting:
- **Muted:** it posts the unmute, which Kodi runs right after the stop, writes `released`, and
  logs `add-on stopping -> Kodi unmutes once the add-on has stopped`.
- **Unmuted:** Kodi is unmuted already, or the waiting toggle unmutes it. It posts nothing,
  writes `released`, and logs `add-on stopping -> Kodi unmuted`.
- **Unknown:** a toggle from the start-up check after a Kodi start, a fresh marker still waiting
  (Kodi stuck for 30 seconds or more), or a mute that can't be read. It posts nothing, keeps
  `held`, and the next start sorts it out. Log: `add-on stopping: could not unmute Kodi`.
- **When Kodi itself quits**, it has already saved the mute: the add-on posts nothing, logs
  `Kodi is quitting while this add-on holds the mute -> the next start clears it`, and keeps
  `held`. The next start's check clears the mute.

If the marker exists at the next start, the add-on waits at least 3 seconds and until the TV
state is known (at most 30 seconds). Then it uses the marker to tell its own saved mute from the
user's. It also works around a Kodi 21 bug: Kodi restores a saved mute only into an internal
flag, so it starts audible but "muted" inside, and its next mute toggle only clears that flag.

The workaround's toggles go out one at a time. If Kodi is slow, the next watchdog pass carries on,
and the check counts as done only once they have run. Meanwhile the marker says `held`: a copy
stopped between the two toggles may leave Kodi muted, and the next copy then treats that mute as
the add-on's.

When the add-on is stopped during the fix (not when Kodi quits):
- **Toggle 1 has run and muted Kodi:** it posts toggle 2, which Kodi runs right after the stop,
  and puts the marker back.
- **Toggle 2 is already posted, or toggle 1 left Kodi audible:** it only puts the marker back.
- **Toggle 1 is still waiting:** it logs `add-on stopping during the start-up mute fix -> the
  next start checks the mute` and leaves `held`.

When the fix ends with Kodi audible, the marker no longer says `held`. This workaround runs once
per Kodi run (see "When the add-on restarts in a running Kodi"). The full rules are in
[CHANGELOG.md](../CHANGELOG.md) under 0.8.0.

## TV remote and speaker wake

**TV remote.** A key press the TV forwards goes to `_on_remote_key`:
- Power keys (`0x40`, `0x6B`, `0x6C`, `0x6D`) are dropped.
- Known keys are sent to Kodi with JSON-RPC `Input.ButtonEvent`, `keymap: "R1"` (Kodi's remote
  keymap), if "Control Kodi with the TV remote" and the key's group are on.
- Unknown keys are logged and dropped.

The key table is `_REMOTE_KEYS`. It lists only the codes the tested Philips TV was seen to send.

**Speaker wake.** The speaker-wake key is handled apart from the other keys (`_track_wake_hold`):
- The tested TV sends a held key as repeated press/release pairs. A press within 0.7 seconds of
  the previous one continues the hold.
- After 1 second of holding, the boost starts on its own thread.
- A tap is passed on as the normal button 0.7 seconds later, once no repeat followed, if
  "Control Kodi with the TV remote" and the colour buttons are on.

**The boost** (`_start_speaker_wake`):
1. Reads the volume and mute state (`Application.GetProperties`).
2. Unmutes Kodi if needed and sets the volume to 100 (`Application.SetVolume`).
3. Afterwards, puts the volume back unless someone changed it during the boost. It also
   restores the mute state: the one from before the boost, or the one "Mute Kodi while the TV is
   off" chose during the boost.

A new trigger during a boost moves its end later.

## Gaming mode

Gaming mode is kept in two places:
- the add-on setting `gaming_mode`;
- the Home window property `service.cec.power.gaming`, which is `1` while it is on.

The checks read the property. When the settings are read, at start and after every change, the
property is set from the setting. `RunScript(service.cec.power,gaming=…)` sets the property, and
then the setting.

**What it blocks:** the standby decision, the input-switch pause, both TV-off steps, the
tune-in, and the start-up switch (which it ends for that Kodi start).

**What it doesn't block:**
- the wake when the screensaver closes;
- resuming a pause the add-on made earlier;
- switching the TV to Kodi when you resume;
- the mute;
- the TV remote and speaker wake.

## Logging

Every line contains `[service.cec.power]`. With "Verbose log output" on, the add-on's detail
lines are written at Kodi's normal log level, because Kodi drops debug-level lines unless its
own debug log is on. The meaning of the main lines is in
[troubleshooting.md](troubleshooting.md).
