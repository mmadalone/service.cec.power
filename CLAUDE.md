# service.cec.power — project rules

Kodi 21 service add-on: HDMI-CEC for a Raspberry Pi 5. It handles TV standby and wake, the TV remote, pausing or stopping and muting when the TV is off, and speaker wake. The parent folder's CLAUDE.md (memory, planning and auditing rules) applies too.

## Where things are
- **Source of truth:** this repo (git; public at github.com/mmadalone/service.cec.power, GPL-2.0-or-later). Never edit the installed copy in `~/.kodi/addons/service.cec.power`.
- **Code:** `resources/lib/`:
  - `cec_power.py`: the service.
  - `cec_common.py`: names shared with RunScript, and the RunScript handling.
  - `service_entry.py` / `script_entry.py`: tiny start files. Kodi compiles them at every start; the rest loads from cached bytecode.
- **Engineering notes, Philips TV CEC quirks, version history:** `CHANGELOG.md`. Read the quirks before changing power or transmit logic.
- **User and developer docs:** `README.md` and `docs/` (settings, how-it-works, troubleshooting, development). Every statement there must match the code; check it before each commit.
- **Current state** (what is installed, pending live checks) and the review model rule: Claude Code memory for this folder (`MEMORY.md`, loaded at session start).

## Working rules
- **Restarts:** ask before every Kodi restart. Kodi's systemd hook sends the TV standby when Kodi stops. Its start command (wake the TV and switch it to Kodi) was removed on 2026-11-28; at a Kodi start the add-on switches a TV that is already on.
- **Plan first:** plan mode before anything non-trivial. No edits without the user's go.
- **Tests:** run from this folder, always capped:
  `(ulimit -v 3145728; PYTHONDONTWRITEBYTECODE=1 timeout 300 python3 -m pytest -q -p no:cacheprovider tests)`
  Planted-bug (mutation) checks load a changed copy of `resources/lib` via `CEC_LIB_DIR`.
- **Install, never in a mixed state** (old code breaks on a new `settings.xml`):
  1. Ask first.
  2. `sudo systemctl stop kodi`
  3. Copy `addon.xml`, `CHANGELOG.md` and `resources/` (without `__pycache__`) into `~/.kodi/addons/service.cec.power`.
  4. `sudo systemctl start kodi`
  5. Check kodi.log: one "started", the settings lines, "TV power probes run in-process".
  6. Only then remove files of older layouts (the root `service.py` of ≤ 0.8.0 and its `__pycache__`).

  Don't change the add-on's settings or turn it off and on between the copy and the start.
- **Rollback:** `git archive <commit>` into a temporary folder and copy it back the same way. For ≤ 0.8.0 that includes the root `service.py`; delete `resources/lib`. Restart only after asking.
- **Docs:** a change to behaviour, settings, log lines or timing updates `README.md` and `docs/` in the same commit. The repo is public: no personal details (names, hostnames, IPs, emails, providers).
- **Reviews:** Fable only for plan reviews of risky changes and for code-review finders on the risky areas (threads and timing, TV-off logic, CEC kernel code). Opus for everything else. Details are in the memory note `review-model-rule.md`.
