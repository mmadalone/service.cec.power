# CEC Power Hooks (`service.cec.power`)

A Kodi service add-on that handles HDMI-CEC on a Raspberry Pi 5 by itself, in place of Kodi's
built-in CEC support:
- It lets the TV remote control Kodi.
- It puts the TV in standby after the screensaver has run for a while (by default only when the
  TV is showing Kodi), and wakes the TV when you come back.
- It pauses when you switch the TV to another input, and pauses or stops videos and live TV when
  you turn the TV off.
- It can also mute Kodi while the TV is off (on by default). That is meant for setups where
  Kodi's sound goes to separate speakers rather than through the TV.

Version 0.9.3 · License: GPL-2.0-or-later · [Changelog and engineering notes](CHANGELOG.md)

> **Tested on one setup only:**
> - Raspberry Pi 5 with Raspberry Pi OS (Debian 13 "trixie")
> - Kodi 21.3 Omega and v4l-utils 1.30.1
> - one TV, a Philips 40PFS6009/12
>
> HDMI-CEC behaviour differs between TV brands and models. Read
> [What your TV has to do](#what-your-tv-has-to-do) before you rely on it.

## What it does

- **TV remote controls Kodi.** The arrow keys, OK and Back on the TV remote work in Kodi.
  - INFO, TV GUIDE, SUBTITLE, the colour buttons, the number buttons, channel +/−, and
    play / pause / rewind / fast-forward work too. Each of these groups can be switched off on
    its own.
  - The power button is never passed to Kodi.
- **TV standby after the screensaver.** When Kodi's screensaver has been on for a set time
  (5 minutes by default), the TV is put in standby. By default this only happens when the add-on
  knows the TV is showing Kodi, so a TV showing a game console on another input stays on.
- **Wake when you come back.** Closing the screensaver turns the TV on and switches it to Kodi.
- **Pause when you switch inputs.** Switching the TV to another input pauses the video, and
  switching back resumes it.
- **Resume brings the TV back.** If you resume paused playback in Kodi (for example from a phone
  app) while the TV shows another input or is off, the TV turns on and switches to Kodi. One
  exception: music resumed while the TV is off leaves it off when music is kept audible (the
  default).
- **When the TV is turned off** (new in 0.9.0): separate choices for videos and for live TV
  channels: keep playing, pause, or stop. Live TV also has "stop, and tune in again when the TV
  is back on Kodi", its default. Videos pause by default. Music is never paused or stopped.
- **Mute while the TV is off.** Kodi is muted while the TV is off (menu sounds, pop-ups, videos)
  and unmuted when the TV comes back. Music can stay audible. The add-on only undoes its own
  mute:
  - a mute you set stays;
  - an unmute you make while the TV is off holds until the TV has been on again.

  There is one exception, listed under [Known limits](#known-limits).
- **Speaker wake.** Hold a colour button (red by default) for a second, or trigger it from a
  script: Kodi's volume goes to 100 % for a few seconds (3 by default), then back. This wakes
  speakers that go to sleep on silence.
- **Gaming mode.** A switch that suspends TV standby, pausing, stopping, tuning in again and the
  start-up switch, for example while you play on a console. It can be toggled with `RunScript`.

When Kodi starts, if the TV is already on and the add-on doesn't know which input it shows, the
add-on switches the TV to Kodi (setting "Switch the TV to Kodi if it is on", on by default; not
in gaming mode). It never turns the TV on at start, and doesn't put the TV in standby when Kodi
quits.

## Requirements

- **A Raspberry Pi 5 with the Linux kernel's CEC device.** The Pi 5 has one per HDMI port
  (`/dev/cec0` and `/dev/cec1`). The add-on uses `/dev/cec0` unless you change the "CEC device"
  setting. `addon.xml` declares the add-on for Linux only.
- **Kodi 21 (Omega).** `addon.xml` requires `xbmc.python` 3.0.1.
- **`cec-ctl` at `/usr/bin/cec-ctl`**, from the `v4l-utils` package. The add-on uses it to set
  up the CEC adapter and to send wake, standby, input-switch and power-status messages.
- **Read and write access to the CEC device** for the user Kodi runs as. On the tested system
  `/dev/cec0` belongs to the `video` group, and the Kodi user is a member of it. No root rights
  and no extra Linux capabilities are needed.
- **Kodi's own CEC support switched off** (step 1 below). Only one program can be in charge of
  the CEC device.

## Installation

There is no Kodi repository or release zip yet: install from this source.

1. **Switch off Kodi's built-in CEC.** In Kodi, open Settings → System → Input → Peripherals
   (shown at Kodi's Standard settings level or higher). Open each "CEC Adapter" entry and set
   "Enabled" to off. A Pi 5 lists two of them.
2. **Install the add-on**, one of two ways:
   - **From a zip.** On any computer with git:
     ```sh
     git clone https://github.com/mmadalone/service.cec.power.git
     cd service.cec.power
     git archive --format=zip --prefix=service.cec.power/ -o service.cec.power.zip \
         HEAD addon.xml CHANGELOG.md LICENSE.txt resources
     ```
     This makes a zip with one folder, `service.cec.power`, holding only the add-on's files
     (no tests or docs). Copy it to the Pi. In Kodi, turn on Settings → System → Add-ons →
     "Unknown sources", then use "Install from zip file" in the Add-ons screen.
   - **By copying files.** Stop Kodi. Copy `addon.xml`, `CHANGELOG.md`, `LICENSE.txt` and the
     `resources` folder (without any `__pycache__` folders) into
     `~/.kodi/addons/service.cec.power/`, then start Kodi. If the add-on is listed as disabled
     under Add-ons → My add-ons → Services → CEC Power Hooks, enable it.
3. **Check the log.** Look in `~/.kodi/temp/kodi.log` for lines containing
   `[service.cec.power]`. A good start includes these lines (after two "settings:" lines):
   ```
   [service.cec.power] TV power watchdog started (TV off: videos -> pause, live TV -> stop + tune in again; mute_on_tv_off=True)
   [service.cec.power] started
   [service.cec.power] CEC adapter physical address = 1.0.0.0
   [service.cec.power] CEC follower started on /dev/cec0 (mode=0x21)
   [service.cec.power] TV power probes run in-process on /dev/cec0
   ```
   - `mode=0x21` means the add-on is in sole charge of the CEC device.
   - `mode=0x11`, together with the error "another CEC stack (Kodi's CEC Adapter?) holds
     /dev/cec0", usually means Kodi's CEC Adapter is still on. The add-on logs it after waiting
     up to 5 seconds for the device, in case an older copy of itself is still stopping. The TV
     remote, input tracking and smart standby don't work while the other program holds the
     device: disable Kodi's adapter in every "CEC Adapter" entry and restart Kodi. Kodi also
     shows a notification about this.
4. **Check "Physical address"** (add-on settings → Advanced, visible at the Advanced settings
   level). The log line `CEC adapter physical address = …` shows the address Kodi really has.
   The setting must match it. The default, `1.0.0.0`, means Kodi is on the TV's HDMI 1 input.

## Settings at a glance

All settings are in the add-on's settings dialog. Changes apply when the dialog closes, except
"CEC device", which needs a Kodi restart. Full reference: [docs/settings.md](docs/settings.md).

| Group | What you choose | Defaults |
|---|---|---|
| TV standby on screensaver | Standby on or off, the delay, and the safety checks | On, 5 min, only when the TV shows Kodi |
| TV wake on dismiss | Wake the TV when the screensaver closes, and switch its input | On, on |
| When Kodi starts | Switch the TV to Kodi if it is on | On |
| Pause on TV source switch | Pause on an input switch, resume on return, switch the TV to Kodi when you resume | All on |
| When the TV is turned off | What happens to videos and to live TV; mute; keep music audible | Pause; stop and tune in again; on; on |
| TV remote | Forward the TV remote's keys, by button group | All on |
| Speaker wake | The colour button to hold, and the boost length | Red, 3 s |
| Gaming-mode override | Gaming mode | Off |
| Advanced | CEC device, physical address, broadcast standby, verbose log | `/dev/cec0`, `1.0.0.0`, on, off |

## Scripts, keymaps and automations

| Action | How |
|---|---|
| Gaming mode on / off / toggle | `RunScript(service.cec.power,gaming=on)`, `gaming=off` or `gaming=toggle`. `1`/`true` and `0`/`false` work too. This also changes the setting. |
| Speaker wake | `RunScript(service.cec.power,speakers=wake)` |
| Speaker wake over JSON-RPC | `{"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll", "params": {"sender": "service.cec.power", "message": "speakers_wake"}}` |
| Open the settings | Start the add-on from Kodi's add-ons screen, or `RunScript(service.cec.power)` with no arguments |

- `RunScript` works anywhere Kodi takes built-in commands, for example keymaps, favourites,
  skins and `kodi-send`.
- A call without a known argument is written to the log as a warning and changes nothing.
  Extra arguments next to a known one are ignored, and `speakers=wake` takes precedence over
  `gaming=…`.
- While gaming mode is on, the Home window property `service.cec.power.gaming` is `1`, so a skin
  can show it: `String.IsEqual(Window(Home).Property(service.cec.power.gaming),1)`.

## What your TV has to do

The add-on only knows what the TV tells it over HDMI-CEC. It relies on the TV to:

- **Have HDMI-CEC switched on** in its own settings. Brands use different names for it.
- **Answer power-status questions while on, and not when off.** The add-on finds out that the
  TV is off by asking for its power status (`<Give Device Power Status>`):
  - Two "off" results in a row count as off. A result is "off" when there is no answer, or the
    answer is "standby".
  - A `<Standby>` message from the TV only makes the add-on check sooner. Not every TV
    announces that it is turning off, so the add-on doesn't rely on it.
  - A TV that keeps answering "on" while in standby is never seen as off.
- **Announce input changes** (`<Active Source>`, `<Routing Change>`, `<Set Stream Path>`), so the
  add-on knows whether Kodi's input is the one on screen.
- **Forward remote keys to Kodi** (`<User Control Pressed>`). The TV decides which keys it
  forwards. The tested Philips forwards them only to a device that answers its questions, which
  the add-on does automatically. It keeps power, volume, mute, Home, Source and its own menu
  buttons for itself.
- **Obey a standby message.** By default the add-on broadcasts it ("system standby"), because
  the tested Philips ignores standby sent to the TV alone. A broadcast standby goes to every CEC
  device on the HDMI chain. The setting "Use broadcast for TV standby" changes it to a standby
  sent to the TV only.

The Philips TV's CEC quirks that shaped this design are listed in [CHANGELOG.md](CHANGELOG.md).

## Known limits

- **Kodi's CEC Adapter.** It can't run at the same time as this add-on. If the CEC device is
  busy, the add-on waits up to 5 seconds for it, then falls back to a mode in which it
  receives nothing from the bus. If Kodi's adapter was on when the
  add-on started and you then switch it off, "mute while the TV is off" stays off until Kodi
  restarts.
- **Physical address.** The "Physical address" setting is not compared with the real address.
  After moving the HDMI cable or adding a receiver or soundbar, check it against the log line
  (installation step 4).
- **CEC device.** Changing the "CEC device" setting fully applies only after a Kodi restart.
- **Live TV detection.** Only Kodi's own TV (PVR) channels count as live TV, however they were
  started. Live streams played by a video add-on count as videos.
- **Tune in again.** A live channel stopped with "Stop, and tune in again" is remembered. So is
  one stopped under "Pause" because it couldn't be paused. It is tuned in again the next time
  the TV shows Kodi, even hours later, like a TV's last channel. It is forgotten if other
  playback starts meanwhile, the "Live TV channels" choice is changed to "Keep playing" or
  "Stop", or Kodi restarts. If something is playing or opening when the TV shows Kodi again,
  the channel is dropped instead of tuned in. Full rules:
  [settings.md, step 5](docs/settings.md#what-happens-step-by-step).
- **Stop under the screensaver.** When the add-on stops playback while the screensaver is on
  and the TV is off, Kodi closes its screensaver (it does that on every stop). The add-on
  leaves the TV off. Until Kodi's screensaver starts again, input that reaches Kodi without
  going through the TV (a phone app, a network remote, a keyboard) doesn't turn the TV on. The
  TV's own power button does.
- **First standby after a restart.** After Kodi starts, the add-on knows which input the TV
  shows once a device announces one (the TV, or another device, also as an answer to the
  active-source question), a TV-remote key is pressed, or the add-on itself switches the TV to
  Kodi. With "Switch the TV to Kodi if it is on" (on by default), a TV that is on is switched to
  Kodi at the first of its checks (about 10, 20 and 30 seconds after the add-on starts) that
  finds it on. The tested TV announces its input when it is turned on. Until one of these
  happens, the screensaver standby is skipped. The setting "Send standby
  even when active source is unknown" changes that.
- **Add-on restarts.** An update, a reinstall, or turning the add-on off and on while Kodi keeps
  running starts a new copy of the add-on. It takes over the input the old copy knew, and a
  standby countdown already running, unless nobody listened to the TV for more than 5 seconds
  in all, or another CEC stack holds the device. Otherwise the input is unknown again and a
  running countdown is dropped; the start-up switch doesn't run either. The first update from
  0.9.2 or older hands nothing over.
- **Mute.**
  - A TV that loses its HDMI connection (for example when its power is cut) reads as "unknown",
    so Kodi isn't muted then.
  - A mute you set while the add-on's mute is already on can't be noticed. It is released when
    the TV comes back.
- **Speaker wake and quitting Kodi.** If Kodi quits during a speaker-wake boost, Kodi saves the
  volume at 100 %, because it saves its settings before the add-on is told to stop.

## More documentation

- [docs/settings.md](docs/settings.md): every setting, its default and exactly what it does.
- [docs/how-it-works.md](docs/how-it-works.md): how the add-on tracks the TV's power and input,
  and the order in which it acts.
- [docs/troubleshooting.md](docs/troubleshooting.md): symptoms, and what the log lines mean.
- [docs/development.md](docs/development.md): code layout, the offline test suite, and
  installing a development copy.
- [CHANGELOG.md](CHANGELOG.md): version history, engineering notes and the tested TV's CEC
  quirks.

## License

GPL-2.0-or-later. The license text is in [LICENSE.txt](LICENSE.txt).
