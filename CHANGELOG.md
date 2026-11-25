# service.cec.power — CHANGELOG & engineering notes

Kodi service add-on for HDMI-CEC on Raspberry Pi 5 (Kodi 21, kernel 6.x, `vc4_hdmi`,
`/dev/cec0`). Runs as the **sole CEC stack** — Kodi's built-in libCEC "CEC Adapter"
peripheral must be **disabled** (Settings → System → Input → Peripherals; a Pi 5 lists
**two** "CEC Adapter" entries, one per HDMI port, sharing one settings file — disable both).
Since 0.7.0 the add-on itself passes the TV remote's keys to Kodi (the UC Remote 3 uses
JSON-RPC, unaffected).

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
  changed during the boost — and the old mute state. Restored on Kodi exit too.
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
   guard is what protects the console.
2. **Sends no `<Standby>` when powered off** — it just goes CEC-quiet. (We removed the
   `OP_STANDBY`→pause handler; a `<Standby>` we *do* receive is the console dropping its
   active-source claim and must NOT pause Kodi.)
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
   resume-on-return signal).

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

## Tunable knobs (service.py module constants)

- TV-off pause responsiveness: `_TV_WATCH_TICK_S` (1s) + `_TV_REPLY_TIMEOUT_MS` (500ms) +
  immediate re-probe ⇒ ~2s. To cut probe chatter at the cost of speed, raise the tick.
  (This is the chattiest path: ~1 power query/sec while a video actively plays on Kodi;
  nothing when paused/idle/stopped/on another input.)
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
