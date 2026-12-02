# Troubleshooting

## Reading the log

The add-on writes to Kodi's log, `~/.kodi/temp/kodi.log`. The previous Kodi run's log is
`kodi.old.log`. Every line from the add-on contains `[service.cec.power]`:

```sh
grep 'service.cec.power' ~/.kodi/temp/kodi.log
```

For more detail, turn on **Verbose log output** (add-on settings → Advanced). The extra lines
appear without Kodi's own debug logging. Examples:
- `remote: TV key -> <button>` for every key passed on to Kodi;
- `TV power probe (…): on/off/unknown` for every power check.

How the add-on decides is explained in [how-it-works.md](how-it-works.md).

**A note on `cec-ctl failed (exit N)` lines.** The add-on sends most CEC messages by starting
`cec-ctl`, and reports a failure only when `cec-ctl` exits with an error. That mainly happens
when `cec-ctl` can't open the device. `cec-ctl` still ends with success in these cases, so none
of them is reported:
- the adapter isn't set up, so nothing is sent;
- the kernel refuses the message;
- no device receives it.

A failure line can also take up to a minute to appear.

## Kodi says "Kodi's CEC Adapter is on"

The full notification text is "Kodi's CEC Adapter is on. Switch it off: Settings > System >
Input > Peripherals (both entries)". The log shows:

```
/dev/cec0 is busy -> retrying for up to 5 s (a previous copy of this add-on may still be stopping)
another CEC stack (Kodi's CEC Adapter?) holds /dev/cec0: TV remote, input tracking and smart standby are OFF …
CEC follower started on /dev/cec0 (mode=0x11)
```

The add-on first retries for 5 seconds, so the notification comes about 5 seconds after the
add-on starts. Kodi's built-in CEC support holds the CEC device, so the add-on
receives nothing from the bus.
To fix it:
1. Open Settings → System → Input → Peripherals. It is shown at Kodi's Standard settings level
   or higher.
2. Set "Enabled" to off in **every** "CEC Adapter" entry. A Pi 5 has two.
3. Restart Kodi.

A good start logs `mode=0x21`. If `mode=0x11` and the notification appear although Kodi's CEC
Adapter is off, something else kept the device, for example a previous copy of this add-on that didn't stop: restart
Kodi.

## The TV remote does nothing in Kodi

1. **Rule out the CEC Adapter.** Make sure the log shows `mode=0x21`, not `mode=0x11` (see the
   section above).
2. **Check the settings.** "Control Kodi with the TV remote" must be on, and so must the
   button's group in the TV remote settings.
3. **Check the TV.** HDMI-CEC must be on in the TV's own settings, and the TV must be showing
   Kodi's input: TVs only forward keys to the input they show.
4. **Watch what arrives.** Turn on Verbose log output and press a key:
   - `remote: TV key -> <button>`: the key arrived and was passed to Kodi. What it does now is
     up to Kodi's remote keymap (`userdata/keymaps/remote.xml` to customise).
   - `remote: unmapped TV key 0x.. ignored`: the TV sends a code the add-on doesn't map.
   - `remote: Input.ButtonEvent '<button>' failed: …`: Kodi rejected the button.
   - Nothing at all: the TV isn't sending keys to Kodi. The other possibility is that the key's
     group is switched off; the add-on logs nothing for those keys, or for power keys.

## The TV doesn't go to standby when the screensaver runs

Look for these lines after the screensaver started:

| Log line | Meaning | What to do |
|---|---|---|
| no `screensaver activated` line | Kodi's screensaver didn't start. | Check Kodi's Settings → Interface → Screensaver. |
| `screensaver activated; TV standby disabled in settings` | "Send TV to standby when screensaver activates" is off. | Turn it on. |
| `standby decision: SUPPRESS_UNKNOWN …` | The add-on didn't know which input the TV shows. This can happen after Kodi starts, until a device announces the input, a TV-remote key is pressed, or the start-up switch switches the TV to Kodi (see the `start-up switch:` lines). After an add-on restart it also happens when the old copy had no input to hand over, or the hand-over wasn't used (see the `… not used` lines). | Press any key on the TV remote, or switch inputs once, so the add-on learns the input. Or turn on "Send standby even when active source is unknown". |
| `standby decision: SUPPRESS_OTHER_ACTIVE (displayed source is X, not us Y)` | The add-on had input X recorded, not Kodi's input Y. `X = off` means it had recorded the TV as off. | If the TV really showed Kodi, the "Physical address" setting (Y) doesn't match Kodi's real address. Compare it with the `CEC adapter physical address = …` line at start. |
| `standby decision: SUPPRESS_GAMING …` | Gaming mode is on. | Turn it off. |
| `standby decision: SKIP_TV_OFF …` | A check found the TV already off. | Nothing: no standby was needed. |
| `standby decision: FIRE …`, or `screensaver still active after N min -> TV standby`, but the TV stays on | The add-on started `cec-ctl` to send the standby. | A later `… -> TV standby: cec-ctl failed (exit N)` line means `cec-ctl` failed, for example because it couldn't open the device. Without one, the message may still not have reached the TV (see the note at the top). Try switching "Use broadcast for TV standby". |

