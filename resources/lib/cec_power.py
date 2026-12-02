import errno
import fcntl
import json
import math
import os
import re
import select
import struct
import subprocess
import threading
import time
from collections import namedtuple

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from cec_common import ADDON_ID as _ADDON_ID
from cec_common import GAMING_MODE_PROPERTY as _GAMING_MODE_PROPERTY
from cec_common import HOME_WINDOW_ID as _HOME_WINDOW_ID
from cec_common import NOTIFY_SPEAKERS_WAKE as _NOTIFY_SPEAKERS_WAKE

CEC_CTL = "/usr/bin/cec-ctl"

# --- Linux kernel CEC userspace API (no CAP_NET_ADMIN needed for FOLLOWER) ---
# ioctl request codes (asm-generic _IOC, type 'a'), verified on-device against
# /usr/include/linux/cec.h on this Pi5 (kernel 6.18, aarch64).
CEC_S_MODE = 0x40046109            # _IOW('a', 9, __u32)
CEC_G_MODE = 0x80046108           # _IOR('a', 8, __u32)
CEC_RECEIVE = 0xC0386106          # _IOWR('a', 6, struct cec_msg)  (56 bytes)
CEC_ADAP_G_PHYS_ADDR = 0x80026101  # _IOR('a', 1, __u16)
CEC_TRANSMIT = 0xC0386105         # _IOWR('a', 5, struct cec_msg)  (56 bytes)
CEC_ADAP_G_LOG_ADDRS = 0x805C6103  # _IOR('a', 3, struct cec_log_addrs)  (92 bytes)

# struct cec_msg is 56 bytes: tx_ts @0, rx_ts @8 (__u64 ns), len @16, timeout @20 (__u32),
# flags @28 (__u32), msg[16] @32, reply @48, rx_status @49, tx_status @50 (__u8).
_CEC_MSG_SIZE = 56
_CEC_MSG_LEN_OFF = 16
_CEC_MSG_OFF = 32
_CEC_MSG_REPLY_OFF = 48
_CEC_MSG_RX_STATUS_OFF = 49
_CEC_MSG_TX_STATUS_OFF = 50
# struct cec_log_addrs is 92 bytes: log_addr[4] @0, num_log_addrs @7.
_CEC_LOG_ADDRS_SIZE = 92
_CEC_LOG_ADDR_INVALID = 0xFF
# tx_status / rx_status bits (linux/cec.h)
_CEC_TX_STATUS_OK = 0x01
_CEC_TX_STATUS_NACK = 0x04
_CEC_TX_STATUS_MAX_RETRIES = 0x20
_CEC_RX_STATUS_OK = 0x01
_CEC_RX_STATUS_TIMEOUT = 0x02
_CEC_RX_STATUS_FEATURE_ABORT = 0x04

# Mode: act as a normal initiator AND the exclusive (non-passthrough) follower, so the
# kernel keeps auto-answering core queries (OSD name, vendor ID, ...) while only we
# receive the rest of the bus traffic. If another CEC stack already is the exclusive
# follower (Kodi's own CEC Adapter / libCEC), fall back to a non-exclusive follower,
# which receives nothing until that stack lets go.
CEC_MODE_INITIATOR = 0x01
CEC_MODE_FOLLOWER = 0x10
CEC_MODE_EXCL_FOLLOWER = 0x20
_CEC_MODE = CEC_MODE_INITIATOR | CEC_MODE_FOLLOWER  # 0x11 (fallback)
_CEC_MODE_EXCL = CEC_MODE_INITIATOR | CEC_MODE_EXCL_FOLLOWER  # 0x21

# CEC opcodes we key off. Routing/source messages are broadcast (to logical address
# 0xF); remote keys and the power-status query are directed at us.
OP_STANDBY = 0x36
OP_ROUTING_CHANGE = 0x80
OP_ACTIVE_SOURCE = 0x82
OP_SET_STREAM_PATH = 0x86
OP_USER_CONTROL_PRESSED = 0x44
OP_USER_CONTROL_RELEASED = 0x45
OP_GIVE_DEVICE_POWER_STATUS = 0x8F
OP_REPORT_POWER_STATUS = 0x90

# Messages the TV (logical address 0) only sends while it is on: switching inputs (also
# right after power-on: <Active Source> 0.0.0.0 and/or <Routing Change>/<Set Stream Path>)
# and forwarding remote keys. Its <Give Device Power Status> polls are NOT on the list: it
# keeps polling the Pi in standby (CHANGELOG quirk 3).
_TV_ON_OPCODES = {
    OP_ACTIVE_SOURCE: "ACTIVE_SOURCE",
    OP_ROUTING_CHANGE: "ROUTING_CHANGE",
    OP_SET_STREAM_PATH: "SET_STREAM_PATH",
    OP_USER_CONTROL_PRESSED: "remote key",
    OP_USER_CONTROL_RELEASED: "remote key",
}

_LA_TV = 0
_LA_BROADCAST = 0xF

_INVALID_PA = 0xFFFF
_DISPLAY_OFF = "off"  # sentinel for _displayed_pa: TV is in standby (not showing Kodi)

_PROBE_BUDGET_S = 2.0
_PROBE_POLL_S = 0.25

# Taking the CEC device. When Kodi updates or reinstalls this add-on it waits up to 5 s for the
# old copy to stop (PythonInvoker.cpp, PYTHON_SCRIPT_TIMEOUT) before it starts the new one. An
# old copy that overran that can still hold the exclusive follower for a moment, so a busy
# device is retried this long before falling back to the shared mode.
_CLAIM_RETRY_S = 5.0
_CLAIM_RETRY_STEP_S = 0.5

# TV power watchdog. This TV reports power-status "on" whenever its panel is on — INCLUDING
# while its source menu is open — and gives no power-status reply only when actually off
# (standby), even though it still ACKs and keeps polling the Pi. A TV need not announce that
# it turns off (this one sends <Standby> first, 2026-11-26 logs, but nothing relies on it), so
# "off" is only ever found by asking; "on" also arrives by itself (see _TV_ON_OPCODES). Two
# missing replies in a row (the second with the full CEC response time) make an "off" verdict,
# unless the TV showed signs of life meanwhile. Only the watchdog
# thread probes: the kernel hands a reply to the first waiter, so two probes in flight could
# steal each other's answer and read as a false "off".
_TV_WATCH_TICK_S = 1          # watchdog pass; probe cadence while something audible is at stake
_TV_REPLY_TIMEOUT_MS = 500    # first probe on the 1 s path (cec-ctl default 1000)
_TV_CONFIRM_TIMEOUT_MS = 1000 # confirm probe and slow-path probes: CEC's maximum response time
_TV_IDLE_PROBE_S = 10         # mute on, TV on or unknown, nothing audible at stake
_TV_OFF_PROBE_S = 30          # mute on, TV believed off: safety net (TV-on is event-driven)
_TV_OFF_RECHECK_S = (3, 10)   # extra checks after an "off" verdict, to undo a false one fast
_UNKNOWN_STREAK_MAX = 5       # inconclusive probes in a row before slowing to the idle cadence
# A message from the TV proves it is on. Holding a key floods the bus with key repeats, which
# delays the TV's power-status reply past _TV_REPLY_TIMEOUT_MS, so the watchdog trusts recent
# TV traffic instead of the probe.
_TV_KEY_ALIVE_S = 3
# After we send <Image View On> the TV needs 1.1-5.8 s (measured) before it answers again, so
# no "off" verdict this long after our own wake.
_TV_WAKE_GRACE_S = 8
_STANDBY_CONFIRM_S = 5        # after our own <Standby>, check that the TV went off
# The screensaver's standby countdown skips its bus queries while the TV is believed off, and
# its final standby only when a probe found the TV off this recently (else today's decision).
_OFF_FRESH_S = 60

# What happens to video / live TV when the TV goes off (settings tv_off_video, tv_off_livetv).
# Stage 1, at the "off" verdict: every choice but "keep playing" pauses what plays. Stage 2, at
# the re-checks (_TV_OFF_RECHECK_S) that still find the TV off: the stop choices stop it, paused
# or not. So a wrong "off" can only cause a short pause, which the +3 s re-check undoes when
# the TV was showing Kodi and "Resume when the TV switches back to Kodi" is on (the default).
_TV_OFF_KEEP, _TV_OFF_PAUSE, _TV_OFF_STOP, _TV_OFF_STOP_RETUNE = 0, 1, 2, 3
_TV_OFF_NAMES = ("keep playing", "pause", "stop", "stop + tune in again")
_TV_OFF_STOPS = (_TV_OFF_STOP, _TV_OFF_STOP_RETUNE)
# Every Kodi stop also closes the screensaver; a close this soon after our own stop (with the
# TV off) is ours, so it must not wake the TV.
_OWN_STOP_TOKEN_S = 30
# A channel the add-on tunes in again must start playing within this long, or the add-on logs
# that it didn't (log only: a retry could hit a stalled stream add-on again; see 0.9.4).
_RETUNE_START_S = 15
# Stage 2 (stop) runs only this soon after a real change to "off": playback someone starts
# later while the TV is off is never stopped (it is paused only while Kodi's input is still
# recorded as shown). Long enough for PseudoTV's next programme, which starts within seconds of
# the previous one ending.
_STAGE2_WINDOW_S = 15
# The TV came back on but never said which input it shows: after this long, stop treating its
# input as "off" (else the next TV-off would be taken for the one already handled).
_LEFTOVER_OFF_S = 10

# The video Kodi plays, from JSON-RPC: live = a PVR TV channel (Pvr.IsPlayingTv), channel = its
# id for Player.Open (None for other video).
_VideoItem = namedtuple("_VideoItem", "playerid live channel paused")

# Mute while the TV is off: Kodi's audio goes to the DAC + speakers, not through the TV.
_MUSIC_SETTLE_S = 10          # re-mute this long after audio-only playback ends (track gaps)
_MUTE_RETRY_S = 10            # wait after a mute change that did not take
_WAKE_DEFER_MIN_S = 1.0       # screensaver closed with the TV off: look this long for music ...
_WAKE_DEFER_MAX_S = 15        # ... or, while something is opening, at most this long
_STARTUP_CHECK_MIN_S = 3      # first-start mute check: not before Kodi's main loop runs ...
_STARTUP_CHECK_MAX_S = 30     # ... and at the latest this long after start
# Start-up switch (setting startup_switch_if_on): at a real Kodi start, if the TV is on and its
# input is unknown, send <Active Source> (never <Image View On>: a TV still going to standby after
# Kodi's stop must not be woken). Decided on power checks at +10, +20 and +30 s after start, so a
# TV still answering "on" while it shuts down isn't caught; then give up (_STARTUP_CHECK_MAX_S).
_STARTUP_SWITCH_SETTLE_S = 10
_STARTUP_SWITCH_STEP_S = 10
# Home window property set at the first start in a Kodi run: an add-on update or reinstall
# finds it set (it lives as long as Kodi), so only a real Kodi start switches the TV.
_STARTED_PROPERTY = _ADDON_ID + ".started"
# ... and Kodi's own process must be younger than this (an add-on installed, enabled or updated
# from an older version in a running Kodi finds the property unset too). Kodi usually starts
# its services within seconds, but a start has been seen to wait 44 s for the system's disk
# service first, so the margin is wide.
_KODI_START_MAX_AGE_S = 180
# Hand-over between two copies of the add-on in one Kodi run (an update, a reinstall, or turning
# it off and on): the stopping copy leaves what it knows about the TV in this Home window property
# (it dies with Kodi), and the next copy uses it only if nobody listened to the bus for at most
# _HANDOVER_MAX_GAP_S in total (measured gaps: 0.3-0.6 s). An input change in that time is
# missed, so the limit stays short.
_HANDOVER_PROPERTY = _ADDON_ID + ".handover"
_HANDOVER_VERSION = 1
_HANDOVER_MAX_GAP_S = 5.0
_PA_RE = re.compile(r"^[0-9a-f]\.[0-9a-f]\.[0-9a-f]\.[0-9a-f]$")
# Set once Kodi 21's restored-mute flag has been dealt with in this Kodi run (see
# _startup_mute_check), so a later copy of the add-on doesn't toggle the mute for it again.
_MUTE_CHECKED_PROPERTY = _ADDON_ID + ".mute_checked"
# Mute toggles are posted to Kodi's main thread, never run with executebuiltin(..., True): that
# call holds Python's shared lock while it waits for the main thread, and while Kodi stops this
# add-on (an update, a reinstall, turning it off) the main thread waits for the add-on, so Kodi
# hangs for good (CScriptInvocationManager::Stop keeps its lock through CPythonInvoker::stop,
# whose 5 s kill needs that shared lock). A SetProperty posted after the Mute shows when Kodi
# has run it (posted builtins run in order); the add-on waits for that at most _BUILTIN_SYNC_S.
_SYNC_PROPERTY = _ADDON_ID + ".sync"
_BUILTIN_SYNC_S = 2.0
_BUILTIN_SYNC_STEP_S = 0.02
# A posted toggle whose marker hasn't shown after this long gets a fresh marker (no Mute) posted
# behind it: once that one shows, everything posted before it has run or been dropped (Kodi drops
# posted messages only while it quits), and the mute is read again.
_MUTE_POST_LOST_S = 30.0


def _kodi_process_age():
    """Seconds since Kodi's process started (the add-on runs inside it), or None if Linux
    can't tell: /proc/self/stat field 22 (start time in clock ticks after boot) and
    /proc/uptime."""
    try:
        with open("/proc/self/stat", encoding="ascii") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
        with open("/proc/uptime", encoding="ascii") as uptime:
            up = float(uptime.read().split()[0])
        return up - int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
_SHUTDOWN_BUDGET_S = 4.0      # Kodi gives a stopping service 5 s
# In the add-on's profile folder: "held" (this add-on's mute is on) or "released", plus
# "override" while the user unmuted during the current TV-off period. Kodi may have saved this
# add-on's mute at any time (guisettings.xml), so the next start reads it (_startup_mute_check).
_MUTE_MARKER = "tv_off_muted"

# cec-ctl -s --give-device-power-status output (v4l-utils 1.30.1): a reply prints
# "<TAB>pwr-state: on (0x00)"; a TV that ACKs but stays silent prints "Tx, OK, Rx, Timeout";
# nobody at address 0 prints "Tx, Not Acknowledged". Every real transmit prints "Sequence:".
_PWR_STATE_RE = re.compile(r"pwr-state:\s*\S+\s*\(0x([0-9a-fA-F]{2})\)")
_RESPONSE_TIME_RE = re.compile(r"Approximate response time:\s*(\d+)\s*ms")

_OSD_NAME = "Kodi"

