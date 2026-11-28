# Settings reference

All settings are in the add-on's settings dialog, in the order below. The add-on rereads them
when the dialog closes, so changes apply at once. The exception is "CEC device", which fully
applies only after a Kodi restart.

**Settings levels.** Some settings only appear at a higher Kodi settings level: Basic,
Standard, Advanced or Expert. In Kodi's default skin, Estuary, the level button is at the
bottom left of the settings dialog. Below:
- *Standard level* settings show at Standard and above.
- *Advanced level* settings show at Advanced and Expert.

Some settings also stay hidden until the setting they depend on is on.

**Terms used here:**
- **Kodi's input:** the HDMI input the Pi is connected to. The add-on knows it by its
  "Physical address" (Advanced group).
- **Video:** anything Kodi plays with a picture, including live TV.
- **Music:** playback with sound and no picture.
- **Live TV:** one of Kodi's own TV (PVR) channels, however it was started. A live stream
  played by a video add-on counts as a video.

## TV standby on screensaver

| Setting | Default | What it does |
|---|---|---|
| Send TV to standby when screensaver activates | On | When Kodi's screensaver starts, a countdown starts. If the screensaver is still on when it ends, the TV is sent a standby message, subject to the checks below. Closing the screensaver cancels the countdown. |
| Delay before TV standby (minutes) | 5 | 0–30. With 0, the decision is made as soon as the screensaver starts. |
| Only standby when Kodi is the active HDMI source | On | Send standby only when the add-on has Kodi's input as the one the TV shows. On another input there is no standby (log: `SUPPRESS_OTHER_ACTIVE`). If the add-on doesn't know the input, there is no standby either (log: `SUPPRESS_UNKNOWN`), unless the last setting in this group is on. When this setting is off, standby is sent without looking at the input. |
| Probe CEC bus for active source before standby | On | With "Only standby when Kodi is the active HDMI source" on, ask the CEC bus just before the decision which device is showing (`<Request Active Source>`), and wait up to 2 s for an answer. This setting also switches the periodic questions below on or off. See [The active-source question](how-it-works.md#the-active-source-question). |
| Probe interval while screensaver is active (seconds, 0 = single probe just before standby) | 60 | 0–300, in steps of 15. *Standard level.* During the countdown, ask the same question again: the first time when the countdown starts, then this many seconds after the previous question's wait (up to 2 seconds) ended. Each question is skipped while the add-on believes the TV is off. 0 = no periodic questions. Needs the setting above, and a delay of at least 1 minute. |
| Send standby even when active source is unknown (advanced) | Off | *Advanced level.* With "Only standby when Kodi is the active HDMI source" on, also send standby when the add-on doesn't know which input the TV shows, for example right after Kodi starts. |

These checks apply whatever the settings say:
- **Gaming mode** blocks standby (log: `SUPPRESS_GAMING`).
- **Screensaver closed meanwhile:** no standby (log: `SUPPRESS_DEACTIVATED`).
- **TV already off:** if a power check found the TV off within the last 60 seconds, no standby
  message is sent (log: `SKIP_TV_OFF`).

## TV wake on dismiss

| Setting | Default | What it does |
|---|---|---|
| Wake TV when screensaver is dismissed | On | When Kodi's screensaver closes, the TV is sent `<Image View On>`, which turns it on. |
| Also switch HDMI input to Kodi (Active Source) | On | Together with the wake, send `<Active Source>` so the TV switches to Kodi's input. The add-on then counts Kodi's input as the one shown. |

**When the TV is not woken:**
- **Kodi is quitting.** Kodi closes the screensaver while it quits.
- **The add-on's own stop.** The screensaver was closed by a stop the add-on made while the TV
  was off (see "When the TV is turned off").
- **Music, with the TV off.** This applies when "Mute Kodi while the TV is off" and "Keep music
  playing out loud" are both on, and Kodi's own "Disable screensaver when playing audio"
  (Settings → Interface → Screensaver, on by default) is on too:
  - Music that is already loaded when the screensaver closes leaves the TV off.
  - If no music or video is loaded yet, the add-on waits until it can tell what is starting.
    Music leaves the TV off. These wake the TV:
    - a video;
    - nothing playing or opening after 1 second;
    - something still opening after 15 seconds.
  - If the TV comes on by itself meanwhile and no video started, nothing is sent.
  - A plain key press with the TV off therefore wakes the TV a second or two later than
    otherwise.

## When Kodi starts

| Setting | Default | What it does |
|---|---|---|
| Switch the TV to Kodi if it is on | On | Shortly after Kodi starts, if the TV is on and the add-on doesn't know which input it shows, the TV is sent `<Active Source>` so it switches to Kodi, and the add-on then counts Kodi's input as the one shown. The add-on never sends the wake command (`<Image View On>`) here, so a TV that is off is left off. |

- **Only when Kodi itself starts.** It runs once per Kodi start (after a boot or a Kodi
  restart). It doesn't run when the add-on is installed, enabled, updated or reinstalled in a
  Kodi that has been running for more than 3 minutes, nor when version 0.9.2 or later is updated
  or reinstalled in a running Kodi.
- **It needs a fresh "on".** It decides on its own power checks, about 10, 20 and 30 seconds
  after the add-on started (a few seconds after Kodi). The switch needs a check that finds the
  TV on in that moment; an earlier reading doesn't count. This keeps it clear of a TV that is
  still going to standby after Kodi stopped, or still booting.
- **It ends without switching:**
  - when the input is already known: announced by the TV or another device, or shown by a key
    on the TV remote;
  - when one of its checks finds the TV off;
  - when gaming mode is on, the setting is switched off, or another CEC stack holds the device;
  - when Kodi is quitting or the add-on is stopping;
  - after the 30-second check, if none of its checks found the TV on or off.

  All but the "TV off" case can also end it before the first check.
- **Why:** after a Kodi start the add-on doesn't know which input the TV shows until something
  tells it. By default it skips the screensaver standby until it knows Kodi is on screen.

## Pause on TV source switch

| Setting | Default | What it does |
|---|---|---|
| Pause Kodi when the TV switches to another input | On | When the TV, or another device such as a console, announces an input other than Kodi's, a playing video (live TV included) is paused. The tested TV announces its own apps or home screen as input `0.0.0.0`. A stream that can't be paused keeps playing. Gaming mode blocks it. |
| Resume when the TV switches back to Kodi | On | When the TV shows Kodi's input again, playback the add-on paused is resumed, whether it paused for an input switch or for the TV going off. Starting new playback, or resuming it yourself, cancels that. Shown when input-switch pausing is on or a TV-off choice isn't "Keep playing". |
| Switch TV back to Kodi when playback resumes | On | When paused playback is resumed in Kodi (for example from a phone app), the TV is sent `<Image View On>` and `<Active Source>`. That doesn't happen when the add-on has Kodi's input as the one on screen and doesn't believe the TV is off. It also doesn't happen within 8 seconds of the add-on's own wake, or for music with the TV off when music is kept audible. |
| Input-switch debounce (milliseconds) | 400 | 0–2000, in steps of 50. *Standard level.* Wait this long after an input change before acting; if the input changes again meanwhile, only the last change counts. This also delays the pause when the TV goes off, and the resume or tune-in when the TV comes back. Since 0.9.0 that happens even when "Pause Kodi when the TV switches to another input" is off. Shown under the same condition as "Resume…". |

## When the TV is turned off

| Setting | Default | What it does |
|---|---|---|
| Videos (films, episodes, recordings, replays) | Pause | Keep playing / Pause / Stop. Applies to every video that isn't live TV. |
| Live TV channels | Stop, and tune in again when the TV is back on Kodi | Keep playing / Pause / Stop / Stop, and tune in again when the TV is back on Kodi. |
| Mute Kodi while the TV is off (menu sounds, pop-ups, videos) | On | See [Mute](#mute). |
| Keep music playing out loud while the TV is off (and don't turn the TV on for it) | On | Shown when the mute setting is on. See [Mute](#mute). |

### What happens, step by step

1. **The add-on notices that the TV is off.** It asks the TV for its power status. Two "off"
   results in a row (no answer, or an answer of "standby") make an "off" verdict, unless the TV
   showed signs of life meanwhile; see [how-it-works.md](how-it-works.md). How fast it notices:
   - **About 2–3 seconds** when it asks every second. It does that while a video plays and the
     TV isn't believed off already, in either of two cases:
     - the TV shows Kodi's input and the video's choice isn't "Keep playing";
     - "Mute Kodi while the TV is off" is on (the default), whatever the input.
   - **Every 10 seconds** while the TV is believed on, if there is still something to act on:
     - a paused video with a Stop choice;
     - with the mute setting off, a video playing while the TV shows another input.
2. **First step: pause.** Every choice except "Keep playing" pauses a video that is playing,
   including the two Stop choices. A stream that can't be paused keeps playing until step 3.
3. **Second step, about 3 seconds later.** A re-check asks the TV again. If it is still off:
   - The **Stop** choices stop the video or channel, whether it is playing or paused. That
     includes a pause you made yourself, or one the add-on made for an input switch.
   - With **Pause**, a stream that couldn't be paused is stopped instead. If it was live TV,
     it is tuned in again when the TV is back.
4. **Another re-check, at about 10 seconds**, applies the choice to anything that started in
   between, for example a channel add-on's next programme.
   - Steps 3 and 4 only run within 15 seconds of the add-on noticing that the TV went off.
   - Playback that starts after that, while the TV stays off, is never stopped.
   - That later playback is paused only if the add-on still had Kodi's input as the one on
     screen, which means two things: the add-on knew the TV was showing Kodi when it went off,
     and it didn't act on any playback then.
   - Otherwise it keeps playing (muted, if "Mute Kodi while the TV is off" is on).
5. **The TV comes back.** As soon as the TV shows Kodi's input again:
   - A remembered live channel is tuned in again. That is a channel stopped with "Stop, and
     tune in again", or one stopped under "Pause" because it couldn't be paused. This happens
     once, only if nothing else is playing or starting, and also when "Resume when the TV
     switches back to Kodi" is off.
   - Otherwise, a pause the add-on made is resumed, if "Resume when the TV switches back to
     Kodi" is on.
   - A stopped video stays stopped.

**When the add-on counts Kodi's input as shown again:**
- **The TV names Kodi's input** in a CEC message (`<Active Source>`, `<Routing Change>` or
  `<Set Stream Path>`).
- **The TV forwards a remote key** while the add-on had the input as "off" or unknown. The TV
  only forwards keys to the input it shows.
- **The add-on switches the TV to Kodi itself**, for example when the screensaver closes.

**Other rules:**
- **Music** is never paused or stopped by these settings. Only video is acted on.
- **Gaming mode** blocks every pause, stop and tune-in.
- **A wrong "off".** If the TV answers at the 3-second re-check, or proves it is on before
  then, the add-on concludes that it never went off. Nothing has been stopped by then. The
  previous input is put back, and if that was Kodi's input, the pause is resumed (when
  "Resume…" is on).
- **A remembered channel is used once.** It is used up the first time the TV shows Kodi's input
  again, even if tuning in is skipped then. It is forgotten in these cases:
  - other playback starts;
  - the live TV choice is changed to "Keep playing" or "Stop";
  - the add-on stops, for example when Kodi restarts.

### Mute

**Mute Kodi while the TV is off.** This is for setups where Kodi's sound doesn't come from the
TV, for example a DAC or USB audio with its own speakers. The add-on doesn't check where the
sound goes: the setting is on by default in every setup.

- **When it mutes and unmutes.** Kodi is muted when the add-on finds the TV off. It is unmuted
  as soon as the add-on sees that the TV is on again: a message from the TV that shows it is
  on, or an answer to the power question.
- **How fast it mutes.**
  - **Nothing audible playing** (idle or paused): the TV is checked every 10 seconds, so the
    mute follows within about 12 seconds.
  - **Something audible playing** (a video, or music that isn't kept audible): the TV is
    checked every second.
- **It only undoes its own mute.**
  - It only mutes a Kodi that isn't muted already.
  - If you (or an app) unmute Kodi while the TV is off, that wins until the TV has been on
    again.
  - A mute you set yourself is never undone by the add-on, with one exception: a mute you set
    while the add-on's own mute is already on can't be told apart, and is released when the TV
    comes back.
- **Across Kodi restarts.** The add-on keeps a small marker file, `tv_off_muted`, in its data
  folder (`userdata/addon_data/service.cec.power/`). After a Kodi restart, the marker shows
  whether a saved mute came from the add-on. The add-on also works around a Kodi 21 bug: after
  a restart Kodi can play sound while believing it is muted. Details are in
  [CHANGELOG.md](../CHANGELOG.md) under 0.8.0.
- **When it is inactive.** It only works while the add-on is in sole charge of the CEC device.
  If another CEC stack holds the device, the add-on doesn't mute.

**Keep music playing out loud while the TV is off.**
- **Music stays audible.** While music is loaded (playing or paused), Kodi isn't muted, even
  with the TV off. Kodi is muted again about 10 seconds after the music ends, or at once if a
  video starts.
- **Music doesn't turn the TV on.** With the TV off, music you resume leaves the TV off. Music
  that closes the screensaver also leaves it off, when Kodi's "Disable screensaver when playing
  audio" is on (see "TV wake on dismiss").

## TV remote

| Setting | Default | Kodi buttons it sends |
|---|---|---|
| Control Kodi with the TV remote (arrows, OK and Back) | On | `up`, `down`, `left`, `right`, `select`, `back`. When this is off, no keys are passed on at all; holding the speaker-wake key still works. |
| INFO button | On | `info` |
| TV GUIDE button | On | `guide` |
| SUBTITLE button | On | `subtitle` |
| Colour buttons | On | `red`, `green`, `yellow`, `blue` |
| Number buttons (123 mode) | On | `zero` … `nine` |
| Channel +/- buttons | On | `channelplus`, `channelminus` |
| Play / pause / rewind / fast-forward (colour buttons in media mode) | On | `play`, `pause`, `reverse`, `forward` |

- **How keys reach Kodi.** They arrive as Kodi remote buttons, the same ones Kodi's own CEC
  support produces (apart from Channel +/−, below). Kodi's remote keymap decides what each one
  does, and you can change it in `userdata/keymaps/remote.xml`.
- **Channel +/−.**
  - The tested TV sends Channel +/− as the CEC codes for "forward" and "backward". The add-on
    turns those into Kodi's `channelplus` and `channelminus` buttons.
  - Kodi treats these as the same buttons as `pageplus` and `pageminus`.
  - With Kodi's stock keymap, they change channel in full-screen live TV and radio, skip in
    full-screen video, and page up or down in most other places.
- **Power and unknown keys.** Power keys are never passed on: Kodi's remote keymap maps "power"
  to shutting Kodi down. Keys the add-on doesn't know are ignored and written to the log.

## Speaker wake

| Setting | Default | What it does |
|---|---|---|
| Hold this colour button to boost the volume and wake the speakers | Red | Off / Red / Green / Yellow / Blue. Hold the button for 1 second: Kodi's volume goes to 100 % and Kodi is unmuted for the time set below. Afterwards the volume goes back to what it was, unless you changed it during the boost, and the earlier mute state returns. A short press still does the button's normal job, about 0.7 seconds later than usual, if the colour buttons are passed on to Kodi. |
| Seconds at 100% volume | 3 | 1–60. Triggering it again during a boost makes the boost last longer. |

- **Other triggers.** The boost can also be started with
  `RunScript(service.cec.power,speakers=wake)`, or the JSON-RPC call shown in the
  [README](../README.md#scripts-keymaps-and-automations).
- **TV off.** If the TV is found off during a boost and Kodi should be muted, the mute follows
  when the boost ends.

## Gaming-mode override

| Setting | Default | What it does |
|---|---|---|
| Gaming mode: no TV standby, no pause or stop on input switch or TV-off, no tune-in (toggle with RunScript or kodi-send) | Off | While on: no TV standby, no pause for an input switch, no pause or stop when the TV goes off, no tuning in again, and no start-up switch. Everything else keeps working: the TV remote, waking the TV when the screensaver closes, switching the TV to Kodi when you resume, mute while the TV is off, and speaker wake. |

`RunScript(service.cec.power,gaming=on|off|toggle)` switches gaming mode and also changes this
setting. While gaming mode is on, the Home window property `service.cec.power.gaming` is `1`.

## Advanced

All four are *Advanced level*.

| Setting | Default | What it does |
|---|---|---|
| CEC device path | `/dev/cec0` | The kernel CEC device to use. A Pi 5 has one per HDMI port (`/dev/cec0`, `/dev/cec1`). A change fully applies only after a Kodi restart. |
| Physical address (override) | `1.0.0.0` | The HDMI address of Kodi's input as the TV sees it. It is compared with the inputs the TV announces, and sent with `<Active Source>`. `1.0.0.0` is the TV's HDMI 1 input. It is **not** checked against the real address: the log shows the real one at start (`CEC adapter physical address = …`). If they differ, enter the logged one here. |
| Use broadcast for TV standby (for TVs that ignore a directed Standby) | On | On: standby is broadcast to every CEC device on the HDMI chain (logical address 15). Off: standby goes to the TV only (logical address 0). The tested Philips TV ignores standby sent to the TV alone. |
| Verbose log output | Off | Writes extra detail lines to `kodi.log`. They are written at Kodi's normal log level, so Kodi's own debug logging doesn't need to be on. |