## The TV turned off, but Kodi kept playing (or wasn't muted)

- **Did the add-on notice?** Look for `TV power: on -> off (no power-status reply)`. If it never
  appears, the TV probably keeps answering "on" in standby, and the add-on can't see it go off.
  With Verbose log output on, `TV power probe (…): on` lines while the TV is off confirm it.
- **Was the verdict rejected?** `no power-status reply, but <reason> -> not treating the TV as
  off` means one of the checks in the "off" verdict stopped it. This is normal right after the
  add-on woke the TV, or while TV-remote keys are being pressed.
- **Are the checks failing?** `TV power probes inconclusive 5 times in a row -> probing every
  10s` means the checks get no usable result. Usually the adapter isn't set up, or the HDMI link
  is down.
- **Do the settings allow it?** The choice for that kind of playback must not be "Keep playing",
  and gaming mode must be off. Music is never paused or stopped.
- **Did the playback start later?** Playback started more than 15 seconds after the add-on
  noticed the TV was off is never stopped, and is often left playing (see
  [settings.md](settings.md#what-happens-step-by-step), step 4).
- **Can the stream pause?** `TV off, but … can't be paused -> stopping it if the TV is still off
  in a few seconds` is expected for streams that can't pause. A few seconds later, if the TV is
  still off, they are stopped: `TV still off -> stopped …`. That only happens within 15 seconds
  of the TV going off: a stream that started later keeps playing, even though the line says it
  will be stopped.
- **Was it the mute?** It needs `mode=0x21`. If you unmuted Kodi while the TV was off, the log
  says `Kodi was unmuted while the TV is off -> leaving the sound alone until the TV has been on
  again`, and the add-on respects that.

## The TV turns on by itself

| Log line | Cause | Setting |
|---|---|---|
| `screensaver dismissed -> TV wake` | The screensaver closed. | "Wake TV when screensaver is dismissed" |
| `screensaver dismissed (<reason>) -> TV wake` | The screensaver closed with the TV off, and what started wasn't music. | Same, plus the music rules below |
| `playback resumed -> wake/select TV` | Playback was resumed while the TV wasn't known to show Kodi. | "Switch TV back to Kodi when playback resumes" |

**Music turns the TV on.** Music leaves the TV off only when all of these hold:
- "Mute Kodi while the TV is off" is on;
- "Keep music playing out loud while the TV is off" is on;
- the add-on runs with `mode=0x21`.

For music that closes the screensaver, Kodi's "Disable screensaver when playing audio"
(Settings → Interface → Screensaver) must be on too.

The working cases log one of these:
- `screensaver closed by music while the TV is off -> leaving the TV off`
- `it is music -> leaving the TV off`
- `music resumed while the TV is off -> leaving the TV off`

A `reading screensaver.disableforaudio failed` warning means the add-on couldn't read Kodi's
setting, so it treats that setting as off.

## The TV stays off when I come back

- `screensaver closed by our own stop while the TV is off -> leaving the TV off`: the add-on
  stopped playback under the screensaver, and Kodi closed the screensaver because of that stop.
  This is intended. Until Kodi's screensaver starts again, turn the TV on with its own remote.
- `screensaver dismissed; TV wake disabled in settings`: "Wake TV when screensaver is
  dismissed" is off.

## A live channel isn't tuned in again

1. **Stopping.** It should log
   `TV still off -> stopped live TV channel N; it tunes in again when the TV is back on Kodi`.
   Without the part after the semicolon, the channel wasn't remembered.
2. **Coming back.** When the TV shows Kodi's input again, one of these appears:
   - `TV back on Kodi -> tuning in live TV channel N again`: it worked.
   - `TV back on Kodi, but something else plays or is starting -> not tuning in channel N`.
   - `not tuning in channel N again (gaming mode or stopping)`.
   - `tuning in channel N again failed: …`: Kodi refused, for example because the channel is
     gone.
3. **Starting.** `tune-in of live TV channel N didn't start within 15 s (Kodi isn't playing it;
   the channel's add-on or stream may have failed)`: Kodi accepted the channel, but no playback
   started. This can happen with a TV (PVR) channel whose stream comes from another add-on, for
   example when that add-on's script is stuck or its stream server doesn't answer. Look for that add-on's lines
   around the same time in Kodi's log. The add-on doesn't try again.

**If none of the step-2 lines appears:**
- **The add-on hasn't seen the TV show Kodi's input yet.** The TV may have come back on another
  input, or without announcing its input. A key on the TV remote tells the add-on that Kodi's
  input is showing.
- **Or the channel was forgotten:**
  - other playback started;
  - the "Live TV channels" choice was changed to "Keep playing" or "Stop";
  - Kodi or the add-on restarted.

**Which choices remember a channel.** The "Live TV channels" choice must be "Stop, and tune in
again when the TV is back on Kodi", or "Pause" for a channel that can't be paused. A stream
played by a video add-on, rather than one of Kodi's TV (PVR) channels, counts as a video, and
videos are never tuned in again.

## Playback paused although the TV is on

- **An input announcement.** `input switched to X -> pause Kodi playback` means the TV, or
  another device, announced input X. The `bus:` line just before it names the message. For an
  `<Active Source>` from a device other than the TV, it also gives that device's logical address
  (`ACTIVE_SOURCE (LA n)`). The tested TV announces its own apps or home screen as `0.0.0.0`.
- **A wrong "off" reading.** The add-on logs `TV is off while Kodi plays … -> <choice>`, with
  the choice's name: `pause`, `stop` or `stop + tune in again`. Soon after, it logs
  `the TV answered right after an "off" reading -> it never went off, back to …`. The add-on
  puts the previous input back. If that was Kodi's input, it resumes playback, when "Resume when
  the TV switches back to Kodi" is on.

## Kodi starts muted, or the mute behaves oddly after a restart

If the marker file existed when the add-on started, it logs what it did in lines containing
`startup:`. The marker file is
`~/.kodi/userdata/addon_data/service.cec.power/tv_off_muted`. Kodi 21 can start "muted" inside
while still playing sound; the add-on works around this at start, once per Kodi run. After an
add-on restart in a running Kodi it skips that workaround: where it would log `cleared …`, it logs
`startup: add-on restarted while Kodi runs -> nothing to clear`. With the TV off, the old copy
gives its mute back right after it stops and the new copy mutes again a few seconds later. The
details are in [CHANGELOG.md](../CHANGELOG.md) under 0.8.0 and 0.9.3.

## Kodi froze when the add-on was turned off or updated

Fixed in 0.9.3. Before it, Kodi could hang for good when the add-on was stopped (turned off,
updated, reinstalled):
- while it held the mute, that is with the TV off;
- or during a speaker wake started while Kodi was muted.

Kodi's log then ends with `CPythonInvoker(…service_entry.py): script didn't stop in 5 seconds -
let's kill it` (`…service.py` in 0.8.0). Restart Kodi to recover, and update the add-on.

## Other messages

| Log line | Meaning |
|---|---|
| `TV power probe: cannot open /dev/cec0: …` | Kodi's user can't open the CEC device. Check its permissions (on the tested system: the `video` group). |
| `in-process TV power probe failed (…) -> using cec-ctl from now on` | The kernel rejected the in-process power check. The add-on falls back to `cec-ctl` for this session. Please report it with the log. |
| `<label>: cec-ctl failed (exit N)` | `cec-ctl` failed, for example because it couldn't open the device. The label names what it was sending: a wake, standby, input switch, power answer or active-source question. A message that couldn't be sent, or that nobody received, is not reported (see the note at the top). |
| `adapter configure (cec-ctl --playback) failed: …` | `cec-ctl` couldn't be started or timed out. Check that `/usr/bin/cec-ctl` exists. |
| `adapter configure (cec-ctl --playback) failed (exit N)` | `cec-ctl` ran but couldn't use the device. Check the "CEC device path" setting and the device's permissions. |
| `WARNING: /dev/cec0 reports physical address f.f.f.f (unconfigured); CEC reception will NOT work on this device` | The adapter has no HDMI address. Usually nothing is connected to that HDMI port, or the TV's HDMI connection is down. |
| `CEC follower error: …` | Opening or reading the CEC device failed. The message says why, for example a wrong "CEC device path" or missing permissions. The add-on retries after 1 s, doubling the wait up to 30 s. |
| `script: unknown arguments …` | A `RunScript` call had no argument the add-on knows. Nothing was changed. |
| `probe: no fresh observation within 2.0s` | No input announcement arrived within 2 seconds of the active-source question. This is normal while Kodi itself is showing: nobody answers for Kodi. |
| `probe: fresh observation phys-addr=X dt=Nms` | After the active-source question, the add-on recorded input X, N ms after asking: usually the answer of the device on screen, but any input message in that window counts. |
| `bus: ACTIVE_SOURCE … ignored: it answers the active-source question asked before Kodi took the input` | An `<Active Source>` (from any device, the TV included) arrived within 2 seconds of an active-source question that was asked before the add-on last switched the TV to Kodi. It is treated as an out-of-date answer and doesn't change the recorded input. A real switch announced in that window is missed until the next input message. |
| `<device> is busy -> retrying for up to 5 s (…)` | The CEC device was busy when the add-on opened it (at start, or after a read error). The add-on tries again every half second for up to 5 seconds. This can happen for a moment after an add-on update. If it ends in `mode=0x11`, see [Kodi says "Kodi's CEC Adapter is on"](#kodi-says-kodis-cec-adapter-is-on). |
| `<device> is free again after N.N s -> exclusive follower` | The device came free during that wait; the add-on is in sole charge of it. |
| `start-up switch: TV is on, input unknown -> switching it to Kodi (active source)` | At one of its checks (about 10, 20 and 30 s after the add-on started), the TV was on and its input unknown, so the add-on switched it to Kodi. |
| `start-up switch: TV is off -> leaving it off` | One of its checks, 10 s or more after the add-on started, found the TV off; nothing was sent. The tested TV announces its input when it is turned on. |
| `start-up switch: not needed, the TV shows X` | The add-on already knew input X: a device (the TV or another, such as a console) announced it, a TV-remote key showed Kodi, or the add-on itself switched the TV to Kodi. Nothing was sent. |
| `start-up switch: skipped (…)` | Gaming mode, the setting switched off, or another CEC stack holding the device. |
| `start-up switch: not a Kodi start (add-on restarted) -> skipped` | The add-on was updated or reinstalled while Kodi kept running, or installed or enabled after Kodi had been running for more than 3 minutes. The switch only runs when Kodi itself starts. |
| `start-up switch: no fresh "on" answer in 30 s -> giving up` | None of its checks got a usable "on" or "off": they had no result, didn't run (CEC adapter not ready, or the TV had just sent a message), or the bus reader was restarting at the last one. A check with no answer counts as off (see the line above). |
| `handed over to the next start of this add-on: …` | The add-on stopped while Kodi kept running (an update, a reinstall, or turning it off and on) and left the input it knew, and a waiting standby countdown, for its next start. |
| `input handed over by the previous copy of this add-on: X (nothing listened for N.N s)` | After an add-on restart, the new copy took over input X from the old one. |
| `screensaver countdown handed over: TV standby in N s` | After an add-on restart, the screensaver countdown goes on with the time it had left. |
| `… from the previous copy of this add-on not used: nothing listened for N.N s (limit 5 s)` | Too long without anyone listening to the TV, for example because the add-on was turned off for a while, or quick restarts added up. The input is unknown again, and the start-up switch doesn't run; a key on the TV remote fixes that. A countdown that was handed over is dropped: no standby until the screensaver starts again. |
| `… from the previous copy of this add-on not used: another CEC stack holds the device` | See "Kodi says Kodi's CEC Adapter is on". |
| `… from the previous copy of this add-on not used: the CEC adapter isn't set up (see the lines above)` | The new copy couldn't set up the CEC adapter or the device has no physical address, so it can't hear the TV and doesn't trust the old copy's input. The lines before it say why. |
| `add-on stopping -> Kodi unmutes once the add-on has stopped` | The add-on was stopped while it held the mute. Kodi runs the unmute right after the stop (when Kodi itself quits, the next start clears the mute instead). |
| `a posted mute toggle hasn't run in Kodi for 30 s -> checking that Kodi runs posted commands` | Kodi didn't run a mute toggle within 30 seconds: its main thread is stuck or very busy. The add-on posts a fresh marker every 30 seconds until Kodi runs one. |
| `Kodi runs posted commands again -> reading the mute afresh` | Kodi ran that fresh marker, so nothing the add-on posted is still waiting; it reads the mute again and goes on. |
| `add-on stopping during the start-up mute fix -> the next start checks the mute` | The add-on was stopped while Kodi still had to run the first toggle of the Kodi 21 mute workaround. The marker says `held`, and the next start repairs the mute if needed. |
