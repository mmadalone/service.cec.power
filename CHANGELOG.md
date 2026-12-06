# service.cec.power — CHANGELOG & engineering notes

Kodi service add-on for HDMI-CEC on Raspberry Pi 5 (Kodi 21, kernel 6.x, `vc4_hdmi`,
`/dev/cec0`). Runs as the **sole CEC stack** — Kodi's built-in libCEC "CEC Adapter"
peripheral must be **disabled** (Settings → System → Input → Peripherals; a Pi 5 lists
**two** "CEC Adapter" entries, one per HDMI port, sharing one settings file — disable both).
Since 0.7.0 the add-on itself passes the TV remote's keys to Kodi (the UC Remote 3 uses
JSON-RPC, unaffected).

## Status: v0.9.4 — log a tune-in that didn't start (2026-12-02)

Offline harness in `tests/`: 422 checks (5 new); 5 planted bugs, each caught.

On-device: installed 2026-12-03 00:15, clean start. The new warning hasn't been seen live yet: no
live channel was stopped at a TV-off in the first day, and no tune-in has failed since.

- **Why:** on 2026-12-01 at 18:38:42 the add-on tuned live channel 470 in again when the TV came
  back on. The channel plays through another add-on, whose play script Kodi then killed when it
  didn't stop within 5 s (`script didn't stop in 5 seconds - let's kill it`). Nothing started,
  but the add-on's log showed only `TV back on Kodi -> tuning in live TV channel 470 again`.
- **Change:** after a successful `Player.Open`, `_retune` records `(channel, deadline)` in
  `_retune_check` (under `_pause_lock`). `_on_playback_started` clears it. The watchdog's
  `_check_retune_started` takes it once the 15 s (`_RETUNE_START_S`) have passed, and logs a
  warning, `tune-in of live TV channel N didn't start within 15 s (…)`, unless Kodi plays live
  TV, or Kodi is quitting or stopping the add-on.
- **Log only, on purpose:** no retry and no delay. On 2026-12-02 a 20 s Kodi freeze came from the
  other add-on's stream relay stalling (`inputstream.adaptive` waited on it while Kodi closed
  the player). A retry would add requests to a stalled relay. Tune-ins right after a TV wake
  played normally, so a delay buys nothing.
- **Harness:** the fake Kodi's `open_starts` (False: `Player.Open` answers OK but nothing plays).

## Status: v0.9.3 — keep what the add-on knows across an add-on restart (2026-11-28)

Offline harness in `tests/`: 417 checks (77 new); 47 planted bugs, each caught. The hand-over had
its own reviews: a Fable review of the plan found six problems, fixed before the code was written,
and a Fable review of the code found four more, fixed with tests (see "From the plan review" and
"From the code review" below the hang block). The live checks found a Kodi hang that dates from
0.8.0 (next item), fixed in this release after its own reviews (listed inside that block).

On-device (2026-11-28, on the test box):
- **Hand-over:** an add-on restart with the TV on Kodi passed the input on (nothing listened for
  1.3 s). A restart 2 minutes into a screensaver countdown passed on 480 s, and the standby went
  out on time. An add-on stopped for 7 s was refused (8.1 s, limit 5 s).
- **Hang fix (installed 20:21):** the scenario that hung Kodi, the add-on turned off for 7 s while
  it held the mute with the TV off, was run again:
  - Kodi kept answering (34 of 34 checks, slowest 76 ms), with no "let's kill it";
  - Kodi was unmuted right after the stop, and the new copy muted it again.

  A quick off and on did the same.
- **Mute:** a TV-on unmute and a watchdog TV-off mute (`TV off -> Kodi muted` 24 ms after the
  verdict) both worked through the posted toggle, with no mute flicker at add-on restarts.

- **Kodi hang when the add-on stops while it holds the mute** (since 0.8.0; seen 2026-11-28
  16:33 when the add-on was turned off with the TV off; gdb):
  - **The deadlock:**
    - `shutdown()` → `_release_mute_on_stop` → `executebuiltin("Mute", True)` waits in
      `CApplicationMessenger::SendMsg` for the main thread, holding the GIL (no
      `DelayedCallGuard`, ModuleXbmc.cpp).
    - Kodi's job thread in `CScriptInvocationManager::Stop` holds the manager lock through
      `CPythonInvoker::stop`. After 5 s ("let's kill it") it waits for the GIL.
    - The main thread in `CScriptInvocationManager::Process` waits for that lock. It hits
      every disable, update or reinstall while the add-on holds the mute (TV off), and a stop
      during a speaker wake started while Kodi was muted, including automatic updates.
  - **The fix:** mute toggles are posted (`_post_mute`), followed by `SetProperty(
    service.cec.power.sync,<token>,home)`. Posted built-ins run in order, so the add-on polls
    that property to know the toggle ran (`_wait_mute_post`: `time.sleep`, not `waitForAbort`,
    which runs Kodi callbacks while `_wake_lock` is held; 2 s cap).
    - No new toggle while one is pending (`_set_mute` returns None; the watchdog waits).
    - A marker missing for `_MUTE_POST_LOST_S` (30 s) gets a fresh one (no Mute) behind it, every
      30 s. Once one shows, nothing posted is still queued, and the mute is read afresh. Until
      then the toggle's outcome is unknown (`_predicted_muted` None).
    - Right after a Kodi start (`sure=False`, before the Kodi 21 fix ran in this Kodi run), a
      toggle's outcome is unknown too: it may only clear the restored flag.
    - At stop, the unmute is posted for the state Kodi will be in (`_predicted_muted`) and the
      marker says `released`.
    - A speaker-wake boost cut short by the stop doesn't put the add-on's own mute back.
    - The start-up fix runs toggle by toggle and can carry on at the next pass (`_mute_fix_step`).
      `mute_checked` is set only when it's done, and the marker says `held` meanwhile.
    - Once `abortRequested()`: no mute change (`_reconcile_mute`) and no `Player.PlayPause`
      (`_pause_eval`). `_tv_off_blocked` blocks the TV-off steps and `Player.Open` (`_retune`).
  - **Harness:** the fake Kodi runs posted built-ins in order after `gui_delay`, holds them while
    `main_thread_busy`, and fails a test on any waiting built-in, or on `Player.PlayPause` /
    `Player.Open` while Kodi stops the add-on. `Env.kodi_stops_addon()` and `restart_addon()`
    stop the add-on the way Kodi does.
  - **Review:** a Fable review of the plan found six problems:
    1. `waitForAbort` re-entering callbacks under `_wake_lock`;
    2. toggles stacking while Kodi is slow;
    3. a start fix that couldn't resume;
    4. a stop between the fix toggles;
    5. a "held" marker adopting your later mute;
    6. `Player.Open`'s PIN dialog.

    All six are fixed.
  - **A Fable review of the code** found no remaining path to a hang, and five ways to end with
    the wrong mute, all needing a narrow timing window. All are fixed with tests:
    1. A stop while the first start-up mute was pending posted a second toggle on a guess. Its
       outcome is now unknown (`sure=False`), so nothing is posted and the marker stays `held`.
    2. A stop during the start-up fix left Kodi muted. `_stop_mute_fix` now posts toggle 2 once
       toggle 1 has muted, and `_mute_fix_step` becomes 2 only after it is posted.
    3. An interrupted fix left the marker `held` behind. The override outcome now clears it.
    4. A start-up unmute taking over 2 s was taken for your unmute, so no mute came until the
       TV had been on. `_seen_muted` is now None, as in the normal unmute.
    5. A pending toggle was given up blindly after 30 s, so a late one could flip the result at a
       stop. The fresh marker replaces that.

    Also: a resumed fix pass no longer waits another 2 s under `_wake_lock`; the fake Kodi's queue
    is locked; and a stop from Kodi's main thread (which keeps running posted commands) is
    tested. `_predicted_muted` checks the marker before reading the pending toggle (that check
    may post the fresh one). In all, 23 planted bugs, each caught.