# TV remote passthrough. CEC <User Control Pressed> UI command -> (Kodi remote button,
# settings toggle, or None = always on). The buttons go to Kodi via JSON-RPC
# Input.ButtonEvent on the "R1" (remote) keymap: the same remote buttons Kodi's own CEC
# adapter produces (xbmc/peripherals/devices/PeripheralCecAdapter.cpp), so remote.xml
# applies and userdata/keymaps/remote.xml customises them. Only codes this Philips
# 40PFS6009 (Titan OS) was seen to send are listed. One deviation from Kodi: the TV sends
# its Channel +/- keys as Forward/Backward, which we map to channel keys, not skip.
_REMOTE_KEYS = {
    0x00: ("select", None),
    0x01: ("up", None),
    0x02: ("down", None),
    0x03: ("left", None),
    0x04: ("right", None),
    0x0D: ("back", None),
    0x35: ("info", "remote_info"),
    0x53: ("guide", "remote_guide"),
    0x51: ("subtitle", "remote_subtitle"),
    0x71: ("blue", "remote_colour"),
    0x72: ("red", "remote_colour"),
    0x73: ("green", "remote_colour"),
    0x74: ("yellow", "remote_colour"),
    0x4B: ("channelplus", "remote_channel"),
    0x4C: ("channelminus", "remote_channel"),
    0x44: ("play", "remote_media"),
    0x46: ("pause", "remote_media"),
    0x48: ("reverse", "remote_media"),
    0x49: ("forward", "remote_media"),
}
_REMOTE_KEYS.update({0x20 + n: (name, "remote_numbers") for n, name in enumerate(
    ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"))})
# Power stays with the TV and is never forwarded: Kodi's remote.xml maps "power" to
# ShutDown(), and the TV sends power-on (0x6D) itself whenever it switches to Kodi.
_POWER_KEYS = frozenset((0x40, 0x6B, 0x6C, 0x6D))
_REMOTE_GROUPS = ("remote_info", "remote_guide", "remote_subtitle", "remote_colour",
                  "remote_numbers", "remote_channel", "remote_media")

# Speaker wake: holding the configured colour key boosts Kodi's volume to 100% for a few
# seconds, so external speakers that sleep on silence wake up. The TV sends a held key as
# repeated press/release pairs (first repeat ~0.55 s after the press, then every ~0.18 s);
# a press within _HOLD_GAP_S of the previous one continues the hold.
_HOLD_S = 1.0
_HOLD_GAP_S = 0.7
_WAKE_KEYS = {1: 0x72, 2: 0x73, 3: 0x74, 4: 0x71}  # setting value -> red/green/yellow/blue
_BOOST_VOLUME = 100


def _build_cmds(cec_device, phys_addr, standby_broadcast=True):
    # NO --playback here. The adapter is configured once as a Playback device by
    # _configure_adapter() at follower start; transmitting then reuses that logical
    # address. Re-running --playback on every transmit reconfigures the LA, and when
    # two such calls overlap (e.g. the standby fire racing the active-source probe)
    # the reconfiguration thrash drops the transmit. Broadcast <Standby> (to LA 15 =
    # "System Standby") because Philips TVs ignore a directed Standby (--to 0).
    standby_to = "15" if standby_broadcast else "0"
    return {
        "image_view_on": [CEC_CTL, "-d", cec_device,
                          "--image-view-on", "--to", "0"],
        "active_source": [CEC_CTL, "-d", cec_device,
                          "--active-source", "phys-addr=" + phys_addr],
        "standby":       [CEC_CTL, "-d", cec_device,
                          "--standby", "--to", standby_to],
        # "-n" (don't wait for the reply) must come BEFORE the message: cec-ctl applies it only
        # to the messages after it. Placed after (before 0.9.1), cec-ctl waited for the reply
        # itself, and the kernel hands a reply only to the sender that waits for it: the
        # follower never saw the answer, nor any other <Active Source> sent in that second.
        "request_active_source": [CEC_CTL, "-d", cec_device,
                                  "-n", "--request-active-source"],
    }


def _format_pa(pa):
    return "%d.%d.%d.%d" % ((pa >> 12) & 0xF, (pa >> 8) & 0xF,
                            (pa >> 4) & 0xF, pa & 0xF)


def _classify_power_reply(out):
    """Read a 'cec-ctl -s --give-device-power-status' printout.

    True  = on, or coming on (0x00 on, 0x02 standby->on).
    False = off: standby or going there (0x01, 0x03), no reply although the TV ACKed (this
            TV is silent in standby), or nothing acknowledged at address 0.
    None  = unknown: the transmit never happened (no 'Sequence:' line: adapter unconfigured,
            hotplug low, queue full) or failed some other way. Never acted on.
    """
    if not out or "Sequence:" not in out:
        return None
    match = _PWR_STATE_RE.search(out)
    if match:
        value = int(match.group(1), 16)
        if value in (0x00, 0x02):
            return True
        if value in (0x01, 0x03):
            return False
        return None
    # Status line (cec-info.cpp cec_status2s): "Tx, OK[, <retry flags>], Rx, Timeout" when
    # the TV took the message but sent no reply; "Tx, Not Acknowledged (n), Max Retries" when
    # nothing answered at address 0. Anything else (Feature Abort, Aborted, errors): unknown.
    if "Tx, OK" in out:
        return False if "Rx, Timeout" in out else None
    if "Not Acknowledged" in out and "Max Retries" in out:
        return False
    return None


def _cec_status_ok(tx_status, rx_status):
    """linux/cec.h cec_msg_status_is_ok(): cec-ctl prints the status line only when false."""
    if tx_status and not tx_status & _CEC_TX_STATUS_OK:
        return False
    if rx_status and not rx_status & _CEC_RX_STATUS_OK:
        return False
    if not tx_status and not rx_status:
        return False
    return not rx_status & _CEC_RX_STATUS_FEATURE_ABORT


def _classify_power_msg(buf):
    """The in-process probe's CEC_TRANSMIT result, read exactly as _classify_power_reply reads
    cec-ctl's printout of the same struct (cec-ctl.cpp transmit block, cec-info.cpp
    cec_status2s): a power-status reply decides; otherwise only a printed status line does.
    The tests check both readings agree for every tx x rx x reply combination."""
    tx_status = buf[_CEC_MSG_TX_STATUS_OFF]
    rx_status = buf[_CEC_MSG_RX_STATUS_OFF]
    length = struct.unpack_from("=I", buf, _CEC_MSG_LEN_OFF)[0]
    msg = buf[_CEC_MSG_OFF:_CEC_MSG_OFF + min(length, 16)]
    if rx_status & (_CEC_RX_STATUS_OK | _CEC_RX_STATUS_FEATURE_ABORT) and len(msg) >= 3 \
            and msg[1] == OP_REPORT_POWER_STATUS:
        if msg[2] in (0x00, 0x02):
            return True
        if msg[2] in (0x01, 0x03):
            return False
        return None
    if _cec_status_ok(tx_status, rx_status):
        return None  # cec-ctl prints no status line: nothing to read
    if tx_status & _CEC_TX_STATUS_OK:
        # "Tx, OK, ..., Rx, Timeout": the TV took the message but never answered.
        return False if rx_status & _CEC_RX_STATUS_TIMEOUT \
            and not rx_status & _CEC_RX_STATUS_OK else None
    if tx_status & _CEC_TX_STATUS_NACK and tx_status & _CEC_TX_STATUS_MAX_RETRIES:
        return False  # nothing acknowledged at address 0
    return None


# The in-process probe's kernel calls (the tests replace these three with a fake kernel).
def _cec_open(device):
    """A blocking handle of its own: CEC_TRANSMIT then waits for the reply. Never the
    follower's handle, which is O_NONBLOCK (a transmit would return at once, unanswered).
    Python opens it close-on-exec, so cec-ctl children don't inherit it."""
    return os.open(device, os.O_RDWR)


def _cec_ioctl(fd, request, buf):
    # buf is a bytearray of at most 1 KB: CPython copies it and releases the GIL while the
    # kernel blocks (fcntlmodule.c), so other add-ons keep running during the wait.
    fcntl.ioctl(fd, request, buf, True)


def _cec_close(fd):
    os.close(fd)


def _power_name(state):
    return {None: "unknown", True: "on", False: "off"}[state]


def _setting_bool(addon, setting_id, default):
    """getSettingBool for a setting added in this version. Kodi raises 'Invalid setting type'
    (RuntimeError) for an id its loaded settings definition doesn't know yet, i.e. until Kodi
    reloads the add-on's settings.xml."""
    try:
        return addon.getSettingBool(setting_id)
    except (RuntimeError, TypeError):
        return default


def _setting_choice(addon, setting_id, default, count):
    """getSettingInt for a spinner added in this version (see _setting_bool), limited to its
    `count` options."""
    try:
        value = addon.getSettingInt(setting_id)
    except (RuntimeError, TypeError):
        return default
    return value if 0 <= value < count else default


def _parse_handover(raw):
    """The previous copy's hand-over (see _HANDOVER_PROPERTY) as a dict, or None if it isn't
    one this version understands."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != _HANDOVER_VERSION:
        return None

    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) \
            and math.isfinite(value)

    until, unheard = data.get("until"), data.get("unheard", 0.0)
    pa, due = data.get("pa"), data.get("standby_due")
    if not number(until) or not number(unheard) or unheard < 0:
        return None
    if pa is not None and not (isinstance(pa, str) and _PA_RE.match(pa)):
        return None
    if due is not None and not number(due):
        return None
    if pa is None and due is None:
        return None
    return {"until": float(until), "unheard": float(unheard), "pa": pa,
            "standby_due": None if due is None else float(due)}


def _join(thread, deadline):
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=max(0.0, deadline - time.monotonic()))


class CECMonitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._bus_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._procs_lock = threading.Lock()
        self._procs = []

        # Delayed-standby worker (abort-aware, cancellable; replaces threading.Timer).
        self._standby_thread = None
        self._standby_cancel = threading.Event()
        self._standby_due = None  # monotonic deadline of a countdown still waiting (under _lock)

        # Active-source tracking. _displayed_pa = best estimate of the HDMI input
        # currently shown on the TV, taken from the most recent of (a) real CEC bus
        # broadcasts and (b) our own active-source assertions. _bus_pa_at timestamps
        # bus-only observations (for probe freshness logging). All times monotonic.
        self._displayed_pa = None
        self._displayed_at = None
        self._bus_pa_at = None
        # When the last active-source question went out, and when the add-on last set the input
        # itself: an <Active Source> answering a question asked before that is stale.
        self._question_at = None
        self._claim_at = None
        # How long nobody listened to the bus since the input on screen was last heard or set:
        # above 0 only for an input handed over by the previous copy of the add-on, until the
        # bus or a remote key confirms or changes it (see _adopt_handover; under _bus_lock).
        self._input_unheard = 0.0

        self._screensaver_activated_at = None

        # Periodic active-source probe (while screensaver is up).
        self._probe_thread = None
        self._probe_stop = threading.Event()

        # CEC follower reader (continuous, supervised).
        self._cec_fd = None
        self._follower_thread = None
        self._follower_stop = threading.Event()
        # Last moment an exclusive follower found nothing left to read: the hand-over's "until"
        # (follower thread only; shutdown reads it after joining that thread).
        self._quiet_at = None
        self._handover_checked = False  # follower thread: the hand-over is read once
        self._handover_due = None       # follower thread: a countdown handed over

        # Pause-on-input-switch state.
        self._pause_lock = threading.Lock()
        # One pause/resume evaluation at a time (outermost lock, only taken by _pause_eval; Kodi
        # calls are fine under it): a return to Kodi must not overtake a pause still in its Kodi
        # call, or it finds nothing to resume and the pause then lands and sticks.
        self._eval_lock = threading.Lock()
        self._pause_timer = None
        self._pending_pa = None
        self._acted_pa = None
        self._we_paused = False
        # A live TV channel the add-on stopped when the TV went off: tuned in again when the TV
        # is back on Kodi's input (under _pause_lock).
        self._retune_channel = None
        # (channel, deadline) of a tune-in that should start playing (under _pause_lock).
        self._retune_check = None

        # TV power watchdog: the only thread that probes the TV's power and that changes the
        # mute for the TV state. _watch_kick wakes it early (TV evidence, playback, settings,
        # volume changes).
        self._power_watch_thread = None
        self._power_watch_stop = threading.Event()
        self._watch_kick = threading.Event()

        # TV power, kept apart from _displayed_pa (which input the TV shows). Under _bus_lock:
        # _tv_power None = unknown / True / False; _tv_on_epoch counts transitions into "on";
        # _tv_alive_at = last message proving the TV is on (key, routing, power report);
        # _wake_sent_at = our last <Image View On>; _probe_reqs = requested probe times.
        self._tv_power = None
        self._tv_on_epoch = 0
        self._tv_on_at = None           # when _tv_power last became True
        self._off_confirmed_at = None   # last probe that found the TV off (verdict or check)
        self._tv_alive_at = None
        self._wake_sent_at = None
        self._probe_reqs = []           # requested probe times (monotonic), earliest first
        self._wake_pending_since = None # screensaver closed while something was opening
        self._last_tv_probe_req = None  # follower thread: rate-limits probe requests

        # Watchdog-thread-only scheduling and playback state.
        self._last_probe_at = None
        self._off_rechecks = []
        self._off_since = None          # last real change to "off" (stage 2 window start)
        self._probe_fd = None           # the in-process probe's own blocking handle ...
        self._probe_fd_dev = None       # ... and the device it was opened on
        self._probe_fallback = False    # True after a programming error: cec-ctl probes
        self._probe_einval = 0          # EINVALs in a row (a reconfigure race, or a bug)
        self._probe_open_errno = None   # last open error (logged once per change)
        self._off_prev_pa = None        # the input an acting "off" verdict replaced (undo)
        self._off_prev_unheard = 0.0    # ... and its _input_unheard
        self._unknown_streak = 0
        self._music_seen_at = None
        self._last_mute_desired = None

        # Follower state the watchdog reads: probes wait until the adapter is configured;
        # _follower_mode is None while the follower (re)starts, else the CEC mode it holds.
        self._adapter_ready = threading.Event()
        self._follower_mode = None

        # TV remote passthrough state: the hold fields track the speaker-wake key.
        self._remote_lock = threading.Lock()
        self._hold_start = None
        self._hold_last = None
        self._hold_fired = False
        self._tap_timer = None
        self._busy_warned = False

        # Speaker-wake boost and mute-while-TV-off state. _wake_lock is the single lock for
        # every mute/volume change this add-on makes. Lock order: never take _bus_lock while
        # holding _wake_lock or the other way round (no nested locks anywhere, except under
        # _eval_lock, which nothing takes while holding another lock).
        self._wake_lock = threading.Lock()
        self._wake_thread = None
        self._wake_until = None
        self._wake_prior = None  # (volume, muted) from before the boost
        self._mute_owned = False           # this add-on muted Kodi and still holds that mute
        # The last marker posted and not seen yet: (token, the mute state once it has run or
        # None if unknown, when, a marker posted alone); under _wake_lock, like every mute
        # change. See _post_mute.
        self._mute_post = None
        self._sync_id = "{0:x}".format(int(time.monotonic() * 1000000))
        self._sync_count = 0
        # Start-up mute fix in progress (see _startup_mute_check): 0 none, 1 or 2 toggles posted.
        self._mute_fix_step = 0
        self._fix_held = False
        self._mute_override_epoch = None   # someone unmuted during this TV-off period
        self._seen_muted = None            # Kodi's mute at the last check (None = don't compare)
        self._mute_retry_after = 0.0
        self._quitting = False             # System.OnQuit seen: Kodi has saved its settings
        self._stopping = False             # shutdown() started: no new mute or pause actions
        self._own_stop_token = None        # under _state_lock: see _OWN_STOP_TOKEN_S
        self._started_at = time.monotonic()
        self._profile_dir = xbmcvfs.translatePath(
            xbmcaddon.Addon().getAddonInfo("profile"))
        # What the previous session left: Kodi may have saved this add-on's mute.
        self._marker_state = self._read_marker()  # None (no file) / (held, override)
        self._mute_startup_pending = self._marker_state is not None

        self._home_window = xbmcgui.Window(_HOME_WINDOW_ID)
        # Kodi 21's restored-mute flag (see _startup_mute_check) is dealt with once per Kodi run:
        # by the first copy whose start check ran, or at once when there is no marker to check.
        self._mute_fix_done = bool(self._home_window.getProperty(_MUTE_CHECKED_PROPERTY))
        if not self._mute_startup_pending:
            self._home_window.setProperty(_MUTE_CHECKED_PROPERTY, "1")
        self._read_settings()
        # Start-up switch: armed once per Kodi run, before the threads start; only the
        # watchdog reads and clears it afterwards.
        self._startup_switch_pending = False
        self._startup_switch_checks = []
        kodi_age = _kodi_process_age()
        if self._home_window.getProperty(_STARTED_PROPERTY) \
                or (kodi_age is not None and kodi_age > _KODI_START_MAX_AGE_S):
            self._home_window.setProperty(_STARTED_PROPERTY, "1")
            if self.startup_switch_if_on:
                self._log("start-up switch: not a Kodi start (add-on restarted) -> skipped",
                          force=True)
        else:
            self._home_window.setProperty(_STARTED_PROPERTY, "1")
            if self.startup_switch_if_on:
                self._startup_switch_pending = True
                self._startup_switch_checks = [
                    self._started_at + _STARTUP_SWITCH_SETTLE_S + n * _STARTUP_SWITCH_STEP_S
                    for n in range(3)]
        self._start_follower()
        self._start_power_watch()

    # ------------------------------------------------------------------ settings
    def _read_settings(self):
        addon = xbmcaddon.Addon()
        self.standby_enabled = addon.getSettingBool("standby_on_screensaver")
        self.standby_delay_min = addon.getSettingInt("standby_delay_minutes")
        self.standby_only_if_active = addon.getSettingBool("standby_only_if_active")
        self.standby_probe_active_source = addon.getSettingBool("standby_probe_active_source")
        self.standby_on_unknown_state = addon.getSettingBool("standby_on_unknown_state")
        self.standby_periodic_probe_s = addon.getSettingInt("standby_periodic_probe_s")
        self.standby_broadcast = addon.getSettingBool("standby_broadcast")
        self.wake_enabled = addon.getSettingBool("wake_on_screensaver_dismiss")
        self.wake_active_source = addon.getSettingBool("wake_send_active_source")
        self.pause_on_input_switch = addon.getSettingBool("pause_on_input_switch")
        self.pause_resume_on_return = addon.getSettingBool("pause_resume_on_return")
        self.input_switch_debounce_ms = addon.getSettingInt("input_switch_debounce_ms")
        self.switch_source_on_resume = addon.getSettingBool("switch_source_on_resume")
        self.tv_off_video = _setting_choice(addon, "tv_off_video", _TV_OFF_PAUSE, 3)
        self.tv_off_livetv = _setting_choice(addon, "tv_off_livetv", _TV_OFF_STOP_RETUNE, 4)
        if self.tv_off_livetv in (_TV_OFF_KEEP, _TV_OFF_STOP):
            with self._pause_lock:
                self._retune_channel = None  # the new choice never tunes in again
        self.mute_on_tv_off = _setting_bool(addon, "mute_on_tv_off", True)
        self.mute_keep_music = _setting_bool(addon, "mute_keep_music", True)
        self.startup_switch_if_on = _setting_bool(addon, "startup_switch_if_on", True)
        self.remote_enabled = addon.getSettingBool("remote_enabled")
        self.remote_groups = frozenset(g for g in _REMOTE_GROUPS if addon.getSettingBool(g))
        self.speaker_wake_code = _WAKE_KEYS.get(addon.getSettingInt("speaker_wake_key"))
        self.speaker_wake_seconds = max(1, addon.getSettingInt("speaker_wake_seconds"))
        self.cec_device = addon.getSettingString("cec_device") or "/dev/cec0"
        self.phys_addr = addon.getSettingString("phys_addr") or "1.0.0.0"
        self.debug = addon.getSettingBool("debug_logging")
        gaming_setting = addon.getSettingBool("gaming_mode")
        gaming_prop = self._read_gaming_property()
        if gaming_setting != gaming_prop:
            self._write_gaming_property(gaming_setting)
        self.cmds = _build_cmds(self.cec_device, self.phys_addr, self.standby_broadcast)
        self._log(
            "settings: standby={0} delay={1}min only_active={2} probe={3} on_unknown={4} "
            "probe_interval={5}s bcast={6} wake={7} active_source={8} pause={9} resume={10} "
            "debounce={11}ms switch_resume={12} dev={13} pa={14} gaming={15}".format(
                self.standby_enabled, self.standby_delay_min, self.standby_only_if_active,
                self.standby_probe_active_source, self.standby_on_unknown_state,
                self.standby_periodic_probe_s, self.standby_broadcast, self.wake_enabled,
                self.wake_active_source, self.pause_on_input_switch,
                self.pause_resume_on_return, self.input_switch_debounce_ms,
                self.switch_source_on_resume, self.cec_device,
                self.phys_addr, gaming_setting),
            force=True,
        )
        self._log("settings: remote={0} groups={1} wake_key={2} wake_s={3} mute_tv_off={4} "
                  "keep_music={5} tv_off: videos={6!r} live_tv={7!r} startup_switch={8}".format(
                      self.remote_enabled, ",".join(sorted(self.remote_groups)) or "none",
                      "0x{0:02x}".format(self.speaker_wake_code)
                      if self.speaker_wake_code else "off",
                      self.speaker_wake_seconds, self.mute_on_tv_off, self.mute_keep_music,
                      _TV_OFF_NAMES[self.tv_off_video], _TV_OFF_NAMES[self.tv_off_livetv],
                      self.startup_switch_if_on),
                  force=True)

    def _read_gaming_property(self):
        return self._home_window.getProperty(_GAMING_MODE_PROPERTY) == "1"

    def _write_gaming_property(self, on):
        self._home_window.setProperty(_GAMING_MODE_PROPERTY, "1" if on else "")

    def _log(self, msg, level=xbmc.LOGINFO, force=False):
        if level < xbmc.LOGINFO and not force:
            if not self.debug:
                return
            # "Verbose log output": Kodi drops LOGDEBUG lines unless its own debug log is on.
            level = xbmc.LOGINFO
        xbmc.log("[service.cec.power] " + msg, level)

    # --------------------------------------------------------------- transmit/fire
    def _reap(self):
        """Drop finished cec-ctl processes; a non-zero exit is logged (cec-ctl returns the
        error code), so 'the TV didn't react' can be read in the log."""
        failed = []
        with self._procs_lock:
            running = []
            for proc, label in self._procs:
                code = proc.poll()
                if code is None:
                    running.append((proc, label))
                elif code != 0:
                    failed.append((label, code))
            self._procs = running
        for label, code in failed:
            self._log("{0}: cec-ctl failed (exit {1})".format(label.strip(), code),
                      xbmc.LOGWARNING, force=True)

    def _fire(self, cmd_key, label):
        cmd = self.cmds.get(cmd_key)
        if cmd is None:
            self._log("_fire: unknown cmd {0!r}".format(cmd_key),
                      xbmc.LOGERROR, force=True)
            return
        self._spawn(cmd, label)

    def _spawn(self, cmd, label):
        self._reap()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, close_fds=True)
            with self._procs_lock:
                self._procs.append((proc, label))
            self._log(label)
        except Exception as exc:
            self._log("{0} failed: {1}".format(label, exc), xbmc.LOGERROR, force=True)

    def onSettingsChanged(self):
        self._read_settings()
        if not self.standby_enabled:
            self._cancel_standby_timer()
        self._kick_watch()  # the mute settings may have changed

    # ------------------------------------------------------- active-source tracking
    def _update_displayed(self, pa_str, source, from_bus, unheard=0.0):
        """Record the input the TV is currently showing.

        from_bus=True  -> a real CEC broadcast we received.
        from_bus=False -> our own active-source assertion (a self-claim, always to us).
        Either path runs the pause/resume evaluation on a *transition*, so returning
        to Kodi via a wake self-claim resumes auto-paused playback and the de-dup
        tracker stays in sync; only a real bus observation updates the standby
        freshness timestamp. Most-recent wins: a later real switch-away supersedes a
        self-claim, so a stale self-claim can never spoof a standby FIRE.
        A bus message repeating the input already recorded is no input change: it refreshes
        the probe's freshness only, not _displayed_at (which the "off" vetoes compare).
        unheard: the not-listening time the value carries (only an undone wrong "off" puts a
        handed-over input back with its own).
        """
        with self._bus_lock:
            prev = self._displayed_pa
            now = time.monotonic()
            self._displayed_pa = pa_str
            self._input_unheard = unheard
            if prev != pa_str or not from_bus:
                self._displayed_at = now
            if from_bus:
                self._bus_pa_at = now
            else:
                self._claim_at = now
        if prev != pa_str:
            self._on_display_changed(prev, pa_str, source)

    def _on_display_changed(self, prev, pa_str, source):
        """After a change of _displayed_pa (call without _bus_lock held)."""
        self._log("bus: {0} -> active source = {1} (was {2})".format(
            source, pa_str, prev or 'none'), force=True)
        self._schedule_pause_eval(pa_str)

    # ----------------------------------------------------------- CEC follower reader
    def _start_follower(self):
        if self._follower_thread is not None and self._follower_thread.is_alive():
            return
        self._follower_stop.clear()
        self._follower_thread = threading.Thread(
            target=self._follower_supervisor, daemon=True)
        self._follower_thread.start()

    # ------------------------------------------------------------- TV power state
    def _set_tv_power(self, on, why, alive=False):
        """Record the TV's power (True/False). alive=True: a message from the TV itself, which
        also vetoes "off" verdicts for _TV_KEY_ALIVE_S. Takes only _bus_lock; logs and wakes
        the watchdog after releasing it."""
        now = time.monotonic()
        with self._bus_lock:
            if alive:
                self._tv_alive_at = now
            prev = self._tv_power
            if prev is on:
                return
            self._tv_power = on
            if on:
                self._tv_on_epoch += 1
                self._tv_on_at = now
        self._log("TV power: {0} -> {1} ({2})".format(_power_name(prev), _power_name(on), why),
                  force=True)
        self._kick_watch()

    def _tv_alive_recent(self, now):
        with self._bus_lock:
            at = self._tv_alive_at
        return at is not None and now - at < _TV_KEY_ALIVE_S

    def _mark_wake_sent(self):
        """Call right before sending <Image View On>: the TV is booting for a few seconds and
        does not answer power queries yet."""
        with self._bus_lock:
            self._wake_sent_at = time.monotonic()

    def _request_probe(self, delay=0.0):
        """Ask the watchdog for a power probe (now, or after `delay` s). Each request is kept
        until a probe starts at or after its time, so none are lost or merged away."""
        due = time.monotonic() + delay
        with self._bus_lock:
            if len(self._probe_reqs) < 16:
                self._probe_reqs.append(due)
                self._probe_reqs.sort()
        self._kick_watch()

    def _kick_watch(self):
        self._watch_kick.set()

    # --------------------------------------------------------- TV power watchdog
    def _start_power_watch(self):
        if self._power_watch_thread is not None and self._power_watch_thread.is_alive():
            return
        self._power_watch_stop.clear()
        self._power_watch_thread = threading.Thread(
            target=self._power_watch_loop, daemon=True)
        self._power_watch_thread.start()
        self._log("TV power watchdog started (TV off: videos -> {0}, live TV -> {1}; "
                  "mute_on_tv_off={2})".format(_TV_OFF_NAMES[self.tv_off_video],
                                               _TV_OFF_NAMES[self.tv_off_livetv],
                                               self.mute_on_tv_off), force=True)

    def _power_watch_loop(self):
        # One pass a second, or at once when kicked. A pass is cheap in-process checks; the
        # CEC bus is only touched when a probe is due. This thread alone owns the probe's
        # handle, so it closes it on the way out.
        try:
            while not self._power_watch_stop.is_set():
                kicked = self._watch_kick.wait(_TV_WATCH_TICK_S)
                if kicked:
                    self._watch_kick.clear()
                if self._power_watch_stop.is_set() or self.abortRequested():
                    return
                try:
                    self._power_watch_pass(kicked)
                except Exception as exc:
                    self._log("power watchdog error: {0}".format(exc),
                              xbmc.LOGWARNING, force=True)
        finally:
            self._close_probe_fd()

    def _power_watch_pass(self, kicked):
        now = time.monotonic()
        with self._bus_lock:
            tv = self._tv_power
            epoch = self._tv_on_epoch
            displayed = self._displayed_pa
            req_due = self._probe_reqs[0] if self._probe_reqs else None
            wake_pending = self._wake_pending_since
            tv_on_at = self._tv_on_at
        # Cheap info-label checks (no object construction); when idle only the first runs.
        has_media = xbmc.getCondVisibility("Player.HasMedia")
        has_video = has_media and xbmc.getCondVisibility("Player.HasVideo")
        audio_only = has_media and not has_video and xbmc.getCondVisibility("Player.HasAudio")
        paused = has_media and xbmc.getCondVisibility("Player.Paused")
        live = has_video and xbmc.getCondVisibility("Pvr.IsPlayingTv")
        if audio_only:
            self._music_seen_at = now
        self._check_retune_started(now, live)
        if tv is not False:
            if tv and self._off_prev_pa is not None \
                    and len(self._off_rechecks) == len(_TV_OFF_RECHECK_S):
                # The TV proved it is on before the +3 s re-check ran (a late power report,
                # or a check another TV message asked for): the same wrong "off" that
                # re-check would have undone.
                self._undo_wrong_off()
            self._off_rechecks = []
            if displayed == _DISPLAY_OFF and tv and tv_on_at is not None \
                    and now - tv_on_at >= _LEFTOVER_OFF_S:
                self._forget_leftover_off()
                displayed = None
        if wake_pending is not None:
            self._settle_pending_wake(now - wake_pending, tv, has_media, has_video, audio_only)

        mute_on = self.mute_on_tv_off and self._follower_mode == _CEC_MODE_EXCL
        choice = self._tv_off_choice(live) if has_video else _TV_OFF_KEEP
        # A video plays on Kodi's input: the TV-off action should follow within ~2 s.
        pause_watch = choice != _TV_OFF_KEEP and not paused and displayed == self.phys_addr
        # Video the TV-off action would still act on: paused (stop choices), or playing while the
        # TV shows another or an unknown input. Checked on the slow cadence, mute or not.
        stop_watch = choice != _TV_OFF_KEEP and not pause_watch \
            and (not paused or choice in _TV_OFF_STOPS)
        # Something audible that the mute would silence.
        mute_watch = mute_on and tv is not False and has_media and not paused \
            and not (audio_only and self.mute_keep_music)
        if pause_watch or mute_watch:
            interval, fast = _TV_WATCH_TICK_S, True
        elif mute_on or stop_watch:
            fast = False
            if tv is None:
                interval = _TV_WATCH_TICK_S  # find out quickly after a start
            elif tv:
                interval = _TV_IDLE_PROBE_S
            else:
                interval = _TV_OFF_PROBE_S
        else:
            interval, fast = None, False
        if interval is not None and self._unknown_streak >= _UNKNOWN_STREAK_MAX:
            interval = max(interval, _TV_IDLE_PROBE_S)

        due = False
        recheck = None
        if self._off_rechecks and now >= self._off_rechecks[0]:
            # The re-checks after an "off" verdict run whatever the cadence (also with the
            # mute setting off): they undo a wrong "off" (+3 s) and stop playback (stage 2).
            self._off_rechecks.pop(0)
            due = True
            recheck = len(_TV_OFF_RECHECK_S) - len(self._off_rechecks) - 1
        if interval is None:
            if req_due is not None and now >= req_due:
                if self._tv_off_acts() or self.switch_source_on_resume:
                    # Nothing watched now, but the TV-off / One-Touch-Play paths still want
                    # to know (e.g. 5 s after our own standby): one slow probe.
                    interval, due = _TV_IDLE_PROBE_S, True
                elif not due:
                    with self._bus_lock:
                        self._probe_reqs = [t for t in self._probe_reqs if t > now]
        else:
            if self._last_probe_at is None or now - self._last_probe_at >= interval:
                due = True
            if req_due is not None and now >= req_due:
                due = True
        startup_check = False
        if self._startup_switch_pending:
            why = self._startup_switch_gate()
            if why is not None:
                self._end_startup_switch(why)
            else:
                while self._startup_switch_checks and now >= self._startup_switch_checks[0]:
                    self._startup_switch_checks.pop(0)
                    startup_check = True
        answered_on = False
        if (due or startup_check) and self._adapter_ready.is_set():
            with self._bus_lock:
                self._probe_reqs = [t for t in self._probe_reqs if t > now]
            self._last_probe_at = now
            answered_on = self._run_power_probe(fast, tv, pause_watch, recheck)
            now = time.monotonic()
            with self._bus_lock:
                tv = self._tv_power
                epoch = self._tv_on_epoch
        if startup_check and self._startup_switch_pending:
            self._finish_startup_check(answered_on)

        desired, why = self._mute_desired(tv, has_video, audio_only, now)
        retry_due = 0.0 < self._mute_retry_after <= now
        if kicked or retry_due or self._mute_startup_pending \
                or desired != self._last_mute_desired:
            self._last_mute_desired = desired
            self._reconcile_mute(desired, why, tv, epoch, now)

    def _run_power_probe(self, fast, tv, pause_watch, recheck=None):
        """Probe the TV's power (watchdog thread only: one probe in flight). One "on" answer
        proves on. "Off" needs two answers in a row and passes _commit_off_verdict. recheck =
        index of the re-check after an "off" verdict (0 = +3 s) this probe is, else None.
        Returns True only if a probe in this call answered "on" (the start-up switch needs a
        fresh answer, not a stored state)."""
        started = time.monotonic()
        if self._tv_alive_recent(started):
            return False  # the TV just talked to us, so it is on (held keys delay its reply)
        with self._bus_lock:
            displayed_at = self._displayed_at
        first = self._probe_power(_TV_REPLY_TIMEOUT_MS if fast else _TV_CONFIRM_TIMEOUT_MS)
        if first is None:
            self._note_unknown_probe()
            return False
        self._unknown_streak = 0
        if first:
            self._set_tv_power(True, "power status on")
            if recheck == 0:
                self._undo_wrong_off()
            return True
        if tv is False and not pause_watch:
            with self._bus_lock:
                self._off_confirmed_at = time.monotonic()
            if recheck is not None and self._off_since is not None \
                    and started - self._off_since <= _STAGE2_WINDOW_S:
                # stage 2: still off a few seconds after the change
                self._settle_tv_off(started, displayed_at)
            return False  # still off
        if self._power_watch_stop.is_set():
            return False  # stopping: no confirm probe (the kernel's wait can't be cut short)
        second = self._probe_power(_TV_CONFIRM_TIMEOUT_MS)
        if second is None:
            self._note_unknown_probe()
            return False
        if second:
            self._set_tv_power(True, "power status on")
            return True
        self._commit_off_verdict(started, displayed_at)
        return False

    # ------------------------------------------------------------- start-up switch
    def _startup_switch_gate(self, after_check=False):
        """While the start-up switch is pending (watchdog thread): None to go on, or why it ends
        now ("" = silently). Reads the input and power fresh: a pass's snapshot can be old.
        after_check: right after a start-up check. Only such a check ends it for "TV off": an
        older "off" may come from a TV still booting at Kodi start, which answers nothing for a
        few seconds."""
        if self._stopping or self._quitting:
            return ""
        if not self.startup_switch_if_on:
            return "skipped (switched off in the settings)"
        if self._read_gaming_property():
            return "skipped (gaming mode)"
        if self._follower_mode == _CEC_MODE:
            return "skipped (another CEC stack holds the device)"
        with self._bus_lock:
            displayed, tv = self._displayed_pa, self._tv_power
        if displayed == _DISPLAY_OFF or tv is False:
            return "TV is off -> leaving it off" if after_check else None
        if displayed is not None:
            return "not needed, the TV shows {0}".format(displayed)
        return None

    def _end_startup_switch(self, why):
        self._startup_switch_pending = False
        self._startup_switch_checks = []
        if why:
            self._log("start-up switch: " + why, force=True)

    def _finish_startup_check(self, answered_on):
        """After a start-up power check: switch the TV to Kodi if that check found it on and
        nothing has changed meanwhile; <Active Source> only, never a wake."""
        why = self._startup_switch_gate(after_check=True)
        if why is not None:
            self._end_startup_switch(why)
        elif answered_on and self._follower_mode == _CEC_MODE_EXCL:
            # (with the bus reader down, the TV's reaction would go unheard: next check)
            self._end_startup_switch("")
            self._fire("active_source", "start-up switch: TV is on, input unknown -> switching "
                       "it to Kodi (active source)")
            self._update_displayed(self.phys_addr, "self-claim", from_bus=False)
        elif not self._startup_switch_checks:
            self._end_startup_switch("no fresh \"on\" answer in {0} s -> giving up".format(
                _STARTUP_CHECK_MAX_S))

    def _note_unknown_probe(self):
        self._unknown_streak += 1
        if self._unknown_streak == _UNKNOWN_STREAK_MAX:
            self._log("TV power probes inconclusive {0} times in a row -> probing every {1}s"
                      .format(_UNKNOWN_STREAK_MAX, _TV_IDLE_PROBE_S), xbmc.LOGWARNING, force=True)

    def _commit_off_verdict(self, started, displayed_at):
        """Two probes found no power-status reply. Treat the TV as off unless it showed signs
        of life meanwhile, all in one _bus_lock section, so a message the follower records
        during the probes is never overwritten (2026-11-21 21:00:02). If a video plays and its
        TV-off choice isn't keep, the displayed input becomes "off" and stage 1 (pause) runs
        through _pause_eval (which also honours gaming mode). Stage 2 (stop, also of paused
        video) runs at the re-checks; it marks the input "off" itself when it acts."""
        has_video = xbmc.getCondVisibility("Player.HasVideo")
        paused = has_video and xbmc.getCondVisibility("Player.Paused")
        live = has_video and xbmc.getCondVisibility("Pvr.IsPlayingTv")
        choice = self._tv_off_choice(live) if has_video else _TV_OFF_KEEP
        now = time.monotonic()
        reason = None
        act = False
        prev_power = prev_pa = None
        with self._bus_lock:
            alive = self._tv_alive_at
            if alive is not None and (alive >= started or now - alive < _TV_KEY_ALIVE_S):
                reason = "the TV just sent a message"
            elif self._wake_sent_at is not None \
                    and now - self._wake_sent_at < _TV_WAKE_GRACE_S:
                reason = "the TV is still waking up"
            elif self._displayed_at != displayed_at:
                reason = "the TV changed input meanwhile"
            else:
                prev_power = self._tv_power
                self._tv_power = False
                self._off_confirmed_at = now
                prev_pa = self._displayed_pa
                prev_unheard = self._input_unheard
                act = choice != _TV_OFF_KEEP and not paused and prev_pa != _DISPLAY_OFF
                if act:
                    self._displayed_pa = _DISPLAY_OFF
                    self._displayed_at = now
                    self._bus_pa_at = now
        if reason:
            self._log("no power-status reply, but {0} -> not treating the TV as off"
                      .format(reason))
            return
        self._off_rechecks = [now + delay for delay in _TV_OFF_RECHECK_S]
        if prev_power is not False:
            self._off_since = now
        self._off_prev_pa = prev_pa if act else None
        self._off_prev_unheard = prev_unheard if act else 0.0
        if prev_power is not False:
            self._log("TV power: {0} -> off (no power-status reply)".format(
                _power_name(prev_power)), force=True)
        if act:
            self._log("TV is off while Kodi plays {0} -> {1}".format(
                "live TV" if live else "a video", _TV_OFF_NAMES[choice]), force=True)
            self._on_display_changed(prev_pa, _DISPLAY_OFF, "TV-off")

    def _probe_power(self, timeout_ms):
        """Ask the TV for its power status (watchdog thread only). True = on, False = off,
        None = unknown. In-process (kernel CEC_TRANSMIT) unless that hit a programming error,
        then through cec-ctl, as before 0.9.0."""
        if self._probe_fallback:
            return self._probe_power_cec_ctl(timeout_ms)
        return self._probe_power_inprocess(timeout_ms)

    def _probe_power_inprocess(self, timeout_ms):
        """What 'cec-ctl -s --to 0 --give-device-power-status --timeout N' does: read our
        logical address (none: unconfigured, no transmit), then one blocking transmit of
        <Give Device Power Status> waiting for <Report Power Status>, flags 0 (a reply is not
        copied to the follower, so it isn't taken for TV traffic)."""
        fd = self._probe_handle()
        if fd is None:
            return None
        laddrs = bytearray(_CEC_LOG_ADDRS_SIZE)
        msg = bytearray(_CEC_MSG_SIZE)
        try:
            _cec_ioctl(fd, CEC_ADAP_G_LOG_ADDRS, laddrs)
            if laddrs[7] == 0 or laddrs[0] == _CEC_LOG_ADDR_INVALID:
                self._log("TV power probe: adapter unconfigured", xbmc.LOGDEBUG)
                return None
            struct.pack_into("=II", msg, _CEC_MSG_LEN_OFF, 2, timeout_ms)
            msg[_CEC_MSG_OFF] = ((laddrs[0] & 0xF) << 4) | _LA_TV
            msg[_CEC_MSG_OFF + 1] = OP_GIVE_DEVICE_POWER_STATUS
            msg[_CEC_MSG_REPLY_OFF] = OP_REPORT_POWER_STATUS
            _cec_ioctl(fd, CEC_TRANSMIT, msg)
        except OSError as exc:
            return self._probe_failed(exc)
        self._probe_einval = 0
        result = _classify_power_msg(msg)
        if self.debug:
            tx_ts, rx_ts = struct.unpack_from("=QQ", msg, 0)
            self._log("TV power probe ({0} ms, in-process): {1}{2} (tx 0x{3:02x} rx 0x{4:02x})"
                      .format(timeout_ms, _power_name(result),
                              ", {0} ms".format((rx_ts - tx_ts) // 1000000)
                              if rx_ts > tx_ts else "",
                              msg[_CEC_MSG_TX_STATUS_OFF], msg[_CEC_MSG_RX_STATUS_OFF]),
                      xbmc.LOGDEBUG)
        return result

    def _probe_handle(self):
        """The probe's own handle (watchdog thread), (re)opened on first use, after a device
        error or a change of the device setting."""
        device = self.cec_device
        if self._probe_fd is not None and self._probe_fd_dev != device:
            self._close_probe_fd()
        if self._probe_fd is None:
            try:
                self._probe_fd = _cec_open(device)
            except OSError as exc:
                if exc.errno != self._probe_open_errno:
                    self._probe_open_errno = exc.errno
                    self._log("TV power probe: cannot open {0}: {1}".format(device, exc),
                              xbmc.LOGWARNING, force=True)
                return None
            self._probe_fd_dev = device
            self._probe_open_errno = None
            self._log("TV power probes run in-process on {0}".format(device), force=True)
        return self._probe_fd

    def _close_probe_fd(self):
        fd, self._probe_fd = self._probe_fd, None
        if fd is not None:
            try:
                _cec_close(fd)
            except OSError:
                pass

    def _probe_failed(self, exc):
        """A kernel call failed: unknown, as when cec-ctl's transmit fails. ENOTTY / EFAULT,
        or EINVAL three times in a row, mean the request itself is wrong for this kernel: log
        it once and use cec-ctl from now on. EINVAL alone is also a reconfigure race (our
        logical address changed between the two calls)."""
        err = exc.errno
        if err == errno.EINVAL:
            self._probe_einval += 1
        if err in (errno.ENOTTY, errno.EFAULT) or self._probe_einval >= 3:
            self._probe_fallback = True
            self._close_probe_fd()
            self._log("in-process TV power probe failed ({0}) -> using cec-ctl from now on"
                      .format(exc), xbmc.LOGERROR, force=True)
            return None
        if err in (errno.ENODEV, errno.EBADF, errno.EIO):
            self._close_probe_fd()  # the device went away: reopen at the next probe
        self._log("TV power probe: {0}".format(exc), xbmc.LOGDEBUG)
        return None

    def _probe_power_cec_ctl(self, timeout_ms):
        """The cec-ctl probe (before 0.9.0, now the fallback): see _classify_power_reply.
        -s skips cec-ctl's adapter info printout."""
        try:
            out = subprocess.run(
                [CEC_CTL, "-d", self.cec_device, "-s", "--to", "0",
                 "--give-device-power-status", "--timeout", str(timeout_ms)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=4, text=True, errors="replace", check=False).stdout
        except Exception as exc:
            self._log("TV power probe error: {0}".format(exc), xbmc.LOGWARNING)
            return None
        result = _classify_power_reply(out)
        if self.debug:
            match = _RESPONSE_TIME_RE.search(out or "")
            self._log("TV power probe ({0} ms): {1}{2}".format(
                timeout_ms, _power_name(result),
                ", {0} ms".format(match.group(1)) if match else ""), xbmc.LOGDEBUG)
        return result

    def _configure_adapter(self):
        """Claim the Playback logical address so the adapter stays configured and
        the follower can receive. Required now that Kodi's libCEC is disabled.

        This is the configuration the TV was verified to forward its remote keys to:
        CEC 2.0 with an OSD name and the RC-profile menu flags (SUBTITLE is only
        forwarded with these). --no-rc-passthrough stops the kernel from also turning
        the keys into keyboard events, which Kodi would read on top of our buttons."""
        try:
            result = subprocess.run(
                [CEC_CTL, "-d", self.cec_device, "--playback",
                 "--osd-name", _OSD_NAME, "--no-rc-passthrough",
                 "--rc-src-dev-root", "--rc-src-dev-setup", "--rc-src-contents",
                 "--rc-src-media-top", "--rc-src-media-context"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        except Exception as exc:
            self._log("adapter configure (cec-ctl --playback) failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            return False
        if result.returncode != 0:
            self._log("adapter configure (cec-ctl --playback) failed (exit {0})".format(
                result.returncode), xbmc.LOGWARNING, force=True)
            return False
        return True

    def _assert_phys_addr(self, fd):
        """Log the adapter's physical address; True if it has a valid one."""
        try:
            buf = bytearray(2)
            fcntl.ioctl(fd, CEC_ADAP_G_PHYS_ADDR, buf)
            pa = struct.unpack('=H', bytes(buf))[0]
            if pa == _INVALID_PA:
                self._log(
                    "WARNING: {0} reports physical address f.f.f.f (unconfigured); "
                    "CEC reception will NOT work on this device".format(self.cec_device),
                    xbmc.LOGERROR, force=True)
                return False
            self._log("CEC adapter physical address = {0}".format(_format_pa(pa)),
                      force=True)
            return True
        except Exception as exc:
            self._log("could not read physical address: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            return False

    @staticmethod
    def _try_exclusive(fd):
        """One exclusive-follower claim. False = another handle holds it (EBUSY)."""
        try:
            fcntl.ioctl(fd, CEC_S_MODE, struct.pack('=I', _CEC_MODE_EXCL))
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise
            return False
        return True

    def _claim_follower(self, fd):
        """Become the exclusive follower and return the mode set, or None if the add-on stops
        meanwhile. A busy device is retried for _CLAIM_RETRY_S: after an add-on update the old
        copy may still be letting go of it. If another CEC stack holds it for good (Kodi's own
        CEC Adapter / libCEC), warn and fall back to a non-exclusive follower; the adapter
        configuration is then left to that stack, since reconfiguring it underneath libCEC
        only makes the two fight."""
        if self._try_exclusive(fd):
            return _CEC_MODE_EXCL
        started = time.monotonic()
        self._log("{0} is busy -> retrying for up to {1:.0f} s (a previous copy of this add-on "
                  "may still be stopping)".format(self.cec_device, _CLAIM_RETRY_S), force=True)
        while time.monotonic() - started < _CLAIM_RETRY_S:
            if self._follower_stop.is_set() or self.waitForAbort(_CLAIM_RETRY_STEP_S):
                return None
            if self._try_exclusive(fd):
                self._log("{0} is free again after {1:.1f} s -> exclusive follower".format(
                    self.cec_device, time.monotonic() - started), force=True)
                return _CEC_MODE_EXCL
        fcntl.ioctl(fd, CEC_S_MODE, struct.pack('=I', _CEC_MODE))
        self._log("another CEC stack (Kodi's CEC Adapter?) holds {0}: TV remote, input "
                  "tracking and smart standby are OFF until it is disabled in Settings > "
                  "System > Input > Peripherals (both CEC Adapter entries)".format(
                      self.cec_device), xbmc.LOGERROR, force=True)
        if not self._busy_warned:
            self._busy_warned = True
            addon = xbmcaddon.Addon()
            xbmcgui.Dialog().notification(addon.getAddonInfo("name"),
                                          addon.getLocalizedString(30078),
                                          xbmcgui.NOTIFICATION_WARNING, 10000)
        return _CEC_MODE

    def _follower_supervisor(self):
        backoff = 1.0
        while not self._follower_stop.is_set() and not self.abortRequested():
            fd = None
            try:
                fd = os.open(self.cec_device, os.O_RDWR | os.O_NONBLOCK)
                mode = self._claim_follower(fd)
                if mode is None:
                    continue  # stopping during the claim: the finally closes the device
                configured = True
                if mode == _CEC_MODE_EXCL:
                    # Reconfiguring clears the logical address, which aborts a probe in
                    # flight: no probes until it is done.
                    self._adapter_ready.clear()
                    configured = self._configure_adapter()
                can_hear = self._assert_phys_addr(fd) and configured
                if not self._handover_checked:
                    # Before the follower counts as ready, so no power check runs in between.
                    self._handover_checked = True
                    self._adopt_handover(mode, can_hear)
                self._cec_fd = fd
                self._follower_mode = mode
                self._adapter_ready.set()
                self._log("CEC follower started on {0} (mode=0x{1:02x})".format(
                    self.cec_device, mode), force=True)
                self._request_probe()  # (re)learn the TV's power now
                self._start_handed_over_countdown()
                backoff = 1.0
                self._follower_loop(fd)
            except Exception as exc:
                self._log("CEC follower error: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)
            finally:
                # Not reading the bus: TV-on messages can't be seen until it is back.
                self._follower_mode = None
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                self._cec_fd = None
            if self._follower_stop.is_set() or self.abortRequested():
                break
            if self.waitForAbort(min(backoff, 30)):
                break
            backoff = min(backoff * 2, 30)
        self._log("CEC follower stopped", force=True)

    def _follower_loop(self, fd):
        while not self._follower_stop.is_set() and not self.abortRequested():
            waited_from = time.monotonic()
            try:
                ready, _, _ = select.select([fd], [], [], 1.0)
            except (OSError, ValueError):
                return
            if not ready:
                if self._follower_mode == _CEC_MODE_EXCL:
                    self._quiet_at = waited_from  # nothing arrived since then
                continue
            buf = bytearray(_CEC_MSG_SIZE)
            try:
                fcntl.ioctl(fd, CEC_RECEIVE, buf)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            self._handle_cec_msg(buf)

    def _handle_cec_msg(self, buf):
        length = struct.unpack_from('=I', buf, _CEC_MSG_LEN_OFF)[0]
        if length < 2:
            return
        msg = buf[_CEC_MSG_OFF:_CEC_MSG_OFF + length]
        initiator, destination = msg[0] >> 4, msg[0] & 0xF
        opcode = msg[1]
        if initiator == _LA_TV:
            self._note_tv_message(opcode, msg, length)
        if opcode in (OP_USER_CONTROL_PRESSED, OP_USER_CONTROL_RELEASED):
            if initiator == _LA_TV and opcode == OP_USER_CONTROL_PRESSED and length >= 3:
                self._note_key_shows_kodi()
                self._on_remote_key(msg[2])
            return
        if opcode == OP_GIVE_DEVICE_POWER_STATUS and destination != _LA_BROADCAST \
                and initiator != _LA_BROADCAST:
            # Kodi is running, so we are on. The TV asks when it (re)discovers us and only
            # forwards its remote keys to a device that answers.
            self._spawn([CEC_CTL, "-d", self.cec_device, "--to", str(initiator),
                         "--report-power-status", "pwr-state=on"],
                        "power status 'on' -> logical address {0}".format(initiator))
            return
        # NB: a <Standby> never pauses Kodi. One from the TV only brings a power check forward
        # (_note_tv_message; this TV sends one before it powers off, 2026-11-26 logs); one from
        # another device (e.g. the console going to standby as it loses the active-source
        # claim) is ignored here.
        if opcode == OP_ACTIVE_SOURCE and length >= 4:
            pa = (msg[2] << 8) | msg[3]
            name = 'ACTIVE_SOURCE' if initiator == _LA_TV \
                else 'ACTIVE_SOURCE (LA {0})'.format(initiator)
            if self._answer_predates_claim():
                self._log("bus: {0} {1} ignored: it answers the active-source question asked "
                          "before Kodi took the input".format(name, _format_pa(pa)), force=True)
                return
        elif opcode == OP_SET_STREAM_PATH and length >= 4:
            pa = (msg[2] << 8) | msg[3]
            name = 'SET_STREAM_PATH'
        elif opcode == OP_ROUTING_CHANGE and length >= 6:
            pa = (msg[4] << 8) | msg[5]   # new-phys-addr
            name = 'ROUTING_CHANGE from {0}'.format(_format_pa((msg[2] << 8) | msg[3]))
        else:
            return
        if pa == _INVALID_PA:
            return
        pa_str = _format_pa(pa)
        self._update_displayed(pa_str, name, from_bus=True)
        if opcode != OP_ACTIVE_SOURCE and pa_str == self.phys_addr:
            # The TV is switching to us: confirm with <Active Source> (CEC routing
            # control). The TV only forwards its remote keys to the active source.
            self._fire("active_source", "TV selected Kodi ({0}) -> active source".format(name))

    def _answer_predates_claim(self):
        """An <Active Source> arriving within the answer window of an active-source question
        that went out before the add-on's own latest input switch (e.g. a console answering
        just as the user comes back and Kodi takes the input): it answers the question, not
        our claim, which that device only heard afterwards."""
        now = time.monotonic()
        with self._bus_lock:
            asked, claimed = self._question_at, self._claim_at
        return asked is not None and claimed is not None and claimed >= asked \
            and now - asked < _PROBE_BUDGET_S

    def _note_tv_message(self, opcode, msg, length):
        """Power evidence from a message the TV (logical address 0) sent. Follower thread:
        records state only, never calls into Kodi."""
        name = _TV_ON_OPCODES.get(opcode)
        if name is not None:
            self._set_tv_power(True, name, alive=True)
            return
        if opcode == OP_GIVE_DEVICE_POWER_STATUS:
            return  # it polls the Pi in standby too: no evidence either way
        if opcode == OP_REPORT_POWER_STATUS and length >= 3:
            # A reply that came after cec-ctl stopped waiting lands here, as would a CEC 2.0
            # TV announcing a power change.
            state = msg[2]
            on = state in (0x00, 0x02)
            with self._bus_lock:
                believed_on = self._tv_power is True
            self._log("TV reported power status 0x{0:02x}".format(state),
                      xbmc.LOGDEBUG if on and believed_on else xbmc.LOGINFO)
            if on:
                self._set_tv_power(True, "TV reported power on", alive=True)
            else:
                self._request_probe(3.0)  # some TVs still answer "on" while shutting down
            return
        if opcode == OP_STANDBY:
            self._log("TV sent <Standby> -> checking its power")
            self._request_probe(3.0)
            return
        # Anything else while we think the TV is off: check (at most every _TV_IDLE_PROBE_S).
        now = time.monotonic()
        with self._bus_lock:
            believed_off = self._tv_power is False
        if believed_off and (self._last_tv_probe_req is None
                             or now - self._last_tv_probe_req >= _TV_IDLE_PROBE_S):
            self._last_tv_probe_req = now
            self._log("TV sent opcode 0x{0:02x} while believed off -> checking its power"
                      .format(opcode))
            self._request_probe()

    # ------------------------------------------------------------ active-source probe
    def _start_probe_loop(self):
        if not self.standby_probe_active_source:
            return
        if self.standby_periodic_probe_s <= 0:
            return
        with self._state_lock:
            if self._probe_thread is not None and self._probe_thread.is_alive():
                return
            # Each loop gets its own stop event: a new start can never revive an old loop
            # that is still finishing its last wait.
            stop = threading.Event()
            self._probe_stop = stop
            self._probe_thread = threading.Thread(
                target=self._periodic_probe_loop, args=(stop,), daemon=True)
            self._probe_thread.start()
        self._log("periodic probe loop started (every {0}s)".format(
            self.standby_periodic_probe_s))

    def _stop_probe_loop(self):
        """Signal the loop and return at once (often on Kodi's callback thread, e.g. when the
        screensaver closes and the TV must wake): the loop ends within a 1 s wait slice."""
        with self._state_lock:
            thread = self._probe_thread
            self._probe_thread = None
            self._probe_stop.set()
        if thread is not None and thread.is_alive():
            self._log("periodic probe loop stopping")

    def _probe_wait(self, stop, seconds):
        """Sleep up to `seconds` in 1 s slices: Kodi's waitForAbort can't be woken by our stop
        event. True = the loop was stopped or Kodi is shutting down."""
        end = time.monotonic() + seconds
        while not stop.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return False
            if self.waitForAbort(min(1.0, remaining)):
                return True
        return True

    def _periodic_probe_loop(self, stop):
        # Rounds are skipped while the TV is believed off (nobody would answer for it); checked
        # every round, since the TV may come on during the countdown.
        try:
            if not self._tv_believed_off():
                self._probe_active_source(stop=stop)
        except Exception as exc:
            self._log("periodic probe exception: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
        while not stop.is_set():
            interval = max(1, int(self.standby_periodic_probe_s))
            if self._probe_wait(stop, interval):
                return
            if self._tv_believed_off():
                self._log("periodic probe skipped: the TV is off", xbmc.LOGDEBUG)
                continue
            try:
                self._probe_active_source(stop=stop)
            except Exception as exc:
                self._log("periodic probe exception: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)

    def _probe_active_source(self, budget_s=_PROBE_BUDGET_S, stop=None):
        """Broadcast REQUEST_ACTIVE_SOURCE; the active source (if any) replies and
        the follower records it. cec-ctl sends it without waiting for the reply ("-n" first),
        so the answer is an ordinary broadcast the follower receives. Best-effort: confirms
        'another source is active'; cannot positively confirm us (nobody answers for Kodi).
        stop: the periodic loop's stop event (the wait ends early when it is set)."""
        if stop is not None and stop.is_set():
            return
        probe_start = time.monotonic()
        with self._bus_lock:
            self._question_at = probe_start
        self._fire("request_active_source", "probe: REQUEST_ACTIVE_SOURCE broadcast")
        deadline = probe_start + budget_s
        while time.monotonic() < deadline:
            if self.waitForAbort(_PROBE_POLL_S) or (stop is not None and stop.is_set()):
                return
            with self._bus_lock:
                last_at = self._bus_pa_at
                last_pa = self._displayed_pa
            if last_at is not None and last_at > probe_start:
                self._log("probe: fresh observation phys-addr={0} dt={1:.0f}ms".format(
                    last_pa, (last_at - probe_start) * 1000))
                return
        self._log("probe: no fresh observation within {0:.1f}s".format(budget_s))

    # ----------------------------------------------------------------- standby logic
    def _delayed_standby(self):
        try:
            self._evaluate_and_fire_standby()
        finally:
            self._stop_probe_loop()

    def _evaluate_and_fire_standby(self):
        if self._read_gaming_property():
            self._log("standby decision: SUPPRESS_GAMING (gaming-mode property set)",
                      force=True)
            return
        if not xbmc.getCondVisibility("System.ScreenSaverActive"):
            self._log("standby decision: SUPPRESS_DEACTIVATED "
                      "(screensaver no longer active)")
            return
        if self._tv_off_confirmed_recently():
            self._log("standby decision: SKIP_TV_OFF (a check found the TV off within {0}s)"
                      .format(_OFF_FRESH_S), force=True)
            return

        if self.standby_only_if_active:
            if self.standby_probe_active_source:
                self._probe_active_source()

            if self._read_gaming_property():
                self._log("standby decision: SUPPRESS_GAMING "
                          "(gaming-mode toggled during probe wait)", force=True)
                return
            if not xbmc.getCondVisibility("System.ScreenSaverActive"):
                self._log("standby decision: SUPPRESS_DEACTIVATED "
                          "(screensaver dismissed during probe wait)")
                return

            with self._bus_lock:
                displayed = self._displayed_pa

            if displayed is None:
                if self.standby_on_unknown_state:
                    self._log("standby decision: FIRE (state=unknown, policy=permissive)",
                              force=True)
                else:
                    self._log(
                        "standby decision: SUPPRESS_UNKNOWN (no known displayed source; "
                        "enable 'Send standby when active source is unknown' to override)",
                        force=True)
                    return
            elif displayed != self.phys_addr:
                self._log("standby decision: SUPPRESS_OTHER_ACTIVE "
                          "(displayed source is {0}, not us {1})".format(
                              displayed, self.phys_addr), force=True)
                return
            else:
                self._log("standby decision: FIRE "
                          "(displayed source confirms self phys-addr={0})".format(
                              displayed), force=True)

        self._fire(
            "standby",
            "screensaver still active after {0} min -> TV standby".format(
                self.standby_delay_min),
        )
        self._request_probe(_STANDBY_CONFIRM_S)  # confirm it went off (mutes Kodi then)

    def _schedule_standby(self, delay_secs):
        self._cancel_standby_timer()
        self._standby_cancel.clear()
        with self._lock:
            self._standby_due = time.monotonic() + max(0, delay_secs)
            self._standby_thread = threading.Thread(
                target=self._standby_worker, args=(delay_secs,), daemon=True)
            self._standby_thread.start()

    def _standby_worker(self, delay_secs):
        end = time.monotonic() + max(0, delay_secs)
        while time.monotonic() < end:
            wait = min(1.0, end - time.monotonic())
            if self._standby_cancel.wait(timeout=wait):
                return
            if self.abortRequested():
                return
        if self._standby_cancel.is_set() or self.abortRequested():
            return
        with self._lock:
            self._standby_thread = None
            self._standby_due = None  # deciding now: never handed over (one standby a session)
        self._delayed_standby()

    def _cancel_standby_timer(self):
        self._standby_cancel.set()
        with self._lock:
            thread = self._standby_thread
            self._standby_thread = None
            self._standby_due = None
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2)
            self._log("standby timer cancelled")
        self._stop_probe_loop()

    # ------------------------------------------------------------ screensaver hooks
    def onScreensaverActivated(self):
        self._cancel_standby_timer()
        with self._state_lock:
            self._own_stop_token = None  # a later close is not caused by an earlier stop
        if not self.standby_enabled:
            self._log("screensaver activated; TV standby disabled in settings")
            return

        with self._state_lock:
            self._screensaver_activated_at = time.monotonic()

        delay_secs = max(0, self.standby_delay_min) * 60
        if delay_secs == 0:
            self._log("screensaver activated -> immediate standby evaluation (no delay)")
            try:
                self._evaluate_and_fire_standby()
            except Exception as exc:
                self._log("immediate standby eval failed: {0}".format(exc),
                          xbmc.LOGERROR, force=True)
            return

        self._schedule_standby(delay_secs)
        self._log("screensaver activated -> TV standby scheduled in {0} min".format(
            self.standby_delay_min))
        self._start_probe_loop()

    def onScreensaverDeactivated(self):
        self._cancel_standby_timer()
        if self._quitting:
            return  # Kodi closes the screensaver while it quits: don't turn the TV on for that
        tv_off = self._tv_believed_off()
        if tv_off:
            self._request_probe()
        if self._take_own_stop_token():
            # Every Kodi stop closes the screensaver; ours, with the TV off, is no "user back".
            self._log("screensaver closed by our own stop while the TV is off -> leaving the "
                      "TV off", force=True)
            return
        if not self.wake_enabled:
            self._log("screensaver dismissed; TV wake disabled in settings")
            return
        if tv_off and self._music_keeps_tv_off_mode() and self._screensaver_skips_audio():
            # With "disable screensaver for audio" Kodi never runs the screensaver during
            # music, so music starting is what closed it: keep the TV off, as the user chose.
            if not xbmc.getCondVisibility("Player.HasVideo"):
                if xbmc.getCondVisibility("Player.HasAudio"):
                    self._log("screensaver closed by music while the TV is off -> leaving the "
                              "TV off", force=True)
                    return
                # Kodi closes the screensaver as soon as playback is asked for, often before
                # a player exists (AirPlay and some DLNA apps send "stop" first; a plugin may
                # still be resolving): wake the TV only once it is clear this isn't music.
                with self._bus_lock:
                    self._wake_pending_since = time.monotonic()
                self._log("screensaver closed with the TV off -> waking it unless music "
                          "starts", force=True)
                self._kick_watch()
                return
        self._wake_tv("screensaver dismissed -> TV wake", self.wake_active_source)

    def _wake_tv(self, label, switch_input=True):
        """<Image View On> (+ <Active Source> and a self-claim): turn the TV on to Kodi."""
        self._mark_wake_sent()
        self._fire("image_view_on", label)
        if switch_input:
            self._fire("active_source", "  + active source (HDMI input switch)")
            self._update_displayed(self.phys_addr, "self-claim", from_bus=False)

    def _settle_pending_wake(self, waited, tv, has_media, has_video, audio_only):
        """Watchdog: the screensaver closed while something was opening with the TV off."""
        if audio_only:
            verdict = None
        elif has_video:
            verdict = "video started"  # show it, as a screensaver wake always did
        elif waited >= _WAKE_DEFER_MAX_S:
            verdict = "nothing started"
        elif waited >= _WAKE_DEFER_MIN_S and not has_media and not self._playback_opening():
            verdict = "nothing is playing"
        else:
            return  # still opening
        if verdict and verdict != "video started" and self._music_loaded():
            verdict = None  # music opened between the checks above
        if verdict is None:
            self._log("it is music -> leaving the TV off", force=True)
        elif verdict != "video started" and tv:
            verdict = None  # switched on meanwhile (maybe to another input): leave it be
        with self._bus_lock:
            self._wake_pending_since = None
        if verdict and not (self._stopping or self._quitting):
            self._wake_tv("screensaver dismissed ({0}) -> TV wake".format(verdict),
                          self.wake_active_source)

    def _tv_believed_off(self):
        with self._bus_lock:
            return self._tv_power is False

    def _tv_off_confirmed_recently(self):
        with self._bus_lock:
            at = self._off_confirmed_at if self._tv_power is False else None
        return at is not None and time.monotonic() - at <= _OFF_FRESH_S

    def _music_keeps_tv_off_mode(self):
        """The user keeps music audible while the TV is off; music then doesn't turn it on."""
        return self.mute_on_tv_off and self.mute_keep_music \
            and self._follower_mode == _CEC_MODE_EXCL

    def _music_loaded(self):
        return xbmc.getCondVisibility("Player.HasAudio") \
            and not xbmc.getCondVisibility("Player.HasVideo")

    @staticmethod
    def _playback_opening():
        """Playback was asked for but its streams aren't open yet (a plugin resolving behind
        the busy dialog, or a stream player still starting)."""
        if xbmc.getCondVisibility("Player.HasMedia"):
            return not xbmc.getCondVisibility("Player.HasVideo") \
                and not xbmc.getCondVisibility("Player.HasAudio")
        return xbmc.getCondVisibility("Window.IsActive(busydialog)") \
            or xbmc.getCondVisibility("Window.IsActive(busydialognocancel)")

    def _screensaver_skips_audio(self):
        """Kodi's "disable screensaver for audio" (screensaver.disableforaudio, default on)."""
        try:
            return bool(self._jsonrpc("Settings.GetSettingValue",
                                      {"setting": "screensaver.disableforaudio"})["value"])
        except Exception as exc:
            self._log("reading screensaver.disableforaudio failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            return False

    # ------------------------------------------------------ pause on input switch
    def _schedule_pause_eval(self, pa_str):
        # Every displayed-input change: the input-switch setting only gates _maybe_pause, so
        # TV-off actions and the return to Kodi work with it off too.
        if self._stopping:
            return
        debounce = max(0, self.input_switch_debounce_ms) / 1000.0
        with self._pause_lock:
            self._pending_pa = pa_str
            if self._pause_timer is not None:
                self._pause_timer.cancel()
            self._pause_timer = threading.Timer(debounce, self._pause_eval)
            self._pause_timer.daemon = True
            self._pause_timer.start()

    def _pause_eval(self):
        with self._eval_lock:
            with self._pause_lock:
                pa_str = self._pending_pa
                if pa_str == self._acted_pa:
                    return
                self._acted_pa = pa_str
            if self._stopping or self.abortRequested():
                return  # Player.PlayPause waits on Kodi's main thread, busy while Kodi stops us
            try:
                if pa_str == self.phys_addr:
                    self._maybe_resume()
                elif pa_str == _DISPLAY_OFF:
                    self._tv_off_stage1()
                elif pa_str is not None:
                    self._maybe_pause(pa_str)
            except Exception as exc:
                self._log("pause/resume eval failed: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)

    def _maybe_pause(self, pa_str):
        """The TV switched to another input (pause timer thread)."""
        if not self.pause_on_input_switch or self._read_gaming_property():
            return
        if not xbmc.getCondVisibility("Player.HasVideo") \
                or xbmc.getCondVisibility("Player.Paused"):
            return
        item = self._video_item()
        if item is None or item.paused:
            return
        if self._pause_player(item):
            self._we_paused = True
            self._log("input switched to {0} -> pause Kodi playback".format(pa_str), force=True)
        else:
            self._log("input switched to {0}, but {1} can't be paused -> it keeps playing"
                      .format(pa_str, self._item_name(item)), force=True)

    def _maybe_resume(self):
        """The TV shows Kodi's input again (pause timer thread): tune in a live channel the
        add-on stopped, or resume the add-on's own pause."""
        with self._pause_lock:
            channel, self._retune_channel = self._retune_channel, None
        if channel is not None:
            self._we_paused = False
            self._retune(channel)
            return
        if not self.pause_resume_on_return:
            self._we_paused = False
            return
        if self._we_paused and xbmc.getCondVisibility("Player.Paused"):
            item = self._video_item()
            if item is not None:
                try:
                    self._jsonrpc("Player.PlayPause", {"playerid": item.playerid, "play": True})
                except Exception as exc:
                    self._log("resume failed: {0}".format(exc), xbmc.LOGWARNING, force=True)
                else:
                    self._log("input returned to Kodi -> resume playback", force=True)
        self._we_paused = False

    # --------------------------------------------------------------- TV-off action
    def _tv_off_choice(self, live):
        return self.tv_off_livetv if live else self.tv_off_video

    def _tv_off_acts(self):
        return self.tv_off_video != _TV_OFF_KEEP or self.tv_off_livetv != _TV_OFF_KEEP

    def _tv_off_blocked(self):
        # abortRequested: Kodi is stopping the add-on (its main thread waits for it), so no
        # Player.PlayPause or Player.Open, which can wait on that thread.
        return self._stopping or self._quitting or self.abortRequested() \
            or self._read_gaming_property()

    def _video_item(self):
        """The video Kodi has loaded (JSON-RPC), or None."""
        try:
            players = self._jsonrpc("Player.GetActivePlayers", {})
        except Exception as exc:
            self._log("reading the active player failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            return None
        playerid = next((p.get("playerid") for p in players if p.get("type") == "video"), None)
        if playerid is None:
            return None
        try:
            item = self._jsonrpc("Player.GetItem", {"playerid": playerid}).get("item") or {}
        except Exception as exc:
            self._log("reading the playing item failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            item = {}
        live = item.get("type") == "channel"
        channel = item.get("id") if live and isinstance(item.get("id"), int) else None
        return _VideoItem(playerid, live, channel, xbmc.getCondVisibility("Player.Paused"))

    @staticmethod
    def _item_name(item):
        if item.live:
            return "live TV channel {0}".format(item.channel) if item.channel is not None \
                else "live TV"
        return "the video"

    def _pause_player(self, item):
        """Pause through JSON-RPC (idempotent, releases Python's lock). False if the stream
        can't be paused (Player.PauseEnabled) or Kodi refused."""
        if not xbmc.getCondVisibility("Player.PauseEnabled"):
            return False
        try:
            self._jsonrpc("Player.PlayPause", {"playerid": item.playerid, "play": False})
        except Exception as exc:
            self._log("pause failed: {0}".format(exc), xbmc.LOGWARNING, force=True)
            return False
        return True

    def _stop_player(self, item, retune):
        """Stop through JSON-RPC. retune: tune this live channel in again when the TV is back
        on Kodi. Kodi's stop closes the screensaver: with the TV off that close is ours, so
        onScreensaverDeactivated must not wake the TV for it (one-shot token)."""
        if not xbmc.getCondVisibility("Player.HasVideo"):
            return  # it ended meanwhile (Kodi would still accept the stop): nothing to do
        channel = item.channel if retune else None
        with self._pause_lock:
            self._retune_channel = channel
        if xbmc.getCondVisibility("System.ScreenSaverActive") and self._tv_believed_off():
            with self._state_lock:
                self._own_stop_token = time.monotonic() + _OWN_STOP_TOKEN_S
        try:
            self._jsonrpc("Player.Stop", {"playerid": item.playerid})
        except Exception as exc:
            with self._state_lock:
                self._own_stop_token = None
            with self._pause_lock:
                self._retune_channel = None
            self._log("stop failed: {0}".format(exc), xbmc.LOGWARNING, force=True)
            return
        self._we_paused = False
        self._log("TV still off -> stopped {0}{1}".format(
            self._item_name(item),
            "; it tunes in again when the TV is back on Kodi" if channel is not None else ""),
            force=True)

    def _tv_off_stage1(self):
        """Stage 1 (pause timer thread): the TV just went off. Every choice but keep pauses
        what plays; a stream that can't be paused keeps playing until stage 2."""
        if self._tv_off_blocked():
            return
        if not self._tv_believed_off():
            self._log("the TV is on again -> not pausing", xbmc.LOGDEBUG)
            return  # a late answer proved it on during the debounce: nothing to pause
        item = self._video_item()
        if item is None or item.paused:
            return
        choice = self._tv_off_choice(item.live)
        if choice == _TV_OFF_KEEP:
            return
        if self._pause_player(item):
            self._we_paused = True
            self._log("TV off -> paused {0}".format(self._item_name(item)), force=True)
        else:
            self._log("TV off, but {0} can't be paused -> stopping it if the TV is still off "
                      "in a few seconds".format(self._item_name(item)), force=True)

    def _settle_tv_off(self, started, displayed_at):
        """Stage 2 (watchdog): a re-check a few seconds after a real change to "off" still
        finds the TV off. The stop choices stop the video, paused or not; anything that
        started since the verdict (PseudoTV's next programme) gets its choice too. The probe
        only proves silence: the verdict's checks run again first (_stage2_veto)."""
        if self._tv_off_blocked():
            return
        with self._bus_lock:
            reason = self._stage2_veto(started, displayed_at, time.monotonic())
        if reason:
            self._log("still no power-status reply, but {0} -> leaving playback alone"
                      .format(reason), force=True)
            return
        item = self._video_item()
        if item is None:
            return
        choice = self._tv_off_choice(item.live)
        if choice == _TV_OFF_KEEP:
            return
        if choice == _TV_OFF_PAUSE:
            if item.paused:
                return
            if not self._mark_tv_off_acted(started, displayed_at):
                return
            if self._pause_player(item):
                self._we_paused = True
                self._log("TV still off -> paused {0}".format(self._item_name(item)),
                          force=True)
                return
            retune = item.live  # can't pause: stop instead, live TV tunes in again on return
        else:
            retune = item.live and choice == _TV_OFF_STOP_RETUNE
            if not self._mark_tv_off_acted(started, displayed_at):
                return
        self._stop_player(item, retune)

    def _stage2_veto(self, started, displayed_at, now):
        """Call under _bus_lock: why stage 2 must not act although its probe got no reply
        (the same checks as _commit_off_verdict), or None. The TV broadcasts its routing
        while it boots and answers power queries only later (2026-11-21 21:00:02)."""
        if self._tv_power is not False:
            return "the TV is on again"
        alive = self._tv_alive_at
        if alive is not None and (alive >= started or now - alive < _TV_KEY_ALIVE_S):
            return "the TV just sent a message"
        if self._wake_sent_at is not None and now - self._wake_sent_at < _TV_WAKE_GRACE_S:
            return "the TV is waking up"
        if self._displayed_at != displayed_at:
            return "the TV changed input meanwhile"
        if self._displayed_pa != _DISPLAY_OFF and self._off_since is not None \
                and self._displayed_at is not None and self._displayed_at > self._off_since:
            return "an input was reported after the TV went off"
        return None

    def _mark_tv_off_acted(self, started, displayed_at):
        """Stage 2 is about to act: record the input as "off" (as the verdict does when it
        acts), so the return to Kodi resumes / tunes in. The vetoes are checked again in the
        same _bus_lock section, so a message that came in meanwhile is never overwritten.
        False = vetoed, do nothing."""
        now = time.monotonic()
        with self._bus_lock:
            reason = self._stage2_veto(started, displayed_at, now)
            prev = self._displayed_pa
            if reason is None and prev != _DISPLAY_OFF:
                self._displayed_pa = _DISPLAY_OFF
                self._displayed_at = now
                self._bus_pa_at = now
        if reason:
            self._log("still no power-status reply, but {0} -> leaving playback alone"
                      .format(reason), force=True)
            return False
        if prev != _DISPLAY_OFF:
            with self._pause_lock:
                # Never swallow an evaluation the follower scheduled after our mark (the TV
                # came back): it then compares against "off" and still resumes / tunes in.
                if self._pending_pa == self._acted_pa:
                    self._pending_pa = _DISPLAY_OFF
                self._acted_pa = _DISPLAY_OFF
            self._log("bus: TV-off -> active source = {0} (was {1})".format(
                _DISPLAY_OFF, prev or "none"), force=True)
        return True

    def _undo_wrong_off(self):
        """Watchdog: the TV proved it is on by the +3 s re-check after an acting "off" verdict
        (that re-check's probe, or a late power report / requested check before it), with no
        input message since. The TV never went off: put its input back, which resumes our
        pause (when the input was Kodi's). Later than that, a real off-and-on is plausible
        (the TV boots for 1-6 s) and its own messages decide."""
        prev, self._off_prev_pa = self._off_prev_pa, None
        unheard, self._off_prev_unheard = self._off_prev_unheard, 0.0
        self._off_since = None
        if prev is None or prev == _DISPLAY_OFF:
            return
        with self._bus_lock:
            still_off = self._displayed_pa == _DISPLAY_OFF
        if still_off:
            self._log("the TV answered right after an \"off\" reading -> it never went off, "
                      "back to {0}".format(prev), force=True)
            self._update_displayed(prev, "TV still on (wrong off)", from_bus=False,
                                   unheard=unheard)

    def _forget_leftover_off(self):
        """Watchdog: the TV has been on a while but never said which input it shows. Stop
        treating it as "off" (silently: no pause or resume), so the next TV-off is acted on."""
        with self._bus_lock:
            if self._displayed_pa != _DISPLAY_OFF:
                return
            self._displayed_pa = None
            self._displayed_at = time.monotonic()
        with self._pause_lock:
            if self._acted_pa == _DISPLAY_OFF:
                self._acted_pa = None
        self._log("the TV is on but hasn't said which input it shows -> input unknown",
                  force=True)

    def _note_key_shows_kodi(self):
        """Follower thread: the TV only forwards remote keys to the input it shows. If that
        input was "off" or unknown, it is Kodi's (a pending resume or tune-in then runs)."""
        with self._bus_lock:
            displayed = self._displayed_pa
            if displayed == self.phys_addr:
                self._input_unheard = 0.0  # confirmed by the TV itself
        if displayed is None or displayed == _DISPLAY_OFF:
            self._update_displayed(self.phys_addr, "TV remote key", from_bus=True)

    def _retune(self, channel):
        """Tune in the live channel the add-on stopped when the TV went off (once)."""
        if self._tv_off_blocked():
            self._log("not tuning in channel {0} again (gaming mode or stopping)"
                      .format(channel), force=True)
            return
        if xbmc.getCondVisibility("Player.HasMedia") or self._playback_opening():
            self._log("TV back on Kodi, but something else plays or is starting -> not "
                      "tuning in channel {0}".format(channel), force=True)
            return
        try:
            self._jsonrpc("Player.Open", {"item": {"channelid": channel}})
        except Exception as exc:
            self._log("tuning in channel {0} again failed: {1}".format(channel, exc),
                      xbmc.LOGWARNING, force=True)
            return
        self._log("TV back on Kodi -> tuning in live TV channel {0} again".format(channel),
                  force=True)
        with self._pause_lock:
            self._retune_check = (channel, time.monotonic() + _RETUNE_START_S)

    def _check_retune_started(self, now, live):
        """Watchdog: a channel tuned in again that hasn't started playing within
        _RETUNE_START_S is logged once (for example a stream add-on that failed). Log only."""
        with self._pause_lock:
            check = self._retune_check
            if check is None or now < check[1]:
                return
            self._retune_check = None
        if live or self._stopping or self._quitting or self.abortRequested():
            return
        self._log("tune-in of live TV channel {0} didn't start within {1} s (Kodi isn't "
                  "playing it; the channel's add-on or stream may have failed)".format(
                      check[0], _RETUNE_START_S), xbmc.LOGWARNING, force=True)

    def _take_own_stop_token(self):
        with self._state_lock:
            token, self._own_stop_token = self._own_stop_token, None
        return token is not None and time.monotonic() < token

    def _on_playback_started(self):
        # Something new plays: a pending "tune in again" or "resume our pause" is obsolete,
        # and a tune-in that was waiting to start has started (or been replaced).
        with self._pause_lock:
            self._retune_channel = None
            self._retune_check = None
        self._we_paused = False
        # New playback: re-evaluate the mute. If we think the TV is off, check now so a wrong
        # "off" can't keep a video silent - not for kept music, whose mute comes off anyway.
        if self._tv_believed_off() and not (self._music_keeps_tv_off_mode()
                                            and self._music_loaded()):
            self._request_probe()
        self._kick_watch()

    def _on_playback_resumed(self):
        # Kodi playback was un-paused. The user is now driving playback, so we no
        # longer "own" any pause. If the TV is currently on another input, or known to be
        # off, pull it back to Kodi (One Touch Play) so resuming actually shows Kodi.
        self._we_paused = False
        with self._bus_lock:
            displayed = self._displayed_pa
            tv_off = self._tv_power is False
            waking = self._wake_sent_at is not None \
                and time.monotonic() - self._wake_sent_at < _TV_WAKE_GRACE_S
        music = self._music_keeps_tv_off_mode() and self._music_loaded()
        if tv_off and not music:
            self._request_probe()
        self._kick_watch()
        if not self.switch_source_on_resume:
            return
        if displayed == self.phys_addr and not tv_off:
            return
        if waking:
            return  # we just woke it (e.g. our own resume after the screensaver closed)
        if tv_off and music:
            self._log("music resumed while the TV is off -> leaving the TV off", force=True)
            return
        self._mark_wake_sent()
        self._fire("image_view_on", "playback resumed -> wake/select TV")
        self._fire("active_source", "  + switch TV to Kodi (active source)")
        self._update_displayed(self.phys_addr, "self-claim", from_bus=False)

    def _stop_pause_timer(self):
        with self._pause_lock:
            if self._pause_timer is not None:
                self._pause_timer.cancel()
                self._pause_timer = None

    # ---------------------------------------------------------- TV remote passthrough
    def _on_remote_key(self, code):
        """A key the TV forwarded; it only does so while it shows Kodi's input."""
        if code in _POWER_KEYS:
            return
        entry = _REMOTE_KEYS.get(code)
        if entry is None:
            self._log("remote: unmapped TV key 0x{0:02x} ignored".format(code))
            return
        button, group = entry
        if code == self.speaker_wake_code:
            self._track_wake_hold(button, group)
        elif self._remote_allowed(group):
            self._send_button(button)

    def _remote_allowed(self, group):
        return self.remote_enabled and (group is None or group in self.remote_groups)

    def _send_button(self, button):
        resp = xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "Input.ButtonEvent",
            "params": {"button": button, "keymap": "R1"}}))
        if '"error"' in resp:
            self._log("remote: Input.ButtonEvent {0!r} failed: {1}".format(button, resp),
                      xbmc.LOGWARNING, force=True)
        else:
            self._log("remote: TV key -> {0}".format(button), xbmc.LOGDEBUG)

    def _track_wake_hold(self, button, group):
        """The speaker-wake key: holding it (repeats for _HOLD_S) starts the boost; a tap
        is sent on as the normal button once no repeat followed within _HOLD_GAP_S."""
        now = time.monotonic()
        start_boost = False
        with self._remote_lock:
            if self._hold_last is None or now - self._hold_last > _HOLD_GAP_S:
                self._hold_start = now
                self._hold_fired = False
            self._hold_last = now
            if self._tap_timer is not None:
                self._tap_timer.cancel()
                self._tap_timer = None
            if self._hold_fired:
                return
            if now - self._hold_start >= _HOLD_S:
                self._hold_fired = start_boost = True
            elif self._remote_allowed(group):
                self._tap_timer = threading.Timer(_HOLD_GAP_S, self._send_tap, (button,))
                self._tap_timer.daemon = True
                self._tap_timer.start()
        if start_boost:
            # Not on the CEC follower thread: the boost changes Kodi's mute, which waits for
            # Kodi's GUI thread.
            threading.Thread(target=self._start_speaker_wake,
                             args=("held {0} key".format(button),), daemon=True).start()

    def _send_tap(self, button):
        with self._remote_lock:
            if self._tap_timer is threading.current_thread():
                self._tap_timer = None
        self._send_button(button)

    def _stop_remote(self):
        with self._remote_lock:
            if self._tap_timer is not None:
                self._tap_timer.cancel()
                self._tap_timer = None

    # --------------------------------------------------------------------- speaker wake
    def onNotification(self, sender, method, data):
        # RunScript(service.cec.power, speakers=wake), or JSON-RPC JSONRPC.NotifyAll with
        # sender "service.cec.power" and message "speakers_wake" (UC Remote 3, Home Assistant).
        if sender == _ADDON_ID and method == "Other." + _NOTIFY_SPEAKERS_WAKE:
            self._start_speaker_wake("notification")
        elif sender == "xbmc" and method == "Application.OnVolumeChanged":
            # Someone (maybe us) changed volume or mute: the watchdog re-reads the real state.
            # The payload is not used: its "muted" is Kodi's internal flag, which can differ
            # from what is audible after a restart (see _startup_mute_check).
            self._kick_watch()
        elif sender == "xbmc" and method == "System.OnQuit":
            # Kodi has saved its settings (mute included) or is about to, and drops mute
            # changes from now on.
            self._quitting = True

    def _jsonrpc(self, method, params):
        resp = json.loads(xbmc.executeJSONRPC(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})))
        if "error" in resp:
            raise RuntimeError("{0}: {1}".format(method, resp["error"]))
        return resp["result"]

    def _volume_state(self):
        state = self._jsonrpc("Application.GetProperties",
                              {"properties": ["volume", "muted"]})
        return state["volume"], state["muted"]

    def _start_speaker_wake(self, reason):
        """Kodi volume to 100% (unmuted) for speaker_wake_seconds, so external speakers
        that sleep on silence wake up. A new trigger during a boost extends it."""
        with self._wake_lock:
            self._wake_until = time.monotonic() + self.speaker_wake_seconds
            if self._wake_thread is not None:
                self._log("speaker wake: extended ({0})".format(reason))
                return
            try:
                self._wake_prior = self._volume_state()
                if self._wake_prior[1]:
                    self._set_mute(False)
                self._jsonrpc("Application.SetVolume", {"volume": _BOOST_VOLUME})
            except Exception as exc:
                self._log("speaker wake failed: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)
                self._finish_speaker_wake()
                return
            self._wake_thread = threading.Thread(
                target=self._speaker_wake_worker, daemon=True)
            self._wake_thread.start()
            self._log("speaker wake ({0}): volume {1} -> {2} for {3}s".format(
                reason, self._wake_prior[0], _BOOST_VOLUME, self.speaker_wake_seconds),
                force=True)

    def _speaker_wake_worker(self):
        while True:
            with self._wake_lock:
                left = self._wake_until - time.monotonic()
                if left <= 0:
                    self._finish_speaker_wake()
                    return
            if self.waitForAbort(min(left, 0.5)):
                # The add-on is stopping: restore now. (When Kodi itself quits it has already
                # saved its settings at this point, so a boost cut short by quitting Kodi is
                # saved at 100% - see CHANGELOG.)
                with self._wake_lock:
                    self._finish_speaker_wake()
                return

    def _finish_speaker_wake(self):
        """Restore the volume and mute from before the boost (call with _wake_lock
        held). A volume someone changed during the boost is kept."""
        prior, self._wake_prior = self._wake_prior, None
        self._wake_thread = None
        if prior is None:
            return
        volume, muted = prior
        try:
            now_volume, now_muted = self._volume_state()
            if now_volume == _BOOST_VOLUME:
                self._jsonrpc("Application.SetVolume", {"volume": volume})
                self._log("speaker wake: volume back to {0}".format(volume), force=True)
            else:
                self._log("speaker wake: volume changed to {0} during the boost; "
                          "keeping it".format(now_volume), force=True)
            # Stopping: _release_mute_on_stop gives this add-on's own mute back anyway.
            if muted and not now_muted and not (self.abortRequested() and self._mute_owned):
                self._set_mute(True)
        except Exception as exc:
            self._log("speaker wake restore failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
        self._kick_watch()  # a mute decision may have waited for the boost to end

    # ------------------------------------------------------- mute while the TV is off
    def _muted(self):
        """Kodi's real mute state (the audio engine's flag), or None if it can't be read."""
        try:
            return self._volume_state()[1]
        except Exception as exc:
            self._log("reading Kodi's mute state failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
            return None

    def _set_mute(self, target, sure=True):
        """Bring Kodi's mute to `target`. True: Kodi now reports it; False: it doesn't, or
        nothing was done; None: toggled, but the state couldn't be read back. Call with
        _wake_lock held (the single lock for this add-on's mute and volume changes).

        Kodi's "Mute" builtin flips the mute directly (ApplicationBuiltins.cpp: ToggleMute).
        JSON-RPC Application.SetMute instead travels as a GUI action: during an AirPlay
        session Kodi forwards it to the sending phone or Mac as a DACP "mutetoggle"
        (AirTunesServer.cpp), and it keeps the volume bar on screen while muted. The builtin
        is a plain toggle, so read the real state first and check it after.

        The toggle is posted and confirmed by a marker (see _post_mute), never run with
        wait=True. None also while an earlier toggle hasn't run yet: no second one is stacked
        on it. sure=False: right after a Kodi start a toggle may only clear Kodi's restored
        mute flag, so the state it leads to is unknown until it has run. Never call it from
        the CEC follower thread, and not once Kodi is quitting."""
        if self._quitting:
            return False
        if not self._mute_post_landed():
            return None
        current = self._muted()
        if current is None:
            return False
        if current is target:
            return True
        self._post_mute(target if sure else None)
        if not self._wait_mute_post():
            return None
        after = self._muted()
        return None if after is None else after is target

    def _post_mute(self, expect):
        """Post a Mute toggle and, after it, a marker: SetProperty of _SYNC_PROPERTY to a token
        of this call. Kodi's main thread runs posted builtins in order, so the marker shows
        that the toggle ran. expect: the mute state it leads to (None if unknown). Call with
        _wake_lock held."""
        xbmc.executebuiltin("Mute")
        self._post_marker(expect)

    def _post_marker(self, expect, alone=False):
        """Post SetProperty(_SYNC_PROPERTY, a new token) and wait for it (_mute_post_landed)."""
        self._sync_count += 1
        token = "{0}-{1}".format(self._sync_id, self._sync_count)
        self._mute_post = (token, expect, time.monotonic(), alone)
        xbmc.executebuiltin("SetProperty({0},{1},home)".format(_SYNC_PROPERTY, token))

    def _mute_post_landed(self):
        """True when nothing this add-on posted is still queued in Kodi: the last marker has
        been seen. A marker missing for _MUTE_POST_LOST_S gets a fresh one behind it, and the
        state the toggle leads to counts as unknown until that one shows."""
        post = self._mute_post
        if post is None:
            return True
        token, _, posted_at, alone = post
        if self._home_window.getProperty(_SYNC_PROPERTY) == token:
            self._mute_post = None
            if alone:
                self._log("Kodi runs posted commands again -> reading the mute afresh",
                          force=True)
            return True
        if time.monotonic() - posted_at >= _MUTE_POST_LOST_S:
            self._log("a posted mute toggle hasn't run in Kodi for {0:.0f} s -> checking that "
                      "Kodi runs posted commands".format(_MUTE_POST_LOST_S),
                      xbmc.LOGWARNING, force=True)
            self._post_marker(None, alone=True)
        return False

    def _wait_mute_post(self):
        """Wait up to _BUILTIN_SYNC_S for Kodi to run the posted toggle; False at once while
        Kodi stops the add-on (it only runs it afterwards). time.sleep, not waitForAbort:
        waitForAbort runs Kodi's pending callbacks in between, which could come back into this
        add-on while it holds _wake_lock."""
        end = time.monotonic() + _BUILTIN_SYNC_S
        while not self._mute_post_landed():
            if self.abortRequested() or time.monotonic() >= end:
                return False
            time.sleep(_BUILTIN_SYNC_STEP_S)
        return True

    def _predicted_muted(self):
        """Kodi's mute once the posted toggle (if any) has run; None if unknown."""
        if not self._mute_post_landed():
            return self._mute_post[1]  # after the check: it may have posted a fresh marker
        return self._muted()

    def _mute_desired(self, tv, has_video, audio_only, now):
        """(desired, reason): True = Kodi should be muted, False = this add-on's mute should
        go, None = keep things as they are (TV state unknown or not observable)."""
        if not self.mute_on_tv_off:
            return False, "mute while the TV is off was switched off"
        if self._follower_mode == _CEC_MODE:
            return False, "another CEC stack holds the bus, TV-on can't be seen"
        if self._follower_mode is None or tv is None:
            return None, "TV state unknown"
        if tv:
            return False, "TV on"
        recent_music = self._music_seen_at is not None \
            and now - self._music_seen_at < _MUSIC_SETTLE_S
        # A new item that is still opening (no audio/video yet) keeps the music grace;
        # only a video ends it early.
        if self.mute_keep_music and (audio_only or (recent_music and not has_video)):
            return False, "music playing with the TV off"
        return True, "TV off"

    def _reconcile_mute(self, desired, why, tv, epoch, now):
        """Watchdog thread. Bring Kodi's mute in line with the TV state, touching only a mute
        this add-on made: it mutes only an unmuted Kodi and then owns that mute, and it
        unmutes only while it still owns it. An unmute by anyone else while the TV is off
        wins until the TV has been on again."""
        if self._quitting or self._stopping or self.abortRequested():
            return  # (once Kodi stops the add-on, _release_mute_on_stop has the last word)
        with self._wake_lock:
            boost = self._wake_thread is not None
            if self._mute_startup_pending:
                if boost or not self._startup_mute_check(desired, tv, epoch, now):
                    return  # (a boost's end kicks the watchdog)
            if not self._mute_post_landed():
                return  # Kodi hasn't run the last toggle yet: decide once it has
            if now < self._mute_retry_after:
                return
            self._mute_retry_after = 0.0
            muted = self._muted()
            if muted is None:
                self._mute_retry_after = now + _MUTE_RETRY_S
                return
            if boost:
                self._seen_muted = None  # the boost changes the mute on purpose
            else:
                if self._mute_owned and not muted and self._seen_muted is None:
                    # Our own unconfirmed change: an unmute that took, or a mute that didn't.
                    self._mute_owned = False
                    self._save_marker(held=False)
                elif self._seen_muted and not muted:
                    # Muted before, unmuted now, and not by us: the user's (or an app's) choice.
                    was_owned, self._mute_owned = self._mute_owned, False
                    if tv is False and self._mute_override_epoch != epoch:
                        self._mute_override_epoch = epoch
                        self._save_marker(held=False, override=True)
                        self._log("Kodi was unmuted while the TV is off -> leaving the sound "
                                  "alone until the TV has been on again", force=True)
                    elif was_owned:
                        self._save_marker(held=False)
                elif self._seen_muted is False and muted and tv is False \
                        and self._mute_override_epoch is not None:
                    # Muted again by someone else: the earlier unmute no longer stands.
                    self._mute_override_epoch = None
                    self._save_marker(override=False)
                self._seen_muted = muted
            if tv and self._marker_state is not None and self._marker_state[1]:
                self._save_marker(override=False)  # the TV was on: that override is over
            if desired is None:
                return
            if desired:
                if self._mute_owned or self._mute_override_epoch == epoch:
                    return
                if boost:
                    # A speaker-wake boost has Kodi unmuted for a few seconds: let it end muted.
                    volume, prior_muted = self._wake_prior
                    if not prior_muted:
                        self._save_marker(held=True)
                        self._wake_prior = (volume, True)
                        self._mute_owned = True
                        self._log("{0} during speaker wake -> Kodi mutes when it ends"
                                  .format(why), force=True)
                    return
                if muted:
                    return  # muted by someone else: theirs, not ours to undo
                self._save_marker(held=True)  # before muting: Kodi may save the mute any time
                result = self._set_mute(True)
                if result is not False:
                    self._mute_owned = True
                    self._seen_muted = result or None  # None: confirm on the next pass
                    if result is None:
                        self._mute_retry_after = now + _TV_WATCH_TICK_S
                    self._log("{0} -> Kodi muted".format(why), force=True)
                else:
                    self._save_marker(held=False)
                    self._mute_retry_after = now + _MUTE_RETRY_S
                    self._log("{0}: muting Kodi did not take (someone else changed it?); "
                              "checking again in {1}s".format(why, _MUTE_RETRY_S),
                              xbmc.LOGWARNING, force=True)
            elif self._mute_owned:
                if boost:
                    volume, _ = self._wake_prior
                    self._wake_prior = (volume, False)
                    self._mute_owned = False
                    self._save_marker(held=False)
                    self._log("{0} during speaker wake -> Kodi stays unmuted when it ends"
                              .format(why), force=True)
                    return
                result = self._set_mute(False) if muted else True
                if result:
                    self._mute_owned = False
                    self._seen_muted = False
                    self._save_marker(held=False)
                    self._log("{0} -> Kodi unmuted".format(why), force=True)
                elif result is None:
                    # Toggled but not confirmed: still "ours" until a pass sees it unmuted.
                    self._seen_muted = None
                    self._mute_retry_after = now + _TV_WATCH_TICK_S
                else:
                    self._mute_retry_after = now + _MUTE_RETRY_S  # still ours: try again
                    self._log("{0}: unmuting Kodi did not take; trying again in {1}s".format(
                        why, _MUTE_RETRY_S), xbmc.LOGWARNING, force=True)

    def _startup_mute_check(self, desired, tv, epoch, now):
        """Once per start when the last session left the marker, i.e. Kodi may have saved
        this add-on's mute. Returns False while it still has to wait. Call with _wake_lock.

        Kodi 21 restores a saved mute only into its internal flag, not into the audio engine
        (Application.cpp Initialize: GetActiveAE()->SetMute(appVolume->IsMuted()), since
        PR #21938). Kodi then starts audible but "muted" inside, and its next mute toggle
        just clears that flag, so the mute key seems dead once. Toggles below fix that."""
        if self._mute_fix_step:
            return self._continue_mute_fix(desired, epoch)
        waited = now - self._started_at
        if waited < _STARTUP_CHECK_MIN_S:
            return False  # let Kodi's main loop get going
        if desired is None and waited < _STARTUP_CHECK_MAX_S:
            return False  # TV state not known yet
        if not self._mute_post_landed():
            return False
        muted = self._muted()
        if muted is None:
            return False
        held, override = self._marker_state
        self._seen_muted = muted
        if muted:
            self._mute_check_done()
            # Kodi 21 always starts unmuted, so this is an add-on restart without a Kodi
            # restart. Only a mute the marker says this add-on still held is ours.
            if held and desired:
                self._mute_owned = True
                self._log("startup: Kodi is muted and the TV is off -> keeping this "
                          "add-on's mute", force=True)
            elif held:
                result = self._set_mute(False)
                if result:
                    self._seen_muted = False
                    self._delete_marker()
                    self._log("startup: TV on -> gave back this add-on's mute", force=True)
                else:
                    self._mute_owned = True  # the normal path retries
                    if result is None:
                        # Posted, not run yet: when it lands it is this add-on's unmute, not
                        # the user's (confirmed on a later pass, like the normal unmute).
                        self._seen_muted = None
                        self._mute_retry_after = now + _TV_WATCH_TICK_S
            else:
                self._delete_marker()
                self._log("startup: Kodi is muted -> leaving that mute to you", force=True)
            return True
        if desired and not override:
            self._mute_check_done()
            # The first toggle may only clear Kodi's internal flag: allow a second one.
            sure = self._mute_fix_done  # after an earlier copy there is no such flag
            result = self._set_mute(True, sure=sure)
            if result is False:
                result = self._set_mute(True, sure=sure)
            if result is not False:
                self._mute_owned = True
                self._seen_muted = result or None
                if result is None:
                    self._mute_retry_after = now + _TV_WATCH_TICK_S
                self._save_marker(held=True)
                self._log("startup: TV off -> Kodi muted", force=True)
            else:
                self._mute_retry_after = now + _MUTE_RETRY_S
                self._log("startup: muting Kodi did not take", xbmc.LOGWARNING, force=True)
            return True
        # End audible with a working mute key. If Kodi kept the saved mute inside, the first
        # toggle clears it without an audible change; if not, it mutes and the second toggle
        # unmutes again. Only after a Kodi start: an earlier copy of the add-on in this Kodi run
        # already did it, and a toggle now would only flick the sound off and on.
        if self._quitting or self._mute_fix_done:
            return self._mute_check_outcome(desired, epoch, held)
        # The marker says "held" while the fix runs: a copy stopped between the two toggles
        # may leave Kodi muted, and the next copy then treats that mute as this add-on's.
        self._fix_held = held
        self._save_marker(held=True)
        self._mute_fix_step = 1
        self._post_mute(None)
        return self._continue_mute_fix(desired, epoch, fresh=True)

    def _continue_mute_fix(self, desired, epoch, fresh=False):
        """The start-up fix's toggles, one at a time. False while Kodi hasn't run the posted
        one yet: the watchdog's next pass continues here, without waiting again (fresh: just
        posted, so wait). Call with _wake_lock held."""
        if not (self._wait_mute_post() if fresh else self._mute_post_landed()):
            return False
        if self._mute_fix_step == 1:
            muted = self._muted()
            if muted is None:
                return False
            if muted:
                self._post_mute(False)
                self._mute_fix_step = 2  # only once posted (see _stop_mute_fix)
                if not self._wait_mute_post():
                    return False
        self._mute_fix_step = 0
        self._save_marker(held=self._fix_held)
        return self._mute_check_outcome(desired, epoch, self._fix_held)

    def _stop_mute_fix(self):
        """Add-on stopping during the start-up fix (with _wake_lock). After toggle 1 has run
        and muted Kodi, post toggle 2 (Kodi runs it after the stop) and put the marker back.
        Toggle 1 still waiting: its outcome is unknown, so the marker stays "held" and the next
        start sorts it out."""
        step, self._mute_fix_step = self._mute_fix_step, 0
        if step == 1:
            if not self._mute_post_landed():
                self._log("add-on stopping during the start-up mute fix -> the next start "
                          "checks the mute", force=True)
                return
            if self._muted():
                self._post_mute(False)
        self._save_marker(held=self._fix_held)

    def _mute_check_done(self):
        """The start-up mute check is over for this copy and, for later copies, this Kodi run."""
        self._mute_startup_pending = False
        self._home_window.setProperty(_MUTE_CHECKED_PROPERTY, "1")

    def _mute_check_outcome(self, desired, epoch, held):
        """End of the start-up check once Kodi is unmuted (or should be)."""
        self._mute_check_done()
        override = bool(self._marker_state and self._marker_state[1])
        if self._muted():
            self._seen_muted = True
            self._log("startup: could not clear the mute left from the last session",
                      xbmc.LOGWARNING, force=True)
        elif desired and override:
            # The user had unmuted during this TV-off period before Kodi restarted.
            self._save_marker(held=False)  # Kodi is audible: nothing of this add-on's is on
            self._mute_override_epoch = epoch
            self._log("startup: TV still off and you had unmuted Kodi -> leaving the sound on",
                      force=True)
        else:
            self._delete_marker()
            if self._mute_fix_done:
                self._log("startup: add-on restarted while Kodi runs -> nothing to clear",
                          force=True)
            else:
                self._log("startup: cleared {0} from the last session (Kodi 21 restart fix)"
                          .format("the mute this add-on left" if held
                                  else "any mute Kodi saved"), force=True)
        return True

    def _release_mute_on_stop(self):
        """Add-on stopping: give back a mute this add-on holds. When Kodi stops the add-on
        (disabled, updated, reinstalled), its main thread waits for the add-on, so the unmute
        is posted and runs right after the stop; the state it leads to counts, including a
        toggle posted earlier that hasn't run yet. When Kodi quits it has already saved the
        mute and drops changes, so the marker stays "held" and the next start cleans up."""
        with self._wake_lock:
            if self._mute_fix_step and not self._quitting:
                self._stop_mute_fix()
            if not self._mute_owned:
                return
            if self._quitting:
                self._log("Kodi is quitting while this add-on holds the mute -> the next "
                          "start clears it", force=True)
                return
            self._mute_owned = False
            if self._wake_thread is not None:
                # A boost that is still finishing must not restore this add-on's mute.
                volume, _ = self._wake_prior
                self._wake_prior = (volume, False)
                self._save_marker(held=False)
                self._log("add-on stopping -> Kodi stays unmuted after speaker wake",
                          force=True)
            else:
                muted = self._predicted_muted()
                if muted is None:
                    self._log("add-on stopping: could not unmute Kodi", xbmc.LOGWARNING,
                              force=True)
                    return
                if muted:
                    self._post_mute(False)
                self._save_marker(held=False)
                if not muted or (self._wait_mute_post() and self._muted() is False):
                    self._log("add-on stopping -> Kodi unmuted", force=True)
                else:
                    self._log("add-on stopping -> Kodi unmutes once the add-on has stopped",
                              force=True)

    def _marker_path(self):
        return os.path.join(self._profile_dir, _MUTE_MARKER)

    def _read_marker(self):
        """(held, override) from the marker, or None without one. Unreadable counts as
        "released": never take over a mute on a guess."""
        try:
            with open(self._marker_path(), encoding="utf-8") as marker:
                words = marker.read().split()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, UnicodeDecodeError, ValueError):
            return (False, False)
        return (bool(words) and words[0] == "held", "override" in words)

    def _save_marker(self, held=None, override=None):
        """Update the marker (held = this add-on's mute is on; override = the user unmuted
        during this TV-off period). Written before muting, so a later start can repair a
        mute Kodi saved meanwhile; only _startup_mute_check removes it. Call with
        _wake_lock held."""
        old_held, old_override = self._marker_state or (False, False)
        state = (old_held if held is None else held,
                 old_override if override is None else override)
        if state == self._marker_state:
            return
        path = self._marker_path()
        try:
            os.makedirs(self._profile_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as marker:
                marker.write("held\n" if state[0] else "released\n")
                if state[1]:
                    marker.write("override\n")
                marker.flush()
                os.fsync(marker.fileno())
            os.replace(tmp, path)
            self._marker_state = state
        except OSError as exc:
            self._log("could not write {0}: {1}".format(path, exc), xbmc.LOGWARNING,
                      force=True)

    def _delete_marker(self):
        try:
            os.remove(self._marker_path())
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._log("could not remove {0}: {1}".format(self._marker_path(), exc),
                      xbmc.LOGWARNING, force=True)
            return
        self._marker_state = None

    # ------------------------------------------------------- hand-over between copies
    def _adopt_handover(self, mode, can_hear=True):
        """First follower start (follower thread): take over what the previous copy of this
        add-on knew (see _HANDOVER_PROPERTY), read once and cleared whether used or not. The
        input is adopted silently, like _forget_leftover_off: the previous copy already acted on
        it, so no pause, resume or TV-off step follows. It doesn't count as a bus observation
        (_bus_pa_at) nor as the add-on's own switch (_claim_at)."""
        raw = self._home_window.getProperty(_HANDOVER_PROPERTY)
        if not raw:
            return
        self._home_window.clearProperty(_HANDOVER_PROPERTY)
        data = _parse_handover(raw)
        if data is None:
            self._log("hand-over from the previous copy of this add-on ignored: unreadable",
                      xbmc.LOGDEBUG)
            return
        pa, due = data["pa"], data["standby_due"]
        what = " and ".join(part for part in (
            "input {0}".format(pa) if pa else None,
            "screensaver countdown" if due is not None else None) if part)
        now = time.monotonic()
        total = data["unheard"] + (now - data["until"])
        if mode != _CEC_MODE_EXCL:
            self._log("{0} from the previous copy of this add-on not used: another CEC stack "
                      "holds the device".format(what), force=True)
            return
        if not can_hear:
            self._log("{0} from the previous copy of this add-on not used: the CEC adapter "
                      "isn't set up (see the lines above)".format(what), force=True)
            return
        if not 0 <= total <= _HANDOVER_MAX_GAP_S:
            self._log("{0} from the previous copy of this add-on not used: nothing listened "
                      "for {1:.1f} s (limit {2:.0f} s)".format(what, total, _HANDOVER_MAX_GAP_S),
                      force=True)
            return
        if pa is not None:
            with self._bus_lock:
                adopt = self._displayed_pa is None
                if adopt:
                    self._displayed_pa = pa
                    self._displayed_at = now
                    self._input_unheard = total
            if adopt:
                with self._pause_lock:
                    if self._acted_pa is None:
                        self._acted_pa = pa
                self._log("input handed over by the previous copy of this add-on: {0} "
                          "(nothing listened for {1:.1f} s)".format(pa, total), force=True)
            else:
                self._log("input handed over by the previous copy of this add-on: not needed, "
                          "already known", xbmc.LOGDEBUG)
        self._handover_due = due

    def _start_handed_over_countdown(self):
        """First follower start, once the follower is ready: continue the previous copy's
        screensaver countdown with the time it had left."""
        due, self._handover_due = self._handover_due, None
        if due is None or self._stopping or not self.standby_enabled:
            return
        if not xbmc.getCondVisibility("System.ScreenSaverActive"):
            self._log("screensaver countdown handed over, but the screensaver has closed",
                      xbmc.LOGDEBUG)
            return
        delay = max(0.0, due - time.monotonic())
        self._schedule_standby(delay)
        self._log("screensaver countdown handed over: TV standby in {0:.0f} s".format(delay),
                  force=True)
        self._start_probe_loop()
        if not xbmc.getCondVisibility("System.ScreenSaverActive"):
            self._cancel_standby_timer()  # closed meanwhile; Kodi's callback may have come first

    def _write_handover(self, follower, standby_due):
        """shutdown(), after the joins: leave what this copy knows about the TV for the next
        copy in this Kodi run. Only once the follower has really stopped, and not when Kodi
        quits (the property would die with it anyway)."""
        if self._quitting or self._quiet_at is None:
            return
        if follower is not None and follower.is_alive():
            return
        with self._bus_lock:
            pa, unheard = self._displayed_pa, self._input_unheard
        if pa is None or pa == _DISPLAY_OFF:
            pa = None
        if pa is None and standby_due is None:
            return
        self._home_window.setProperty(_HANDOVER_PROPERTY, json.dumps({
            "v": _HANDOVER_VERSION, "until": self._quiet_at, "unheard": unheard,
            "pa": pa, "standby_due": standby_due}))
        parts = []
        if pa is not None:
            parts.append("input {0}".format(pa))
        if standby_due is not None:
            parts.append("standby countdown {0:.0f} s left".format(
                max(0.0, standby_due - time.monotonic())))
        self._log("handed over to the next start of this add-on: " + ", ".join(parts),
                  force=True)

    # ----------------------------------------------------------------------- shutdown
    def shutdown(self):
        """Stop within Kodi's 5 s budget: signal every thread that produces events first,
        then join them against one deadline, let a speaker-wake boost restore, and give
        back a mute this add-on holds."""
        deadline = time.monotonic() + _SHUTDOWN_BUDGET_S
        self._stopping = True  # a pass that outlives the joins below must not mute or pause
        with self._pause_lock:
            self._retune_channel = None
        self._power_watch_stop.set()
        self._watch_kick.set()
        self._follower_stop.set()
        self._standby_cancel.set()
        self._probe_stop.set()
        with self._lock:
            standby, self._standby_thread = self._standby_thread, None
        with self._state_lock:
            probe, self._probe_thread = self._probe_thread, None
        follower = self._follower_thread
        for thread in (self._power_watch_thread, follower, standby, probe):
            _join(thread, deadline)
        self._power_watch_thread = self._follower_thread = None
        # A countdown stopped while waiting leaves its deadline for the next copy; one that ran
        # out just before the stop has cleared it (it decides), so it can't fire twice.
        with self._lock:
            standby_due = self._standby_due
        # Before anything that can wait on Kodi's GUI thread.
        self._write_handover(follower, standby_due)
        _join(self._wake_thread, deadline)  # the boost restores itself on abort
        self._release_mute_on_stop()
        self._stop_pause_timer()
        self._stop_remote()
        self._reap()


class CECPlayer(xbmc.Player):
    """Bridges Kodi player events to the monitor (Monitor can't see player events)."""

    def __init__(self, monitor):
        super().__init__()
        self._mon = monitor

    def _call(self, event, handler):
        try:
            handler()
        except Exception as exc:
            xbmc.log("[service.cec.power] {0} error: {1}".format(event, exc), xbmc.LOGWARNING)

    def onAVStarted(self):
        self._call("onAVStarted", self._mon._on_playback_started)

    def onAVChange(self):
        self._call("onAVChange", self._mon._kick_watch)

    def onPlayBackStopped(self):
        self._call("onPlayBackStopped", self._mon._kick_watch)

    def onPlayBackEnded(self):
        self._call("onPlayBackEnded", self._mon._kick_watch)

    def onPlayBackResumed(self):
        self._call("onPlayBackResumed", self._mon._on_playback_resumed)


def main():
    """The service: started by Kodi through service_entry.py (never by RunScript, which goes
    through script_entry.py and cec_common.run_script)."""
    monitor = CECMonitor()
    player = CECPlayer(monitor)
    xbmc.log("[service.cec.power] started", xbmc.LOGINFO)
    while not monitor.abortRequested():
        if monitor.waitForAbort(60):
            break
        monitor._reap()
    monitor.shutdown()
    del player
    xbmc.log("[service.cec.power] stopped", xbmc.LOGINFO)
