# Development

## Layout

```
README.md                       overview, installation, settings at a glance, known limits
addon.xml                       add-on metadata: service + script extensions, version
CHANGELOG.md                    version history, engineering notes, the tested TV's CEC quirks
LICENSE.txt                     GNU GPL v2 text (the add-on is GPL-2.0-or-later)
resources/
  settings.xml                  the settings dialog
  language/resource.language.en_gb/strings.po   labels
  lib/
    service_entry.py            service start file (Kodi compiles it at every start: keep it tiny)
    script_entry.py             RunScript / Programs start file
    cec_common.py               names shared by both, and the RunScript handling
    cec_power.py                the service
tests/                          offline test suite (not installed into Kodi)
docs/                           these pages
CLAUDE.md                       working rules for Claude Code sessions on this repo
```

How the service works inside is described in [how-it-works.md](how-it-works.md).

## Tests

The suite runs offline. It needs Python 3 with pytest on Linux (or another Unix), and no Kodi,
CEC hardware or `cec-ctl`.
`tests/conftest.py` provides the fakes:
- Kodi's modules (`xbmc`, `xbmcaddon`, `xbmcgui`, `xbmcvfs`), including the JSON-RPC calls and
  info labels the add-on uses, and Kodi 21.3's volume and mute rules;
- a fake clock;
- a fake TV behind a fake `cec-ctl`, which also models how `cec-ctl`'s `-n` and the kernel route an answer;
- a fake kernel for the in-process power check's device calls (`_cec_open`, `_cec_ioctl`,
  `_cec_close`).

Nothing in the suite touches `/dev/cec0` or a running Kodi.

Run it from the repository root, with a memory cap and a time limit:

```sh
(ulimit -v 3145728; PYTHONDONTWRITEBYTECODE=1 timeout 300 python3 -m pytest -q -p no:cacheprovider tests)
```

`conftest.py` also caps its own address space at 3 GiB, so a runaway test can't take a small
machine down. At version 0.9.4 the suite has 422 tests; it was last run with Python 3.13.5 and
pytest 9.0.3.

| File | Covers |
|---|---|
| `test_tv_off_action.py` | The TV-off choices for videos and live TV: pause at the verdict, stop at the re-checks, tune in again, the wrong-"off" undo, the screensaver token. |
| `test_watchdog.py` | When the watchdog checks the TV's power, and when two silent checks become an "off" verdict. |
| `test_probe_inprocess.py` | The in-process power check: the exact kernel message, error handling, and agreement with the `cec-ctl` reading for every status combination. |
| `test_active_source_probe.py` | The active-source question before standby: the flag order, answers from other devices and from the TV, and the fake `cec-ctl`'s model of how the kernel routes an answer. |
| `test_follower_claim.py` | Taking the CEC device: the 5-second retry when it's busy, the shared-mode fallback, stopping during the retry; and for the hand-over: where it sits in the follower's start, which follower marks the moment it heard everything, a failed reopen, and a follower that can't hear the bus. |
| `test_kodi_main_thread.py` | Never waiting on Kodi's main thread: posted mute toggles and their marker, Kodi stopping the add-on while it holds the mute, a slow Kodi, the start-up fix carrying on, and no pause, resume, tune-in or mute once the stop has begun. The fake Kodi fails a test on any waiting built-in. |
| `test_addon_restart.py` | An add-on restart in a running Kodi: the hand-over of the input and of a waiting countdown, its 5-second limit (also across quick restarts), what is never handed over, and the mute fix running once per Kodi run. |
| `test_startup_switch.py` | The start-up switch: only after a real Kodi start, only on a fresh "on" at least 10 s after start, `<Active Source>` only, and every way it ends. |
| `test_probe.py` | Reading `cec-ctl`'s power-status printout (the fallback check). |
| `test_mute.py` | Mute while the TV is off: who mutes, who unmutes, whose choice wins. |
| `test_startup_shutdown.py` | The restart marker, Kodi 21's startup mute bug, giving the mute back when the add-on stops. |
| `test_countdown.py` | The screensaver standby countdown while the TV is already off. |
| `test_hooks.py` | Screensaver, resume, player and notification hooks; TV messages; settings; logging. |
| `test_regressions.py` | 0.7.0 behaviour: standby decisions, input-switch pause and resume, the TV remote, speaker wake, the power-status answer, logging of failed `cec-ctl` commands. |
| `test_review_fixes.py` | One test per fix from the 0.8.0 review. |
| `test_entries.py` | The start files and `RunScript`: the service only starts through Kodi. |
| `test_settings_file.py` | `settings.xml` against the code, the language file and the test harness. |
| `test_memory_soak.py` | 24 simulated hours of normal use: no leftover processes, threads or requests, and a flat memory trend. |

### Planted-bug checks

To check that the tests would catch a given mistake, copy `resources/lib` somewhere, plant
the mistake in the copy, and point the suite at it:

```sh
CEC_LIB_DIR=/path/to/changed/lib python3 -m pytest -q -p no:cacheprovider tests
```

The suite should fail. For 0.9.0, 56 planted bugs were each caught (CHANGELOG). The older
variable `CEC_SERVICE_PY` (one file instead of a folder) still works for the service module.

### Lint

`ruff check .` passes at 0.9.0. The 0.9.0 audit also used pylint and branch coverage. Those
are not part of the suite.

## Installing a development copy

Install into Kodi's add-on folder, never edit the installed copy, and never leave it half
updated: older code can break on a newer `settings.xml`.

1. Stop Kodi.
2. Copy `addon.xml`, `CHANGELOG.md`, `LICENSE.txt` and `resources/` (without `__pycache__`
   folders) into `~/.kodi/addons/service.cec.power/`.
3. Start Kodi.
4. Check `kodi.log`. It should show one `[service.cec.power] started`, the two `settings:` lines,
   and `TV power probes run in-process on /dev/cec0`.
5. Only then remove files from older layouts. Up to 0.8.0, the code was a single `service.py` in
   the add-on's root folder; remove it and its `__pycache__`.

Don't change the add-on's settings, or disable and enable it, between the copy and the start.

**Going back to an earlier version.** Earlier versions are tagged: `v0.7.0` and `v0.8.0`.
1. Export the tag into a temporary folder, for example
   `mkdir -p /tmp/cec-0.8.0 && git archive v0.8.0 | tar -x -C /tmp/cec-0.8.0`.
2. Copy its `addon.xml`, `CHANGELOG.md`, `service.py` and `resources/` in the same
   stop–copy–start way.
3. Before starting Kodi, delete `resources/lib` from the installed add-on: 0.8.0 and older run
   from the root `service.py`.

## Releasing

1. Raise the version in `addon.xml`.
2. Add a section to `CHANGELOG.md`.
3. Run the tests.
4. Tag the release commit as `v<version>`.

The install zip from the [README](../README.md#installation) holds only `addon.xml`,
`CHANGELOG.md`, `LICENSE.txt` and `resources/`.