- **Why:** an add-on restart in a running Kodi (an update, a reinstall, off and on) started a
  copy that didn't know the TV's input. On 2026-11-28 a restart at 14:45 was followed by a
  screensaver at 14:54 whose standby would have been skipped (`SUPPRESS_UNKNOWN`): the tested TV
  never answers `<Request Active Source>`, and 0.9.2's start-up switch skips add-on restarts.
- **Hand-over** (Home window property `service.cec.power.handover`, JSON
  `{"v":1, "until", "unheard", "pa", "standby_due"}`):
  - The stopping copy (`_write_handover`, in `shutdown()` after the joins, before anything that
    can wait on Kodi's GUI thread) writes the input (an address only), the deadline of a
    countdown still waiting (`_standby_due`, set in `_schedule_standby`, cleared on cancel and
    when the worker starts deciding, read after the joins), and `_quiet_at`. It doesn't write
    at a Kodi quit, with the follower still running, or without a `_quiet_at`.
  - `_quiet_at` is the start of an exclusive follower's last `select()` that ended with nothing
    to read: messages left unread at close fall after it, and a failed reopen can't move it.
  - The new copy (`_adopt_handover`, at the first follower start, before `_follower_mode` and
    `_adapter_ready` are set, so no power check runs in between) reads and clears it once. It
    uses it only if `unheard + (now - until) <= _HANDOVER_MAX_GAP_S` (5 s), the follower is
    exclusive, and it can hear the bus (`_configure_adapter` succeeded and `_assert_phys_addr`
    found a valid address; both now return that).
  - **The input** is adopted only if still unknown, and silently (`_acted_pa` set too, as in
    `_forget_leftover_off`). It touches neither `_bus_pa_at` nor `_claim_at`.
  - **Not-listening time adds up** over quick restarts: `_input_unheard` belongs to the input
    value. Any `_update_displayed`, or a TV-remote key while Kodi's input is shown, resets it;
    an undone wrong "off" puts it back with the input (`_off_prev_unheard`).
  - **The countdown** continues with the time left (`_start_handed_over_countdown`, once the
    adapter is ready, so its active-source questions don't overlap the adapter setup).
- **Mute fix once per Kodi run:** the `Mute` toggles (one or two) of the Kodi 21 restored-mute
  workaround run only if the Home property `service.cec.power.mute_checked` isn't set yet. It's
  set when `_startup_mute_check` runs, or at start without a marker. Where an add-on restart
  would log `cleared …`, it logs `startup: add-on restarted while Kodi runs -> nothing to
  clear`. The three outcomes after the toggles are unchanged, so your unmute while the TV is
  off survives. A mute the add-on holds is still given back by the stopping copy and set again
  by the new one a few seconds later (unchanged, not handed over). At a Kodi start
  the line now reads `cleared any mute Kodi saved from the last session`: the add-on can't tell
  whether there was one.
- **From the plan review (Fable):**
  1. A planned "countdown when the screensaver already runs" could have fired a second standby
     in one screensaver session. It was replaced by handing over only a countdown still
     waiting.
  2. The countdown first started before the CEC device was ready.
  3. The mute skip first deleted the "you unmuted while the TV is off" state.
  4. The skip was first keyed on `.started`, which is set before the mute check runs.
  5. The 5 s limit was first counted per restart, not in all.
  6. A false "listened until" time was possible after a failed reopen.
- **From the code review (Fable):**
  1. `shutdown()` read the countdown deadline before signalling the worker, so a countdown that
     ran out in that moment fired and was handed over too. It's now read after the joins.
  2. The add-on's own undo of a wrong "off" reset the not-listening time, so two quick restarts
     around it could exceed 5 s. That's what `_input_unheard` with `_off_prev_unheard` fixes.
  3. A new copy whose adapter setup failed, or with no physical address, adopted an input it
     couldn't hear change. It isn't used then.
  4. `_quiet_at` was taken after `select()` returned. It's now the start of the wait, a strict
     bound that costs up to 1 s of the 5 s.
- **Harness:** `Env.restart_addon()`; the fake Kodi's `restart()` clears the Home properties
  (a new process), as `restart_with_saved_mute()` now does too; the fake Window gained
  `clearProperty`; the countdown stand-in records `_standby_due`.
- **Behaviour changes:**
  - After an add-on restart, a screensaver standby can now fire (0.9.2 skipped it as
    `SUPPRESS_UNKNOWN`) when the old copy knew Kodi was on screen.
  - A countdown running at the restart goes on; if the hand-over can't be used, it is dropped,
    as before.
  - No Kodi 21 mute-fix toggle at an add-on restart.
  - Kodi starts are unchanged. No settings change.

## Status: v0.9.2 — switch the TV to Kodi at start, if it is on (2026-11-28)

Offline harness in `tests/`: 340 checks (37 new); 24 planted bugs, each caught (plus one that only
matters together with its twin: the pending flag and the check list each stop forced checks on
their own). A Fable review of the change and a doc fact-check found problems, fixed below.

On-device (2026-11-28, on the test box):
- a quick Kodi restart with the TV still going to standby: left off (`TV is off -> leaving it
  off`);
- a Kodi start with the TV woken by the old start hook: the TV's announcement was heard, so `not
  needed`;
- the TV turned on while Kodi was stopped, so its announcement went unheard: switched to Kodi
  10 s after the add-on started;
- an add-on restart in a running Kodi: `not a Kodi start (add-on restarted) -> skipped`.

The hook's start command was then removed on the test box.

- **Why:** after the reboot on 2026-11-27 the first screensaver standby was skipped
  (`SUPPRESS_UNKNOWN`) and the screensaver then ran for 1.5 h with the TV on. The systemd start
  hook switched the TV to Kodi the moment Kodi's process started (21:47:00); the add-on only
  listened from 21:47:04, so it never heard the TV's input announcement and didn't know Kodi was
  on screen.
- **Start-up switch** (setting `startup_switch_if_on`, "When Kodi starts" → "Switch the TV to
  Kodi if it is on", default on, like Kodi's own `activate_source`):
  - Armed once per real Kodi start: the Home window property `service.cec.power.started`
    (lives as long as Kodi) makes an add-on update or reinstall skip it, and so does a Kodi
    process older than 180 s (`_KODI_START_MAX_AGE_S`, from /proc: an install, enable or update
    from an older version in a running Kodi finds the property unset). First 60 s; raised
    because on 2026-11-28 Kodi waited 44 s for the system's disk service (mounting SD card
    partitions) before starting its add-ons, so the add-on started 49 s after Kodi.
  - The watchdog checks the TV's power itself about 10, 20 and 30 s after the add-on started
    (`_STARTUP_SWITCH_SETTLE_S`, `_STARTUP_SWITCH_STEP_S`; `_STARTUP_CHECK_MAX_S` only supplies
    the 30 in the give-up line), forced even when nothing else is watched. The switch needs a
    fresh "on" from such a check (`_run_power_probe` now returns it): on the 2026-11-27 18:32
    quick restart the TV was still shutting down ~0.8 s after the add-on started (0.5 s after
    its bus reader started).
  - On "on" with the input still unknown: `<Active Source>` + self-claim. Never
    `<Image View On>`: it must not wake a TV still going to standby.
  - It ends on a known input, gaming mode, the setting off, shared mode, stopping or quitting
    (checked every pass), on a check that finds the TV off, and after the 30 s check with no
    fresh "on" or "off".
  - From the review and the doc check: only a start-up check ends it for "TV off". An earlier
    "off" reading, e.g. of a TV still booting at Kodi start (it answers nothing for a few
    seconds), used to end it for good, so the switch never came. With the bus reader
    restarting it waits for the next check instead of switching unheard (at the 30 s check it
    gives up).
- **Behaviour changes:** the TV is switched to Kodi at a Kodi start when it is on and its input
  unknown (this can pull it off a console unless gaming mode is on, as the old start hook did).
  On the test box the systemd hook's start command was removed with this release (2026-11-28),
  so after a Kodi restart the TV stays off (the stop hook's standby) until it is turned on.

## Status: v0.9.1 — standby check gets its answers; CEC device claim retries (2026-11-26)

Offline harness in `tests/`: 303 checks (27 new); 14 planted bugs, each caught. The fake cec-ctl
now models cec-ctl's option order and the kernel's reply routing: under the old order the
behaviour tests fail, not only the order check. A Fable review of the change found two problems
the new answers could cause (fixed below, with tests).

On-device (2026-11-27/28, on the test box):
- clean starts, also after a reboot;
- standby with Kodi on screen fired, and the TV went off and Kodi muted;
- a TV already off was skipped (`SKIP_TV_OFF`);
- with the TV on its home screen, `SUPPRESS_OTHER_ACTIVE`;
- the tested TV answered none of 11 active-source questions, on Kodi or on its home screen;
- a paused live channel was stopped under the screensaver and tuned in again when the TV came
  back;
- an add-on restart took the CEC device without a retry;
- the next-day log was clean (14.5 h, three standbys).

- **Standby check fixed** (found while writing the docs; older than 0.9.0):
  - The question before a standby ran `cec-ctl --request-active-source -n`. cec-ctl applies
    `-n` only to the messages after it (man page; cec-ctl.cpp builds each message as its option
    is parsed), so it waited up to 1 s for the reply itself.
  - While a sender waits, the kernel takes the first matching message as its reply: for this
    broadcast question, the first `<Active Source>` from any device (cec-adap.c). It hands it to
    that sender (and bus monitors) only, unless CEC_MSG_FL_REPLY_TO_FOLLOWERS is set. So the
    follower almost never saw the answer, and missed a device's own `<Active Source>` if it was
    the first in that second (always, while Kodi was showing).
  - Now `-n --request-active-source`: cec-ctl doesn't wait, and the answer reaches the
    follower as an ordinary broadcast.
  - Behaviour changes:
    - Another device showing during the screensaver now suppresses standby through its answer.
    - Right after a restart, with the TV on its own apps, a `0.0.0.0` answer gives
      `SUPPRESS_OTHER_ACTIVE` instead of `SUPPRESS_UNKNOWN` (with "Send standby even when active
      source is unknown" on: instead of a standby).
    - An answer that changes the recorded input during a power check rejects that one "off"
      reading (the next check retries). One right after an "off" verdict can keep stage 2 from
      stopping a video; it never causes a wrong stop.
  - Two problems the answers could cause, found by the review and fixed:
    - **A late answer undid the wake.** A question goes out, you come back within a moment, and
      the add-on switches the TV to Kodi; the console's answer to the earlier question then
      arrived and put the console back (no resume, wrong input until the next input message).
      Now an `<Active Source>` arriving within 2 s of a question that went out before the
      add-on's own latest input switch is ignored and logged (`… ignored: it answers the
      active-source question asked before Kodi took the input`). A round also no longer asks
      once it has been told to stop.
    - **A repeated input counted as an input change.** A device repeating the input already
      recorded (an answer, typically) bumped `_displayed_at`, which the "off" verdict and stage 2
      compare: they then logged "the TV changed input meanwhile" or "an input was reported
      after the TV went off" although nothing changed, and stage 2 skipped its stop. Now a
      repeat refreshes only the question's watch (`_bus_pa_at`). TV messages still veto through
      `_tv_alive_at`, as before.
  - To check on the TV:
    - If it answered `0.0.0.0` while showing Kodi, every standby would be skipped (fails
      safe). Fallback: switch off "Probe CEC bus for active source before standby".
    - Whether it answers the question while in standby. That only matters with the mute
      setting off. With it on, the add-on re-checks an off TV every 30 s and the questions are
      skipped. With it off, the TV can be off without the add-on knowing, or known off for more
      than 60 s, and the last question is still asked.
- **Taking the CEC device after an add-on update:**
  - Kodi 21.3 unloads the old copy before installing an update (AddonInstaller.cpp: UnloadAddon,
    Install, LoadAddon). It waits up to 5 s for it to stop (PythonInvoker.cpp,
    PYTHON_SCRIPT_TIMEOUT), then raises SystemExit in its threads. An old copy that overran
    that could still hold the exclusive follower. The new copy then fell back to shared mode for
    the session, with a wrong "Kodi's CEC Adapter is on" warning. Rare: this add-on normally
    stops in 1–2 s.
  - `_claim_follower` now retries EBUSY every 0.5 s for up to 5 s (`_CLAIM_RETRY_S`) before
    that fallback. It logs `… is busy -> retrying …` and `… is free again after N s …`. A stop
    or abort during the wait ends it, and the supervisor closes the device. Other errors
    still raise.
  - Behaviour change: when Kodi's own CEC Adapter really is on, its warning comes 5 s later.
- **Comments:** the TV does send `<Standby>` before it powers off (2026-11-26 logs). Later
  playback while the TV is off is paused only while Kodi's input is still recorded as shown.

## Status: v0.9.0 — pause or stop on TV-off (videos / live TV), leaner add-on (2026-11-26)

Offline harness in `tests/` (276 checks; 56 planted bugs, each caught, plus one that can't
change a result). One adversarial review (4 lenses, each finding re-checked by a verifier)
found 10 issues, fixed below. An audit per the project rules followed: pylint, ruff, branch
coverage (84 %), and searches for risky patterns. It found 7 issues; 5 are fixed below and 2,
plus a minor one, are listed under Known limits. On-device (2026-11-26): pause and resume, and
stop and tune in again (two kinds of live TV, and a web stream that can't pause), work as
described; the screensaver path and the Programs launch are still to check.

Why: you wanted to choose between pausing and stopping, separately for videos and live TV.
A paused live channel keeps streaming: a paused channel from a streaming-TV add-on keeps its
plugin, session, Widevine decoder and ~27 manifest fetches a minute running. Live TV also
drifts behind its guide while paused, and the 7 direct web-stream channels very likely can't
pause at all. And the add-on's own memory and process use.

- **When the TV is turned off** (new group in the settings, with the two mute settings):
  - `tv_off_video`, "Videos (films, episodes, recordings, replays)": keep playing / pause
    (default, as before) / stop.
  - `tv_off_livetv`, "Live TV channels": PVR channels (`Pvr.IsPlayingTv`, PseudoTV Custom
    channels included). Keep playing / pause / stop / stop, and tune in again when the TV is
    back on Kodi (default). Guide replays and live streams started outside the TV guide
    count as video.
  - Replaces `pause_on_tv_off`, removed without conversion: a stored "off" would be ignored
    (here it was the default "on"). Kodi keeps the old value as an invisible leftover.
- **Two stages**:
  - At the "off" verdict, every choice except keep pauses what plays.
  - At the +3 s / +10 s re-checks, within 15 s of a real change to "off", the stop choices
    stop. As with Kodi's own CEC Stop, that includes what is already paused (by you, or by
    the add-on for an input switch), whatever input the TV was showing.
  - The re-checks also catch what started meanwhile (PseudoTV's next programme). A stream
    that can't pause is stopped there.
  - Before acting, the re-check re-applies the verdict's checks: the TV said nothing since the
    probe started, no wake of ours within 8 s, and no input change. A booting TV routes to Kodi
    before it answers power queries.
  - Playback started later while the TV is off is never stopped. It is paused only while Kodi's
    input is still recorded as on screen (as before); otherwise it keeps playing. A wrong "off" is
    undone by the +3 s re-check: the previous input comes back, and nothing is stopped before
    it. If that input is Kodi's and "Resume when the TV switches back to Kodi" is on (the
    default), the pause is resumed.
  - Pause and resume decisions now run one at a time, so a return to Kodi can't overtake a
    pause that is still in progress (review of the audit fixes).
- **Commands**: JSON-RPC `Player.PlayPause {play: false/true}` (safe to repeat; releases
  Python's lock; also used for input-switch pausing), `Player.Stop` and
  `Player.Open {channelid}`. The old `xbmc.Player().pause()` toggle held the lock.
- **Tune in again**:
  - The channel id is remembered at the stop. It is tuned in once, when the TV shows Kodi again,
    and only if nothing plays or is opening (busy dialog).
  - It is forgotten when other playback starts, when the live choice changes to keep or stop,
    or when the add-on stops. No expiry, like a TV's last channel.
- **Screensaver**: every Kodi stop closes the screensaver (PlayListPlayer.cpp:1027,
  PlayerBuiltins.cpp:121). A one-shot token (30 s) keeps the add-on's own stop under the
  screensaver, with the TV off, from waking the TV. Limit: until Kodi's screensaver starts
  again (~10 min), a UC Remote key can't wake the TV.
- **Fixes**:
  - TV-off actions and the resume on return no longer silently need "Pause Kodi when the TV
    switches to another input".
  - The "off" re-checks also run with the mute setting off.
  - A TV that comes back on without saying its input no longer disables the next TV-off
    action: the input becomes "unknown" after 10 s, and a TV remote key puts Kodi's input
    back.
  - The add-on's stale pause is forgotten when new playback starts.
  - A stream that can't pause is no longer recorded as paused by the add-on.
  - "Resume when the TV switches back to Kodi" is now shown whenever a TV-off choice can pause.
    The same goes for the input-switch delay, which also delays the TV-off pause and the return
    (since 0.9.0 also with "Pause Kodi when the TV switches to another input" off).
  - A wrong "off" is also undone when the TV proves it is on before the +3 s re-check: a late
    power report, or a check that another TV message asked for. The pause step skips pausing
    once the TV is known to be on (audit).
- **Older issues fixed by the audit**:
  - Coming back during the screensaver's standby countdown no longer delays the TV wake by 2 s.
    Stopping the countdown's helper used to wait for it while it sat in a 60 s Kodi wait. Each
    helper now has its own stop signal and waits in 1 s steps, so an old one can no longer come
    back to life next to a new one. (Since 0.7.0.)
  - A cec-ctl command that fails (wake, standby, power answer, adapter set-up) is now logged
    with its exit code. Before, the log read as if it had worked. (cec-ctl exits non-zero only
    for problems like a device it can't open. An unconfigured adapter, a refused message, a
    failed logical-address claim and a message nobody received all exit 0 and aren't logged.)
  - The gaming-mode label now lists what it suspends: TV standby, pausing and stopping, and
    tune-in.

**Leaner add-on** (measured offline: the add-on is ~4.4–9 MB of Kodi's ~1.2 GB and doesn't
leak):
- **Code moves to `resources/lib/`**: `cec_power.py` and `cec_common.py`, with tiny start files
  `service_entry.py` and `script_entry.py` (service.upnext's layout). Kodi compiles only the
  start file at each start (PythonInvoker.cpp) and imports the rest from cached bytecode:
  8.99 → 4.38 MB in a fresh interpreter, mostly a start-up peak.
- **RunScript** (gaming mode, speaker wake) no longer loads the service code: ~55 → ~15 ms CPU.
- **Fix**: a bare `RunScript(service.cec.power)` or a launch from Programs used to start a
  second full service. It now opens the add-on settings, and unknown arguments only log a
  warning.
- **In-process TV power probe**: the watchdog sends cec-ctl's exact kernel message itself
  instead of starting `cec-ctl` for every check (about 3,300 processes an hour during video).
  - It uses its own blocking `/dev/cec0` handle (never the follower's O_NONBLOCK one), owned by
    the watchdog thread.
  - It reads the logical address first, then makes one `CEC_TRANSMIT` with reply 0x90 and
    flags 0.
  - `_classify_power_msg` reads the result as `_classify_power_reply` reads cec-ctl's
    printout of it. An exhaustive test (every tx × rx × reply combination against a port of
    cec-ctl's printing) proves they agree.
  - ENOTTY/EFAULT, or EINVAL three times in a row, switch to the cec-ctl probe for the session.
    Bus conditions stay "unknown", as before.
- **Screensaver countdown while the TV is known off**: no REQUEST_ACTIVE_SOURCE rounds, and no
  pointless standby when a probe found the TV off within 60 s (`SKIP_TV_OFF`).
- **Tests**: a 24 h memory soak (no leftover processes, threads or requests; flat heap).

Behaviour changes for existing features:
- Live TV now stops (and tunes in again) by default instead of pausing.
- Stop choices also stop paused video and act whatever input the TV showed.
- Pause and resume use JSON-RPC.
- A wrong "off" is undone at +3 s.
- After the add-on's own stop under the screensaver, the TV stays off.
- A Programs launch opens the settings.
- TV checks no longer start `cec-ctl`.
- A TV-remote key now also tells the add-on that Kodi's input is shown when the input is
  unknown, for example right after a Kodi restart. So the screensaver standby can fire after a
  restart once a TV-remote key was pressed. Before, it was skipped (`SUPPRESS_UNKNOWN`) until an
  input message arrived. The TV only sends its keys to the input it shows, so this is positive
  evidence.

Known limits:
- A live stream started outside the TV guide counts as video.
- After a wrong "off" verdict with no reply at the +3 s re-check, a paused video waits for the
  TV's own messages, as before.
- A remembered channel is tuned in even if the TV comes back hours later. That is intended.
- From the audit, not fixed:
  - If Kodi's own CEC Adapter was on at start (for example after a Kodi update) and you switch
    it off as the add-on asks, mute-while-TV-off stays off until Kodi restarts.
  - The "Physical address" setting is not compared with the real HDMI address. Moving the cable
    or adding a soundbar silently swaps the input logic. Check the setting after such changes.
  - Changing the Advanced-level "CEC device" setting fully applies only after a Kodi restart.
- (Fixed in 0.9.1.) Found 2026-11-26 while writing the docs, from the cec-ctl manual and
  source and the kernel source, not yet checked on the TV (older than 0.9.0): the standby check's
  `--request-active-source -n` doesn't work as meant. cec-ctl applies `-n` only to the
  messages after it, so it waits up to 1 s for the reply itself, and the kernel gives the
  first `<Active Source>` any device broadcasts in that second to cec-ctl only. So the
  answer almost never reaches the add-on, and an unprompted `<Active Source>` (a console
  switched on) is missed if it is the first in that second. See docs/how-it-works.md.

## Status: v0.8.0 — mute Kodi while the TV is off (2026-11-26)

Offline harness in `tests/` (156 checks; 35 planted bugs, each caught). Two adversarial
reviews (4 + 2 lenses, findings verified with failing tests) found 17 + 5 issues, fixed below;
on-device verification pending.

Why: Kodi's sound goes to the HiFiBerry DAC + speakers, not through the TV, so with the TV
off menu clicks and pop-up sounds still came out of the speakers. 0.7.0 only noticed the TV
being off while a video played on Kodi's input.

- **Mute while the TV is off** (`mute_on_tv_off`, default on): Kodi is muted within ~10–13 s
  of the TV going off while idle/paused, together with the pause (~2–3 s) during a video, and
  unmuted at the TV's first CEC message when it comes back.
- **Music stays audible** (`mute_keep_music`, default on): audio-only playback (library,
  AirPlay, UPnP/Music Assistant, radio) is not muted; Kodi re-mutes 10 s after it ends (at
  once if a video follows). With the TV off, music that closes the screensaver (or is
  resumed) no longer turns the TV on. Kodi closes the screensaver as soon as playback is asked
  for, often before a player exists (AirPlay and some DLNA apps send "stop" first; a plugin may
  still be resolving), so with the TV off a non-video screensaver close waits ~1 s for music,
  or until whatever is opening turns out to be music or video (at most 15 s). A plain key press
  with the TV off therefore wakes it ~1-2 s later than before. This relies on Kodi's "disable
  screensaver for audio" (default on); with it off, closing the screensaver wakes the TV as
  before. A new music item still opening (no audio/video yet) keeps the 10 s grace.
- **Only undoes its own mute**: mutes only an unmuted Kodi; if anyone unmutes while the TV is
  off — also a mute you had set yourself — that wins until the TV has been on again (also
  across a Kodi restart while the TV stays off, unless you muted again); a mute you set is
  never undone by the add-on — but note that Kodi 21 itself starts audible after a restart even
  if you had muted (its startup bug below), and the add-on doesn't bring that mute back. A
  failed unmute is retried every 10 s while the add-on still holds the mute; a toggle whose
  result can't be read back is re-checked on the next pass.
- **TV power is now tracked as its own state** (`_tv_power`, separate from `_displayed_pa`):
  - TV-on is event-driven — any <Active Source>, <Routing Change>, <Set Stream Path>, remote
    key or power report "on" from logical address 0 (never its <Give Device Power Status>
    polls, which it also sends in standby).
  - TV-off needs probing, still from the one watchdog thread: 1 s while something audible is
    at stake (500 ms first wait, 1000 ms confirm), 10 s idle, while off +3 s/+10 s re-checks
    then 30 s. Probes on request: start-up, playback start/resume or screensaver close while
    believed off, 5 s after our own standby, other TV messages while believed off.
  - Probe result is three-state (`cec-ctl -s`, parsed from the status line): on (0x00, 0x02
    "to-on"), off (0x01, 0x03, "Tx, OK … Rx, Timeout", "Not Acknowledged … Max Retries"),
    unknown (everything else — never acted on).
  - "Off" verdict = two silent probes, rejected if the TV sent anything since the first probe
    started (incl. a late power report the kernel hands to the follower), a key in the last
    3 s, our own wake in the last 8 s (TV boot, measured 1.1–5.8 s), or an input change
    meanwhile — all in one `_bus_lock` section (fixes the 2026-11-21 21:00:02 overwrite).
- **Mute primitive**: Kodi's `Mute` builtin (`executebuiltin("Mute", True)`) behind a read of
  the real state before and after. JSON-RPC `Application.SetMute` is a GUI action: during an
  AirPlay session Kodi forwards it to the phone/Mac as a DACP "mutetoggle"
  (AirTunesServer.cpp), and it keeps the volume bar on screen. Speaker wake uses the same call.
- **Restarts**: Kodi saves the mute to guisettings.xml before add-ons are told to stop
  (Application.cpp: settings save L2129, services stop L2186), so an unmute on Kodi quit can't
  work. A marker file `addon_data/service.cec.power/tv_off_muted` ("held" before muting,
  "released" when given back, plus "override" while you unmuted during a TV-off period) lets
  the next start fix it; only a "held" marker makes a muted Kodi count as the add-on's. Kodi 21 bug (PR #21938): a saved mute is restored only into the
  internal flag, so Kodi starts audible but "muted" inside and its next mute toggle only clears
  that flag. Start-up check with the marker: TV off → mute (2nd toggle if needed); TV on →
  toggle, and toggle back if that muted (ends audible, mute key works); Kodi already muted →
  adopt (TV off) or leave it to the user (TV on).
- **Stopping the add-on** (disable/update) gives a held mute back; on Kodi quit (System.OnQuit)
  it leaves it for the next start. (Corrected in 0.9.3: giving it back with a waiting built-in
  during the stop could hang Kodi for good; it is posted now.)
  Shutdown now signals every thread first and joins against one ~4 s deadline (Kodi allows 5 s); a
  watchdog pass that outlives it can no longer mute or pause.
- **Mute builtin and Python's lock**: `executebuiltin(..., True)` holds the Python GIL (shared
  by all add-ons) while Kodi's GUI thread runs it (no DelayedCallGuard in Kodi 21's binding).
  So it is used rarely, never on the CEC follower thread (a held speaker-wake key now starts
  the boost on its own thread) and not after System.OnQuit. (Since 0.9.3 it isn't used at all:
  toggles are posted and confirmed by a marker.)
- **Quitting Kodi** with the screensaver running no longer turns the TV on (0.7.0 woke it:
  Kodi closes the screensaver while it quits; System.OnQuit arrives first and is now honoured).
- **Also**: One-Touch-Play on resume also when the TV is known off (after our own standby the
  model still said "Kodi shown"); "Verbose log output" now shows its lines (Kodi drops LOGDEBUG
  unless its own debug log is on); routing logs name the old address and non-TV initiators.

Behaviour changes for existing features: transmit errors no longer pause; "to-on" counts as on;
TV-off pause ~0.5 s later (1000 ms confirm) and not within 8 s of our wake; ~1.5 % CEC bus load
when idle with mute on (1 probe/10 s).

**Correction to 0.7.0**: "Restored on Kodi exit too" (speaker wake) is not true in Kodi 21: when
Kodi itself quits, its settings are saved before the add-on is told to stop, so a boost cut short
by quitting Kodi is saved at 100 %. Not fixed (a quit inside the 3 s boost window).

Known limits: a mute you set while the add-on's mute is already active can't be seen (Kodi
sends no event when nothing changes) and is released when the TV comes back; a TV that drops
its HDMI hotplug line (mains off / unplugged) reads "unknown", so Kodi is not muted.

## Status: v0.7.0 — TV remote passthrough + speaker wake (2026-10-18)

Offline harness (stubbed Kodi/cec-ctl, 34 checks) passes; on-device verification pending.

- **TV remote → Kodi**: `<User Control Pressed>` from the TV is injected with JSON-RPC
  `Input.ButtonEvent` on keymap `R1` — the same remote buttons Kodi's own CEC adapter
  produces, so `remote.xml` applies and `userdata/keymaps/remote.xml` customises them.
  Per-group toggles (INFO, TV GUIDE, SUBTITLE, colours, numbers, channel ±, media keys);
  D-pad/OK/Back always on. Power codes are never forwarded (power stays with the TV; Kodi
  maps `power` → `ShutDown()`).
- **Speaker wake**: hold the configured colour key ≥1 s (default Red; a tap still does
  that key's normal action, ~0.7 s later), or `RunScript(service.cec.power, speakers=wake)`,
  or JSON-RPC `JSONRPC.NotifyAll` sender `service.cec.power` message `speakers_wake` →
  Kodi volume 100% (unmuted) for N s (default 3), then the old volume — unless it was
  changed during the boost — and the old mute state. Restored when the add-on stops (but see
  the 0.8.0 correction: not when Kodi itself quits mid-boost).
- **Answers the TV**: `<Report Power Status: on>` to `<Give Device Power Status>`, and
  `<Active Source>` when the TV routes to Kodi (`<Set Stream Path>` / `<Routing Change>`).
  Without these the TV does not forward its remote keys (verified, see quirks 7-8).
- **Exclusive follower** (`CEC_MODE_EXCL_FOLLOWER`, non-passthrough) with conflict
  detection: on `EBUSY` (libCEC holds the bus) it logs an error, shows one notification,
  falls back to the old non-exclusive mode and does **not** run `cec-ctl --playback`
  (ends the LA-config tug-of-war with libCEC).
- **Fix: false "TV off" pause while a remote key is held** (key repeats delayed the TV's
  power-status reply past the 500 ms timeout). A TV key within the last 3 s now counts as
  "TV is on".

## Status: v0.6.9 — all features implemented and verified on-device (2026-06-09)

Working & confirmed live:
- **TV standby after screensaver delay** — only when Kodi is the confirmed displayed input.
- **Suppress standby when on another input** (`SUPPRESS_OTHER_ACTIVE`) — won't power off the
  TV while gaming on the console.
- **Pause Kodi when the TV switches away** from Kodi's input; **resume on return**.
- **Press play → pull the TV back to Kodi** (One-Touch-Play on `onPlayBackResumed`).
- **Pause when the TV is turned off** (~2s); resume when turned back on.
- Source menu does **not** cause a spurious pause.
- Gaming-mode override (`RunScript(service.cec.power, gaming=on|off|toggle)`) suppresses
  standby and auto-pause.

## Architecture (why it's built this way)

- **Root cause of the original breakage:** the add-on spawned `cec-ctl -d /dev/cec0
  --monitor` to read the bus, but Kodi runs unprivileged (`CapEff: 0`) and CEC *monitor*
  mode needs `CAP_NET_ADMIN` → the subprocess died instantly (zombies), the active source
  was forever unknown, and every standby decision logged `SUPPRESS_UNKNOWN`.
- **Fix:** an in-process pure-Python **CEC follower** on `/dev/cec0` via the kernel ioctl
  API (`CEC_S_MODE` = `CEC_MODE_INITIATOR|FOLLOWER` = `0x11`, then `select`/`CEC_RECEIVE`).
  Follower mode needs **no caps**, no subprocess, no zombies. ioctl numbers/struct offsets
  for this kernel are in the source header comments. `setcap` on `cec-ctl` was rejected
  (wiped by `v4l-utils` upgrades; broad cap on a world-executable binary).
- **Transmits** still use `cec-ctl` one-shots, but **without `--playback`** — the adapter is
  configured once at follower start (`_configure_adapter`). Re-running `--playback` on every
  transmit reconfigured the logical address and, when two calls overlapped (standby fire vs.
  active-source probe), the thrash dropped the transmit.
- Delayed standby uses an abort-aware `waitForAbort` worker (not `threading.Timer`); a
  supervised follower loop restarts on error; `cec-ctl` one-shots are reaped.

## Hard-won Philips TV (vendor 0x00903e) CEC quirks — read before changing power logic

1. **Ignores a *directed* `<Standby>`** (`--to 0`); honors only **broadcast** "System
   Standby" (`--to 15`). Controlled by the `standby_broadcast` advanced setting (default on).
   Note: broadcast standby powers off *all* CEC devices, so the `SUPPRESS_OTHER_ACTIVE`
   guard is what protects the console. *Update 2026-11-28:* on 2026-11-27 18:32:53 a systemd
   hook's directed standby (`cec-ctl --playback --standby --to 0`) did turn the TV off (it sent
   its own `<Standby>` 3.5 s later). This quirk dates from 0.6.1, before 0.6.4 found that
   `--playback` on every transmit dropped transmits; it may be outdated. The default stays
   broadcast until it is re-tested from the add-on.
2. **Sent no `<Standby>` when powered off** (recorded at 0.6.4) — it just went CEC-quiet. (We removed the
   `OP_STANDBY`→pause handler; a `<Standby>` we *do* receive is the console dropping its
   active-source claim and must NOT pause Kodi.) *Update 2026-11-26:* that day's logs show the
   TV (logical address 0) sending `<Standby>` before each of the add-on's 8 "off" verdicts,
   0.9–2.3 s earlier. The add-on only brings a power check forward on it, so its behaviour
   doesn't depend on it.
3. **Keeps polling the Pi (`GIVE_DEVICE_POWER_STATUS`) even in standby**, so "TV is sending
   traffic" is NOT a usable "on" signal — must query explicitly.
4. **ACKs CEC messages even when off** (CEC chip stays powered to receive wake), so ACK/NACK
   does NOT distinguish on from off.
5. **Reports power-status `on` whenever its panel is on — including while its source menu is
   open** — and gives **no power-status reply only when actually off**. This is THE reliable
   on/off signal. So: while a video plays and Kodi is the displayed input, probe
   `give-device-power-status` (with `--timeout 500`); a single no-reply (confirmed by an
   immediate second probe to reject a bus glitch) ⇒ off ⇒ pause. The source menu can't trip
   it because the menu still reports `on`.
6. On power-on it broadcasts `SET_STREAM_PATH`/`ROUTING_CHANGE → 1.0.0.0` (reliable
   resume-on-return signal). Measured 2026-11 (kodi.log): after the add-on's `<Image View On>`
   it first sends `<Active Source> 0.0.0.0` 1.1–1.3 s later, then `<Routing Change>` to Kodi
   0.4–0.7 s after that — or only a `<Routing Change>` 3.6–5.8 s later when it was last on its
   own source; powered on with its remote it sends `<Routing Change>` + `<Set Stream Path>`
   without the Active Source. While booting it doesn't answer power queries (the false TV-off
   pause of 2026-11-21 21:00:02). It also sends `<Active Source> 0.0.0.0` when you switch to its
   own apps/home screen. It keeps HDMI hotplug high in standby (the adapter stays configured).

### Remote-control findings (Philips 40PFS6009/12, Titan OS, captured 2026-10-18)

7. **Forwards remote keys only to a device that answers it.** With the add-on as a mute
   follower (≤0.6.9) the TV sent no keys. It did as soon as the Pi announced
   `<Active Source>` on routing and replied `<Report Power Status: on>`; the TV then also
   queried deck status (left unanswered — keys still flow), OSD name, CEC version and
   vendor ID (kernel-answered). It never sent `<Menu Request>` and Feature-Aborts
   `<Menu Status>`.
8. **Forwarded** (CEC UI code): Up/Down/Left/Right/OK `01/02/03/04/00`, Back `0D`,
   INFO `35`, TV GUIDE `53`, SUBTITLE `51` (**only** with the CEC 2.0 + RC-profile config,
   not with libCEC's 1.4 config), Red/Green/Yellow/Blue `72/73/74/71`, digits `20-29`
   (after 123 switches the remote to number mode), CH+/CH− as **Forward/Backward
   `4B/4C`**, and in ⏸▶ mode the colour keys send play `44`, pause `46`, rewind `48`,
   fast-forward `49`. When switching to Kodi's input it sends `power-on 6D` (ignore).
9. **Never forwarded** (TV keeps them): Power, Volume ±, Mute (also held), gear (quick
   settings), OPTIONS (opens a TV menu), Home, Source, Search, Ambilight, TV/EXIT, app
   buttons, the ≡ on the channel rocker. Volume/mute were checked under both libCEC's and
   the add-on's config. (Philips only sends volume to an Audio System, LA 5; vc4 has a
   single logical address, and faking a receiver would mute the TV speakers.)
10. **Key repeat**: each press is a press+release pair ~80 ms apart; a held key repeats as
    pairs — first ~0.55 s after the press, then every ~0.18 s. No stuck-key bug (libCEC's
    Philips handler works around older Philips TVs that repeat presses without releases).
11. Holding a key floods the bus, delaying the TV's power-status replies to ~0.7 s.
12. A reply that arrives after cec-ctl stopped waiting is not lost: the kernel hands it to the
    exclusive follower, which (since 0.8.0) counts it as "TV on".

### Stack findings (2026-10-18)

- **With Kodi's CEC Adapter enabled, the add-on is deaf**: libCEC opens `/dev/cec0` as
  `CEC_MODE_EXCL_FOLLOWER_PASSTHRU`, and the kernel then queues bus messages only to the
  exclusive follower (`cec-adap.c`), so a non-exclusive follower receives nothing
  (debugfs `/sys/kernel/debug/cec/cec0/status`: `has CEC follower (in passthrough mode)`).
  Symptoms: no `bus:` lines in the log, standby always `SUPPRESS_UNKNOWN`.
- `cec-ctl --playback` sets `CEC_LOG_ADDRS_FL_ALLOW_RC_PASSTHRU` by default: the kernel then
  turns CEC keys into keyboard events on `/dev/input/eventN` ("vc4-hdmi-0"), which Kodi
  reads (Kodi `EVIOCGRAB`s every input device, so no other reader sees them). With libCEC
  also active this can deliver keys twice; 0.7.0 configures with `--no-rc-passthrough`.

## Tunable knobs (resources/lib/cec_power.py module constants)

- TV-off pause responsiveness: `_TV_WATCH_TICK_S` (1s) + `_TV_REPLY_TIMEOUT_MS` (500ms) +
  immediate re-probe ⇒ ~2s. To cut probe chatter at the cost of speed, raise the tick.
  (This is the chattiest path: ~1 power query/sec while a video actively plays on Kodi;
  nothing when paused/idle/stopped/on another input.)
- Mute while the TV is off (0.8.0): `_TV_IDLE_PROBE_S` (10 s, idle with mute on — the mute
  latency; ~1.5 % of the CEC bus), `_TV_OFF_PROBE_S` (30 s safety net while off; TV-on is
  event-driven), `_TV_OFF_RECHECK_S` (3, 10 s after an "off" verdict), `_TV_CONFIRM_TIMEOUT_MS`
  (1000 ms: confirm probe and slow-path probes), `_TV_WAKE_GRACE_S` (8 s no "off" after our
  wake), `_MUSIC_SETTLE_S` (10 s re-mute after music ends), `_SHUTDOWN_BUDGET_S` (4 s).
- TV-off action (0.9.0): `_TV_OFF_RECHECK_S` (3, 10 s: the re-checks that undo a wrong "off"
  at +3 s and stop at stage 2), `_STAGE2_WINDOW_S` (15 s after a real change to "off"),
  `_OWN_STOP_TOKEN_S` (30 s: a screensaver close caused by our stop), `_LEFTOVER_OFF_S` (10 s
  of TV on without an input message -> input unknown), `_OFF_FRESH_S` (60 s: skip the
  countdown's standby when a probe found the TV off this recently).
- Taking the CEC device (0.9.1): `_CLAIM_RETRY_S` (5 s: retry a busy device before the shared-mode
  fallback; Kodi's own stop window), `_CLAIM_RETRY_STEP_S` (0.5 s).
- Start-up switch (0.9.2): `_STARTUP_SWITCH_SETTLE_S` (10 s before the first check),
  `_STARTUP_SWITCH_STEP_S` (10 s between the three checks; the last at 30 s),
  `_KODI_START_MAX_AGE_S` (180 s: an older Kodi process means the add-on, not Kodi, started).
- Add-on restart hand-over (0.9.3): `_HANDOVER_MAX_GAP_S` (5 s in all without anyone listening
  to the bus; measured gaps 0.3-0.6 s).
- Posted mute toggles (0.9.3): `_BUILTIN_SYNC_S` (2 s waiting for Kodi to run one),
  `_BUILTIN_SYNC_STEP_S` (0.02 s polling), `_MUTE_POST_LOST_S` (30 s before a fresh marker is
  posted behind a missing one).
- Tune-in check (0.9.4): `_RETUNE_START_S` (15 s for a channel tuned in again to start).
- Standby delay: addon setting `standby_delay_minutes` (was set to 1 for testing).
- `standby_on_unknown_state` (default off) = fire standby even when the displayed source is
  unknown (the user chose the strict/positively-confirmed policy).

## Version history

- **0.5.0** — original; broken (dead `--monitor`, see Architecture).
- **0.6.0** — Python CEC follower reader; positive-evidence standby decision (separated
  self-claim from bus observation; monotonic baseline); pause/resume on input switch;
  `waitForAbort` standby worker; zombie reaping; new pause settings.
- **0.6.1** — `standby_broadcast` setting (directed standby ignored by this TV).
- **0.6.2** — resume → switch TV to Kodi (`CECPlayer(xbmc.Player).onPlayBackResumed`).
- **0.6.3** — pause-on-TV-off (first attempt; silence watchdog) + settings.
- **0.6.4** — dropped `--playback` from transmits (fixed standby + active-source switching);
  removed counterproductive `OP_STANDBY`→pause.
- **0.6.5–0.6.6** — iterations on TV-off detection (ACK-based was wrong: TV ACKs in standby).
- **0.6.7–0.6.8** — power-status-value detection (`on` vs no-reply); 24s → 12s.
- **0.6.9** — ~2s TV-off detection via `--timeout 500` + immediate confirm; menu proven safe.
- **0.7.0** — TV remote passthrough (`Input.ButtonEvent` R1) with per-group toggles;
  speaker wake (hold colour key / RunScript / NotifyAll); replies to the TV (power status,
  active source on routing); exclusive follower + libCEC conflict detection; adapter config
  `--osd-name Kodi --no-rc-passthrough` + CEC 2.0 RC-profile flags; no false TV-off pause
  while a key is held.
- **0.8.0** — mute Kodi while the TV is off (music optional, never undoes the user's mute);
  TV power as its own event-driven state; three-state power probe; guarded "off" verdict
  (no false off while booting / when the TV talked meanwhile); Mute builtin with read-verify
  instead of JSON-RPC SetMute (AirPlay DACP); restart marker + Kodi 21 startup-mute fix;
  mute given back on add-on stop; shutdown within Kodi's 5 s; offline test harness `tests/`.
- **0.9.0** — pause or stop on TV-off, separately for videos and live TV (stop and tune in
  again by default for live TV); two stages (pause, then stop after a second check); wrong-off
  undo; screensaver token; code in `resources/lib/` with tiny start files (bytecode cached;
  no second service from RunScript); in-process TV power probe (no cec-ctl per check);
  countdown skips its bus queries while the TV is known off; 24 h memory soak test.
- **0.9.1** — the standby check's question no longer waits in cec-ctl (`-n` before the
  message), so its answer reaches the add-on; a busy CEC device is retried for 5 s before the shared-mode fallback.
- **0.9.2** — at a real Kodi start, a TV that is on is switched to Kodi (`<Active Source>`, never a
  wake) so the input is known for the first standby.
- **0.9.3** — an add-on restart in a running Kodi hands the input and a waiting standby countdown
  to the new copy (5 s limit); Kodi 21's mute workaround runs once per Kodi run; mute toggles
  are posted and confirmed by a marker, never run with "wait" (fixes a Kodi hang when the add-on
  stopped while holding the mute, there since 0.8.0).
- **0.9.4** — a channel tuned in again that doesn't start playing within 15 s is logged.

## Open / pending items (as of v0.6.9, 2026-06-09 — session closed here)

Nothing blocking; everything implemented works and was verified live. Outstanding:

**Config**
- `standby_delay_minutes` was left at 1 during testing; **user restoring it to 10 min at
  session close (2026-06-09)** — no longer an action item.

**Not verified — needs real-world use**
- Multi-day **stability soak**: follower supervisor, `waitForAbort` standby worker, and the
  power-probe watchdog looked clean (no zombies), but only exercised within one session.
- **Cold-start standby**: the first screensaver after a Kodi reboot (before the TV has
  broadcast a route to Kodi) logs `SUPPRESS_UNKNOWN` and does NOT power off — by design
  (strict/positively-confirmed policy). Flip `standby_on_unknown_state` on if undesired.
- **Broadcast-standby blast radius**: standby is broadcast (`--to 15`) → powers off ALL CEC
  devices. Safe today via `SUPPRESS_OTHER_ACTIVE`, but revisit if an AVR/soundbar is added
  that should stay on. Only tested with one console + the TV.
- Audio-only playback on another input (we gate on `isPlayingVideo`, so music shouldn't be
  paused) and multi-console setups — not explicitly tested.

**Optional polish (deliberately skipped)**
- TV-off probe cadence is ~1 query/sec while a video plays (chattiest path, for ~2s
  responsiveness). Raise `_TV_WATCH_TICK_S` to quieten it, or port transmits + the power
  probe to the `CEC_TRANSMIT` ioctl (`0xC0386105`) on the follower fd to drop the `cec-ctl`
  subprocesses entirely (also fixes the chattiness).
- Optional One-Touch-Play at add-on startup — omitted to avoid hijacking the input on boot.
- Cosmetic: unused `OP_STANDBY` constant still defined in `service.py`.
- Mirror the "Kodi unprivileged → CEC_MODE_FOLLOWER, no caps" finding into the simple-memory
  MCP for cross-project reach (not done this session).
