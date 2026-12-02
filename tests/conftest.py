"""Offline harness for service.cec.power: fake Kodi modules, a fake clock, a fake TV behind a
fake cec-ctl, and Kodi 21.3's volume/mute rules. Nothing here touches /dev/cec0 or Kodi.

Run with a memory cap and a time limit, e.g.:
    (ulimit -v 3145728; timeout 240 python3 -m pytest -q tests)
"""
import errno
import importlib.util
import json
import os
import pathlib
import re
import resource
import struct
import subprocess as real_subprocess
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
# The add-on's Python code. Mutation checks point CEC_LIB_DIR at a copy of resources/lib with a
# deliberately broken module (CEC_SERVICE_PY, one file, still works for the service module).
LIB_DIR = pathlib.Path(os.environ.get("CEC_LIB_DIR", ROOT / "resources" / "lib"))
SERVICE_PY = pathlib.Path(os.environ.get("CEC_SERVICE_PY", LIB_DIR / "cec_power.py"))

# Belt and braces next to the shell's ulimit: a runaway test must not take the Pi down.
_CAP = 3 << 30
_soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
if _soft == resource.RLIM_INFINITY or _soft > _CAP:
    resource.setrlimit(resource.RLIMIT_AS, (_CAP, _hard if _hard != resource.RLIM_INFINITY
                                            and _hard < _CAP else _hard))

LOGDEBUG, LOGINFO, LOGWARNING, LOGERROR = 0, 1, 2, 3

DEFAULT_SETTINGS = {
    "standby_on_screensaver": True,
    "standby_delay_minutes": 10,
    "standby_only_if_active": True,
    "standby_probe_active_source": True,
    "standby_on_unknown_state": False,
    "standby_periodic_probe_s": 60,
    "standby_broadcast": True,
    "wake_on_screensaver_dismiss": True,
    "wake_send_active_source": True,
    "pause_on_input_switch": True,
    "pause_resume_on_return": True,
    "input_switch_debounce_ms": 400,
    "switch_source_on_resume": True,
    "tv_off_video": 1,       # pause
    "tv_off_livetv": 3,      # stop + tune in again
    "mute_on_tv_off": True,
    "mute_keep_music": True,
    "startup_switch_if_on": True,
    "remote_enabled": True,
    "remote_info": True,
    "remote_guide": True,
    "remote_subtitle": True,
    "remote_colour": True,
    "remote_numbers": True,
    "remote_channel": True,
    "remote_media": True,
    "speaker_wake_key": 1,
    "speaker_wake_seconds": 3,
    "gaming_mode": False,
    # Never the real device: the follower is not started in tests anyway.
    "cec_device": "/nonexistent/cec0",
    "phys_addr": "1.0.0.0",
    "debug_logging": False,
}

# ---------------------------------------------------------------- cec-ctl printouts
# Built from v4l-utils 1.30.1 (cec-ctl.cpp transmit block, cec-log.cpp '\t%s: %s (0x%02x)',
# cec-info.cpp cec_status2s), as printed with -s (no adapter info block).
_HEADER = "Transmit from Playback Device 1 to TV (4 to 0):\nGIVE_DEVICE_POWER_STATUS (0x8f)\n"


def _reply(value, name):
    return (_HEADER + "    Received from TV (0):\n    REPORT_POWER_STATUS (0x90):\n"
            "\tpwr-state: {0} (0x{1:02x})\n"
            "\tSequence: 12 Tx Timestamp: 105.513s Rx Timestamp: 105.590s\n"
            "\tApproximate response time: 29 ms\n".format(name, value))


CEC_OUTPUTS = {
    "on": _reply(0x00, "on"),
    "standby": _reply(0x01, "standby"),
    "to-on": _reply(0x02, "to-on"),
    "to-standby": _reply(0x03, "to-standby"),
    "reserved": _reply(0x04, "4"),
    # ACKed but no reply (this TV in standby, or a reply later than the timeout)
    "silent": _HEADER + "\tSequence: 13 Tx Timestamp: 106.000s Rx Timestamp: 106.500s\n"
                        "\tApproximate response time: 452 ms\n\tTx, OK, Rx, Timeout\n",
    "silent-busy": _HEADER + "\tSequence: 14 Tx Timestamp: 106.000s Rx Timestamp: 106.500s\n"
                             "\tApproximate response time: 452 ms\n"
                             "\tTx, OK, Arbitration Lost (1), Rx, Timeout\n",
    # nothing at logical address 0 acknowledged
    "nack": _HEADER + "\tSequence: 15 Tx Timestamp: 107.000s\n"
                      "\tTx, Not Acknowledged (4), Max Retries\n",
    "feature-abort": _HEADER + "    Received from TV (0):\n    FEATURE_ABORT (0x00):\n"
                               "\tabort-msg: 143 (0x8f, GIVE_DEVICE_POWER_STATUS)\n"
                               "\treason: unrecognized-op (0x00)\n"
                               "\tSequence: 16 Tx Timestamp: 108.000s Rx Timestamp: 108.030s\n"
                               "\tApproximate response time: 6 ms\n"
                               "\tTx, OK, Rx, OK, Feature Abort\n",
    "aborted": _HEADER + "\tSequence: 17 Tx Timestamp: 109.000s\n\tTx, Aborted\n",
    "rx-aborted": _HEADER + "\tSequence: 18 Tx Timestamp: 109.000s Rx Timestamp: 109.100s\n"
                            "\tTx, OK, Rx, Aborted\n",
    "arb-lost": _HEADER + "\tSequence: 19 Tx Timestamp: 110.000s\n"
                          "\tTx, Arbitration Lost (2), Max Retries\n",
    # ENONET / EBUSY: the transmit block is printed, the ioctl fails, no Sequence line
    "enonet": _HEADER,
    # "Adapter is unconfigured, please configure it first." goes to stderr
    "unconfigured": "",
}


class FakeClock:
    """time.monotonic stand-in. Monitor.waitForAbort advances it, so loops that wait on it
    always make progress (a frozen clock once turned a test loop into a box-killer)."""

    def __init__(self, start=1000.0):
        self._t = start
        self._lock = threading.Lock()
        self.on_advance = None  # callable() after each advance (Kodi's main thread catching up)

    def monotonic(self):
        with self._lock:
            return self._t

    def advance(self, seconds):
        with self._lock:
            self._t += seconds
        if self.on_advance is not None:
            self.on_advance()


class FakeKodi:
    """Kodi 21.3 state the add-on talks to."""

    def __init__(self, clock):
        self.clock = clock
        self.settings = dict(DEFAULT_SETTINGS)
        self.infobools = {}
        # ApplicationVolumeHandling: m_muted (internal flag, saved to guisettings, decides
        # ToggleMute) and the audio engine's flag (IsMuted(), what JSON-RPC reports).
        self.m_muted = False
        self.ae_muted = False
        self.volume = 53
        self.messenger_running = True  # False once CApplication::Stop stopped it
        self.notifications = []        # queued for the Monitor's thread
        self.logs = []
        self.builtins = []
        self.jsonrpc_calls = []
        self.window_props = {}
        self.dialogs = []
        self.settings_opened = 0
        self.pauses = 0
        self.abort = threading.Event()
        self.wait_calls = 0
        self.on_wait = None            # callable() after each Monitor.waitForAbort clock step
        self.call_guard = None         # callable(what) run before every call into Kodi
        # Kodi's main thread: posted builtins run in order once due (gui_delay after posting),
        # and not at all while it waits for the add-on to stop (main_thread_busy).
        self.posted = []               # (due, command)
        self._posted_lock = threading.RLock()  # posts and runs come from several threads
        self.gui_delay = 0.0
        self.main_thread_busy = False
        self.blocking_calls = []       # calls that wait on the main thread at the wrong moment
        clock.on_advance = self.run_posted
        self.profile_dir = None
        self.kodi_settings = {"screensaver.disableforaudio": True}
        self.player_events = []        # Player callbacks queued for the Monitor's thread
        self.monitor_events = []       # Monitor callbacks (screensaver) queued likewise
        # The playing item as Player.GetItem reports it (a PVR channel: type "channel" + id).
        self.item = {"type": "unknown", "label": "a video"}
        self.channels = None           # valid PVR channel ids for Player.Open (None = any)
        self.stops = 0                 # Player.Stop that stopped something
        self.stop_calls = 0            # every Player.Stop request
        self.opens = []
        self.open_starts = True        # False: Player.Open answers OK but nothing plays

    # --- PlayListPlayer: TMSG_MEDIA_STOP / PLAY / PAUSE / UNPAUSE wake the screensaver
    def _wake_screensaver(self):
        if self.infobools.get("System.ScreenSaverActive"):
            self.infobools["System.ScreenSaverActive"] = False
            self.monitor_events.append("onScreensaverDeactivated")

    @staticmethod
    def _error(code, message):
        return {"id": 1, "jsonrpc": "2.0", "error": {"code": code, "message": message}}

    def _player(self, method, params):
        """Kodi 21.3 PlayerOperations for the video player (id 1); None = not a player call."""
        has_video = self.infobools.get("Player.HasVideo", False)
        has_media = self.infobools.get("Player.HasMedia", False)
        if method == "Player.GetActivePlayers":
            if has_video:
                return [{"playerid": 1, "playertype": "internal", "type": "video"}]
            if has_media:
                return [{"playerid": 0, "playertype": "internal", "type": "audio"}]
            return []
        if method == "Player.Open":
            channel = params["item"].get("channelid")
            if self.channels is not None and channel not in self.channels:
                return self._error(-32602, "Invalid params.")
            self.opens.append(channel)
            if not self.open_starts:
                return "OK"   # e.g. the channel's stream add-on fails after answering
            self._wake_screensaver()
            self.infobools.update({"Player.HasMedia": True, "Player.HasVideo": True,
                                   "Player.HasAudio": False, "Player.Paused": False,
                                   "Pvr.IsPlayingTv": True, "Player.PauseEnabled": True})
            self.item = {"type": "channel", "id": channel, "label": "channel"}
            self.player_events.append("onAVStarted")
            return "OK"
        if method == "Player.Stop":
            # PlayerOperations::Stop posts TMSG_MEDIA_STOP and answers OK; the handler wakes
            # the screensaver, then stops only if something plays (PlayListPlayer.cpp:1027).
            self.stop_calls += 1
            self._wake_screensaver()
            if not has_media or (params.get("playerid") == 1) != has_video:
                return "OK"
            self.stops += 1
            for key in ("Player.HasMedia", "Player.HasVideo", "Player.HasAudio",
                        "Player.Paused", "Pvr.IsPlayingTv", "Player.PauseEnabled"):
                self.infobools[key] = False
            self.item = {"type": "unknown", "label": ""}
            self.player_events.append("onPlayBackStopped")
            return "OK"
        if method not in ("Player.GetItem", "Player.PlayPause"):
            return None
        if not has_media or (params.get("playerid") == 1) != has_video:
            return self._error(-32100, "Failed to execute method.")
        if method == "Player.GetItem":
            return {"item": dict(self.item)}
        # Player.PlayPause: CanPause() first, then pause only if playing / unpause only if
        # paused (TMSG_MEDIA_PAUSE / UNPAUSE, which wake the screensaver).
        if not self.infobools.get("Player.PauseEnabled", True):
            return self._error(-32100, "Failed to execute method.")
        paused = self.infobools.get("Player.Paused", False)
        play = params.get("play", "toggle")
        if (play is False or play == "toggle") and not paused:
            self.pauses += 1
            self._wake_screensaver()
            self.infobools["Player.Paused"] = True
            self.player_events.append("onPlayBackPaused")
        elif (play is True or play == "toggle") and paused:
            self.pauses += 1
            self._wake_screensaver()
            self.infobools["Player.Paused"] = False
            self.player_events.append("onPlayBackResumed")
        return {"speed": 0 if self.infobools["Player.Paused"] else 1}

    # --- ApplicationVolumeHandling (Kodi 21.3)
    def _announce(self):
        self.notifications.append(("xbmc", "Application.OnVolumeChanged",
                                   json.dumps({"muted": self.m_muted, "volume": self.volume})))

    def _toggle_mute(self):  # ToggleMute(): decided by the internal flag
        self.m_muted = not self.m_muted
        self.ae_muted = self.m_muted
        self._announce()

    def user_toggle_mute(self):
        """The user presses mute (remote, UC Remote, Home Assistant)."""
        self._toggle_mute()

    def restart(self):
        """Kodi itself restarts: a new process, so the Home window properties are gone."""
        self.window_props.clear()
        self.posted.clear()

    def restart_with_saved_mute(self):
        """Kodi 21.3 restart after guisettings saved <mute>true</mute>: Initialize() sets the
        audio engine from IsMuted() (false), the internal flag stays true (PR #21938)."""
        self.restart()
        self.m_muted = True
        self.ae_muted = False

    # --- entry points used by the fake modules
    def jsonrpc(self, request):
        req = json.loads(request)
        method, params = req["method"], req.get("params", {})
        self.jsonrpc_calls.append((method, params))
        if self.call_guard:
            self.call_guard(method)
        if method in ("Player.PlayPause", "Player.Open") and self.main_thread_busy:
            # PlayPause waits on the main thread (SendMsg); Open may (a channel's PIN dialog).
            self.blocking_calls.append(method + " while Kodi stops the add-on")
        if method == "Application.GetProperties":
            return {"id": 1, "jsonrpc": "2.0",
                    "result": {"volume": self.volume, "muted": self.ae_muted}}
        if method == "Application.SetMute":
            mute = params["mute"]
            if (mute == "toggle" or mute != self.ae_muted) and self.messenger_running:
                self._toggle_mute()  # ACTION_MUTE -> ToggleMute
            return {"id": 1, "jsonrpc": "2.0", "result": self.ae_muted}
        if method == "Application.SetVolume":
            self.volume = int(params["volume"])  # direct call, no messenger
            self._announce()
            return {"id": 1, "jsonrpc": "2.0", "result": self.volume}
        if method == "Input.ButtonEvent":
            return {"id": 1, "jsonrpc": "2.0", "result": "OK"}
        if method == "Settings.GetSettingValue":
            return {"id": 1, "jsonrpc": "2.0",
                    "result": {"value": self.kodi_settings[params["setting"]]}}
        result = self._player(method, params)
        if isinstance(result, dict) and "error" in result:
            return result
        if result is not None:
            return {"id": 1, "jsonrpc": "2.0", "result": result}
        return {"id": 1, "jsonrpc": "2.0", "error": {"code": -32601, "message": "nope"}}

    def builtin(self, command, wait=False):
        self.builtins.append((command, wait))
        if self.call_guard:
            self.call_guard(command)
        if wait:
            # SendMsg holding Python's shared lock: Kodi hangs if it stops the add-on meanwhile.
            self.blocking_calls.append("executebuiltin({0}, wait=True)".format(command))
            self._run_builtin(command)
            return
        with self._posted_lock:
            self.posted.append((self.clock.monotonic() + self.gui_delay, command))
        self.run_posted()

    def run_posted(self):
        """Kodi's main thread runs the posted builtins that are due, in order."""
        with self._posted_lock:
            if self.main_thread_busy:
                return
            now = self.clock.monotonic()
            while self.posted and self.posted[0][0] <= now:
                _, command = self.posted.pop(0)
                self._run_builtin(command)

    def _run_builtin(self, command):
        if not self.messenger_running:
            return  # Kodi is quitting: its message queue is stopped, messages are dropped
        if command == "Mute":
            self._toggle_mute()
            return
        match = re.match(r"SetProperty\(([^,]+),([^,]*),home\)$", command)
        if match:
            self.window_props[match.group(1)] = match.group(2)


class FakeTV:
    """Answers the add-on's cec-ctl power probes. `power` is the steady state; `script` holds
    per-probe outcomes (a CEC_OUTPUTS key or a callable returning one) used first."""

    def __init__(self):
        self.power = "on"
        self.script = []
        self.probes = []   # timeout_ms of every probe

    def next(self):
        """The next probe's outcome (a CEC_OUTPUTS key)."""
        outcome = self.script.pop(0) if self.script else self.power
        if callable(outcome):
            outcome = outcome()
        return outcome

    def output(self, timeout_ms):
        """cec-ctl's printout for the next probe (the cec-ctl fallback)."""
        self.probes.append(timeout_ms)
        return CEC_OUTPUTS[self.next()]


# What the kernel leaves in struct cec_msg for each outcome (tx_status, rx_status, reply
# message). None = no reply copied in; an int = the errno CEC_TRANSMIT fails with.
KERNEL_RESULTS = {
    "on": (0x01, 0x01, [0x04, 0x90, 0x00]),
    "standby": (0x01, 0x01, [0x04, 0x90, 0x01]),
    "to-on": (0x01, 0x01, [0x04, 0x90, 0x02]),
    "to-standby": (0x01, 0x01, [0x04, 0x90, 0x03]),
    "reserved": (0x01, 0x01, [0x04, 0x90, 0x04]),
    "silent": (0x01, 0x02, None),
    "silent-busy": (0x03, 0x02, None),
    "nack": (0x24, 0x00, None),
    "feature-abort": (0x01, 0x05, [0x04, 0x00, 0x8F, 0x00]),
    "aborted": (0x40, 0x00, None),
    "rx-aborted": (0x01, 0x08, None),
    "arb-lost": (0x22, 0x00, None),
    "enonet": errno.ENONET,
    "unconfigured": None,          # CEC_ADAP_G_LOG_ADDRS reports no logical address
}


class FakeCecKernel:
    """CEC_ADAP_G_LOG_ADDRS + CEC_TRANSMIT for the in-process power probe, answering from the
    FakeTV's outcomes. Checks what the add-on sends and that every buffer has the size the
    ioctl number encodes."""

    G_LOG_ADDRS = 0x805C6103
    TRANSMIT = 0xC0386105

    def __init__(self, tv):
        self.tv = tv
        self.la = 4                      # Playback Device 1
        self.fds = set()
        self.next_fd = 100
        self.opened = []                 # device paths
        self.closed = 0
        self.open_error = None           # errno for the next opens
        self.errors = []                 # errnos for the next transmits
        self.delay = 0.0                 # real seconds each transmit blocks
        self.sent = []                   # (len, timeout, flags, msg bytes, reply) per transmit
        self._pending = None
        self._inflight = 0
        self.max_inflight = 0
        self._lock = threading.Lock()

    def open(self, device):
        if self.open_error:
            raise OSError(self.open_error, os.strerror(self.open_error))
        fd = self.next_fd
        self.next_fd += 1
        self.fds.add(fd)
        self.opened.append(device)
        return fd

    def close(self, fd):
        self.closed += 1
        self.fds.discard(fd)

    def ioctl(self, fd, request, buf):
        if fd not in self.fds:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        assert isinstance(buf, bytearray)
        assert len(buf) == (request >> 16) & 0x3FFF, "buffer size != the ioctl's size"
        if request == self.G_LOG_ADDRS:
            self._pending = self.tv.next()
            buf[0:4] = b"\xff\xff\xff\xff"
            if KERNEL_RESULTS[self._pending] is not None or self._pending == "enonet":
                buf[0] = self.la
                buf[7] = 1
            return 0
        if request != self.TRANSMIT:
            raise OSError(errno.ENOTTY, os.strerror(errno.ENOTTY))
        assert self._pending is not None, "CEC_TRANSMIT without reading the logical address"
        with self._lock:
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            length, timeout = struct.unpack_from("=II", buf, 16)
            flags = struct.unpack_from("=I", buf, 28)[0]
            self.sent.append((length, timeout, flags, bytes(buf[32:32 + length]), buf[48]))
            self.tv.probes.append(timeout)
            if self.delay:
                time.sleep(self.delay)
            outcome, self._pending = self._pending, None
            if self.errors:
                err = self.errors.pop(0)
                raise OSError(err, os.strerror(err))
            result = KERNEL_RESULTS[outcome]
            if isinstance(result, int):
                raise OSError(result, os.strerror(result))
            tx_status, rx_status, reply = result
            struct.pack_into("=QQ", buf, 0, 105513000000,
                             105542000000 if rx_status else 0)   # 29 ms response
            if reply is not None:
                struct.pack_into("=I", buf, 16, len(reply))
                buf[32:48] = bytes(reply) + bytes(16 - len(reply))
            buf[49] = rx_status
            buf[50] = tx_status
            return 0
        finally:
            with self._lock:
                self._inflight -= 1


class FakeSubprocess(types.SimpleNamespace):
    PIPE = real_subprocess.PIPE
    DEVNULL = real_subprocess.DEVNULL
    TimeoutExpired = real_subprocess.TimeoutExpired

    def __init__(self, tv):
        super().__init__()
        self.tv = tv
        self.runs = []
        self.popens = []
        self._inflight = 0
        self.max_inflight = 0
        self._lock = threading.Lock()
        self.popen_exit = 0              # exit code of the next fire-and-forget commands
        self.run_exit = 0                # exit code of non-probe subprocess.run calls
        # <Request Active Source>: the answer of the device on screen, (delay_s, initiator,
        # pa_hi, pa_lo) or None (nobody answers, as for Kodi); see _answer_request.
        self.active_source_answer = None
        self.swallowed = 0               # answers the kernel handed to a waiting cec-ctl
        self.answers_due = []            # (due time, initiator, pa_hi, pa_lo) for the follower
        self.clock = None                # set by Env

    def run(self, cmd, **kwargs):
        with self._lock:
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            self.runs.append(list(cmd))
            if "--give-device-power-status" in cmd:
                timeout = int(cmd[cmd.index("--timeout") + 1])
                return types.SimpleNamespace(stdout=self.tv.output(timeout), returncode=0)
            return types.SimpleNamespace(stdout="", returncode=self.run_exit)
        finally:
            with self._lock:
                self._inflight -= 1

    def Popen(self, cmd, **kwargs):  # noqa: N802 (subprocess API)
        self.popens.append(list(cmd))
        if "--request-active-source" in cmd and self.active_source_answer is not None:
            self._answer_request(cmd)
        return types.SimpleNamespace(poll=lambda code=self.popen_exit: code)

    def _answer_request(self, cmd):
        """The device on screen answers <Request Active Source> with <Active Source>. cec-ctl
        reads its options in order and "-n" toggles "wait for the reply" only for the messages
        after it (cec-ctl.cpp, man page). While cec-ctl waits, the kernel hands the matching
        reply to cec-ctl alone unless --reply-to-followers is given (cec-adap.c), so the
        follower never sees it. Otherwise it reaches the follower as an ordinary broadcast."""
        reply = True
        for arg in cmd:
            if arg in ("-n", "--no-reply"):
                reply = not reply
            elif arg == "--request-active-source":
                break
        if reply and "--reply-to-followers" not in cmd:
            self.swallowed += 1
            return
        delay, initiator, pa_hi, pa_lo = self.active_source_answer
        with self._lock:
            self.answers_due.append((self.clock.monotonic() + delay, initiator, pa_hi, pa_lo))

    def popen_args(self):
        return [" ".join(cmd[3:]) for cmd in self.popens]


class OwnedLock:
    """threading.Lock that knows its owner, so the harness can fail calls into Kodi made
    while the caller holds _bus_lock or _pause_lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self.owner = None

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking, timeout)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self._lock.release()

    def locked(self):
        return self._lock.locked()

    def held_by_me(self):
        return self.owner == threading.get_ident()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


def make_modules(kodi, clock):
    xbmc = types.ModuleType("xbmc")
    xbmc.LOGDEBUG, xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.LOGERROR = (
        LOGDEBUG, LOGINFO, LOGWARNING, LOGERROR)
    xbmc.log = lambda msg, level=LOGDEBUG: kodi.logs.append((level, msg))
    def get_cond_visibility(cond):
        if kodi.call_guard:
            kodi.call_guard("getCondVisibility({0})".format(cond))
        return bool(kodi.infobools.get(cond, False))

    xbmc.getCondVisibility = get_cond_visibility
    xbmc.executeJSONRPC = lambda request: json.dumps(kodi.jsonrpc(request))
    xbmc.executebuiltin = lambda command, wait=False: kodi.builtin(command, wait)

    class Monitor:
        def __init__(self):
            pass

        def abortRequested(self):  # noqa: N802
            return kodi.abort.is_set()

        def waitForAbort(self, timeout=None):  # noqa: N802
            kodi.wait_calls += 1
            if kodi.wait_calls > 200000:
                raise RuntimeError("spin guard: waitForAbort called 200000 times")
            if kodi.abort.is_set():
                return True
            clock.advance(timeout if timeout is not None else 1.0)
            if kodi.on_wait is not None:
                kodi.on_wait()
            return kodi.abort.is_set()

    class Player:
        def __init__(self):
            pass

        def isPlayingVideo(self):  # noqa: N802
            return bool(kodi.infobools.get("Player.HasVideo"))

        def isPlaying(self):  # noqa: N802
            return bool(kodi.infobools.get("Player.HasMedia"))

        def pause(self):
            # CVideoPlayer::Pause toggles the speed; SetSpeed fires the player callbacks.
            kodi.pauses += 1
            paused = not kodi.infobools.get("Player.Paused", False)
            kodi.infobools["Player.Paused"] = paused
            kodi.player_events.append("onPlayBackPaused" if paused else "onPlayBackResumed")

    xbmc.Monitor = Monitor
    xbmc.Player = Player

    xbmcaddon = types.ModuleType("xbmcaddon")

    class Addon:
        def __init__(self, addon_id=None):
            pass

        def _get(self, key, kind):
            if key not in kodi.settings or not isinstance(kodi.settings[key], kind) \
                    or (kind is int and isinstance(kodi.settings[key], bool)):
                # Kodi 21.3: XBMCAddon::WrongTypeException -> TypeError (PythonSwig template)
                raise TypeError("Invalid setting type")
            return kodi.settings[key]

        def getSettingBool(self, key):  # noqa: N802
            return self._get(key, bool)

        def getSettingInt(self, key):  # noqa: N802
            return self._get(key, int)

        def getSettingString(self, key):  # noqa: N802
            return self._get(key, str)

        def setSettingBool(self, key, value):  # noqa: N802
            kodi.settings[key] = bool(value)

        def openSettings(self):  # noqa: N802
            kodi.settings_opened += 1

        def getAddonInfo(self, key):  # noqa: N802
            return {"profile": "special://profile/addon_data/service.cec.power/",
                    "name": "CEC Power Hooks", "id": "service.cec.power"}[key]

        def getLocalizedString(self, string_id):  # noqa: N802
            return "string {0}".format(string_id)

    xbmcaddon.Addon = Addon

    xbmcgui = types.ModuleType("xbmcgui")
    xbmcgui.NOTIFICATION_WARNING = "warning"

    class Window:
        def __init__(self, window_id):
            pass

        def getProperty(self, key):  # noqa: N802
            return kodi.window_props.get(key, "")

        def setProperty(self, key, value):  # noqa: N802
            kodi.window_props[key] = value

        def clearProperty(self, key):  # noqa: N802
            kodi.window_props.pop(key, None)

    class Dialog:
        def notification(self, *args, **kwargs):
            kodi.dialogs.append(args)

    xbmcgui.Window = Window
    xbmcgui.Dialog = Dialog

    xbmcvfs = types.ModuleType("xbmcvfs")
    prefix = "special://profile/addon_data/service.cec.power/"

    def translate_path(path):
        if path.startswith(prefix):
            return str(kodi.profile_dir) + "/" + path[len(prefix):]
        return path

    xbmcvfs.translatePath = translate_path
    return {"xbmc": xbmc, "xbmcaddon": xbmcaddon, "xbmcgui": xbmcgui, "xbmcvfs": xbmcvfs}


def load_module(name, path, monkeypatch):
    """Load an add-on module from `path` as `name` and register it in sys.modules for the
    duration of the test (monkeypatch restores the previous entry afterwards)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def cec_msg(initiator, destination, opcode, *operands):
    """A struct cec_msg buffer as CEC_RECEIVE fills it (len @16, msg @32)."""
    buf = bytearray(56)
    data = bytes([(initiator << 4) | destination, opcode] + list(operands))
    struct.pack_into("=I", buf, 16, len(data))
    buf[32:32 + len(data)] = data
    return buf


class Env:
    """One test's world: fake Kodi, clock, TV, cec-ctl and a fresh copy of the add-on modules."""

    def __init__(self, tmp_path, monkeypatch):
        self.clock = FakeClock()
        self.kodi = FakeKodi(self.clock)
        self.kodi.profile_dir = tmp_path / "profile"
        self.tv = FakeTV()
        self.sub = FakeSubprocess(self.tv)
        self.sub.clock = self.clock
        self.kodi.on_wait = self._deliver_answers
        self.kernel = FakeCecKernel(self.tv)
        for name, module in make_modules(self.kodi, self.clock).items():
            monkeypatch.setitem(sys.modules, name, module)
        # Every add-on module is loaded fresh for each test, against this test's fake Kodi
        # modules, and registered under its real name so the service's imports find it.
        self.common = load_module("cec_common", LIB_DIR / "cec_common.py", monkeypatch)
        self.svc = load_module("cec_power", SERVICE_PY, monkeypatch)
        self.svc.time = types.SimpleNamespace(monotonic=self.clock.monotonic,
                                              sleep=self.clock.advance)
        self.svc.subprocess = self.sub
        # The in-process power probe talks to the fake kernel (cec-ctl stays the fallback).
        self.real_cec_open = self.svc._cec_open
        self.svc._cec_open = self.kernel.open
        self.svc._cec_ioctl = self.kernel.ioctl
        self.svc._cec_close = self.kernel.close
        # Kodi's process age (/proc): a Kodi that just started, unless a test says otherwise.
        self.kodi_age = 5.0
        self.svc._kodi_process_age = lambda: self.kodi_age
        self.monkeypatch = monkeypatch
        self.mon = None
        self.player = None
        self.violations = []
        self._in_follower = threading.local()

    # --- building the monitor
    def marker_path(self):
        return self.kodi.profile_dir / "tv_off_muted"

    def write_marker(self, content="held\n"):
        self.kodi.profile_dir.mkdir(parents=True, exist_ok=True)
        self.marker_path().write_text(content)

    def marker(self):
        return self.marker_path().read_text() if self.marker_path().exists() else None

    def start(self, follower=True, **settings):
        """Create the monitor without its threads; by default the follower counts as running
        (exclusive) with the adapter configured, and the TV's power is still unknown.
        The start-up switch is off unless a test asks for it (it would add a transmit and a
        known input to every other test)."""
        settings.setdefault("startup_switch_if_on", False)
        self.kodi.settings.update(settings)
        cls = self.svc.CECMonitor
        self.monkeypatch.setattr(cls, "_start_follower", lambda self_: None)
        self.monkeypatch.setattr(cls, "_start_power_watch", lambda self_: None)
        # The screensaver's standby countdown and its probe loop are real threads that wait on
        # the shared fake clock (a probe loop advances it 60 s per wait): record them instead.
        # Tests call _evaluate_and_fire_standby / _periodic_probe_loop themselves.
        self.standby_schedules = []
        self.real_start_probe_loop = cls._start_probe_loop
        def record_standby(self_, delay):
            self.standby_schedules.append(delay)
            self_._standby_cancel.clear()
            with self_._lock:
                self_._standby_due = self.clock.monotonic() + max(0, delay)

        self.monkeypatch.setattr(cls, "_schedule_standby", record_standby)
        self.monkeypatch.setattr(cls, "_start_probe_loop", lambda self_: None)
        mon = cls()
        mon._bus_lock = OwnedLock()
        mon._pause_lock = OwnedLock()
        if follower:
            mon._follower_mode = self.svc._CEC_MODE_EXCL
            mon._adapter_ready.set()
        self.mon = mon
        self.player = self.svc.CECPlayer(mon)

        def guard(what):
            # Recorded (the add-on's own try/except blocks would swallow an exception) and
            # asserted empty when the test ends.
            problem = None
            if mon._bus_lock.held_by_me():
                problem = "called Kodi ({0}) under _bus_lock".format(what)
            elif mon._pause_lock.held_by_me():
                problem = "called Kodi ({0}) under _pause_lock".format(what)
            elif what in ("Mute", "Application.SetMute") \
                    and getattr(self._in_follower, "active", False):
                problem = "mute change on the CEC follower thread: " + what
            if problem:
                self.violations.append(problem)
                raise AssertionError(problem)

        self.kodi.call_guard = guard
        return mon

    def kodi_stops_addon(self, mon=None, from_main_thread=False):
        """Kodi stops the add-on (turned off, updated, reinstalled): the abort first, then its
        main thread waits for the add-on (CScriptInvocationManager::Stop) and runs what was
        posted meanwhile only once the add-on has stopped. from_main_thread: a stop that runs
        on the main thread itself, which keeps running posted commands while it waits
        (PythonInvoker.cpp: ProcessMessages). A stop from the add-on screen, an update or a
        reinstall goes through a job thread instead (the default here)."""
        mon = mon if mon is not None else self.mon
        self.kodi.abort.set()
        self.kodi.main_thread_busy = not from_main_thread
        try:
            mon.shutdown()
        finally:
            self.kodi.main_thread_busy = False
        self.kodi.run_posted()

    def restart_addon(self, mon, gap=0.5, listened=True, **settings):
        """The add-on restarts while Kodi runs on (an update, a reinstall, off and on): the old
        copy stops (listened=True: its exclusive follower had just found nothing left to read),
        `gap` seconds pass with nobody listening, then the new copy starts and its follower
        runs the hand-over steps as _follower_supervisor does."""
        if listened:
            mon._quiet_at = self.clock.monotonic()
        self.kodi_stops_addon(mon)
        self.kodi.abort.clear()  # the new copy has its own Monitor
        self.clock.advance(gap)
        schedules = self.standby_schedules
        mon2 = self.start(**settings)
        self.standby_schedules = schedules  # one record across the restart
        mon2._handover_checked = True
        mon2._adopt_handover(mon2._follower_mode)
        mon2._start_handed_over_countdown()
        return mon2

    # --- driving it
    def deliver(self):
        """Run queued Kodi notifications and player callbacks on 'the main thread'."""
        while self.kodi.notifications or self.kodi.player_events \
                or self.kodi.monitor_events:
            queued, self.kodi.notifications = self.kodi.notifications, []
            for sender, method, data in queued:
                self.mon.onNotification(sender, method, data)
            events, self.kodi.player_events = self.kodi.player_events, []
            for event in events:
                handler = getattr(self.player, event, None)
                if handler is not None:
                    handler()
            events, self.kodi.monitor_events = self.kodi.monitor_events, []
            for event in events:
                getattr(self.mon, event)()

    def step(self, seconds=1.0):
        """One watchdog pass after `seconds`, as _power_watch_loop would run it."""
        self.clock.advance(seconds)
        self.deliver()
        kicked = self.mon._watch_kick.is_set()
        if kicked:
            self.mon._watch_kick.clear()
        self.mon._power_watch_pass(kicked)
        self.deliver()

    def run(self, seconds, step=1.0):
        elapsed = 0.0
        while elapsed < seconds - 1e-9:
            self.step(step)
            elapsed += step

    def bus(self, initiator, destination, opcode, *operands):
        """A message arriving on the CEC follower thread."""
        self._in_follower.active = True
        try:
            self.mon._handle_cec_msg(cec_msg(initiator, destination, opcode, *operands))
        finally:
            self._in_follower.active = False

    def _deliver_answers(self):
        """<Active Source> answers that are due reach the follower (called from
        Monitor.waitForAbort after the clock moved, so an answer always comes after its
        request)."""
        if self.mon is None:
            return
        now = self.clock.monotonic()
        with self.sub._lock:
            due = [a for a in self.sub.answers_due if a[0] <= now]
            self.sub.answers_due = [a for a in self.sub.answers_due if a[0] > now]
        for _, initiator, pa_hi, pa_lo in due:
            self.bus(initiator, 15, 0x82, pa_hi, pa_lo)

    def tv_on_routing(self):
        """What this TV sends when turned on with its remote: Routing Change + Set Stream Path
        to Kodi (1.0.0.0)."""
        self.tv.power = "on"
        self.bus(0, 15, 0x80, 0x00, 0x00, 0x10, 0x00)
        self.bus(0, 15, 0x86, 0x10, 0x00)

    def tv_on_after_wake(self):
        """After our wake: <Active Source> 0.0.0.0 from the TV, then the route to Kodi."""
        self.tv.power = "on"
        self.bus(0, 15, 0x82, 0x00, 0x00)
        self.bus(0, 15, 0x80, 0x00, 0x00, 0x10, 0x00)

    # --- player state (Kodi infobools: Player.HasAudio = audio-only playback)
    def play_video(self, paused=False, live=False, channel=7, pausable=True):
        """A video (live=True: PVR TV channel `channel`); pausable = Player.PauseEnabled."""
        self.kodi.infobools.update({"Player.HasMedia": True, "Player.HasVideo": True,
                                    "Player.HasAudio": False, "Player.Paused": paused,
                                    "Pvr.IsPlayingTv": live, "Player.PauseEnabled": pausable})
        self.kodi.item = ({"type": "channel", "id": channel, "label": "channel"} if live
                          else {"type": "movie", "id": 3, "label": "a video"})

    def play_live(self, paused=False, channel=7, pausable=True):
        self.play_video(paused=paused, live=True, channel=channel, pausable=pausable)

    def play_music(self, paused=False):
        self.kodi.infobools.update({"Player.HasMedia": True, "Player.HasVideo": False,
                                    "Player.HasAudio": True, "Player.Paused": paused,
                                    "Pvr.IsPlayingTv": False, "Player.PauseEnabled": True})
        self.kodi.item = {"type": "song", "id": 5, "label": "a song"}

    def stop_playback(self):
        for key in ("Player.HasMedia", "Player.HasVideo", "Player.HasAudio", "Player.Paused",
                    "Pvr.IsPlayingTv", "Player.PauseEnabled"):
            self.kodi.infobools[key] = False
        self.kodi.item = {"type": "unknown", "label": ""}

    def screensaver(self, active):
        """Kodi starts or closes the screensaver (and calls the Monitor)."""
        self.kodi.infobools["System.ScreenSaverActive"] = active
        if active:
            self.mon.onScreensaverActivated()
        else:
            self.mon.onScreensaverDeactivated()

    def join_pause_timer(self):
        timer = self.mon._pause_timer
        if timer is not None:
            timer.join(2)
        self.deliver()

    # --- reading results
    def mute_builtins(self):
        return sum(1 for command, _ in self.kodi.builtins if command == "Mute")

    def log_text(self):
        return "\n".join(msg for _, msg in self.kodi.logs)

    def tv_power(self):
        return self.mon._tv_power


@pytest.fixture
def env(tmp_path, monkeypatch):
    world = Env(tmp_path, monkeypatch)
    yield world
    assert world.violations == [], world.violations
    assert world.kodi.blocking_calls == [], world.kodi.blocking_calls
    world.kodi.abort.set()
    if world.mon is not None:
        world.mon._power_watch_stop.set()
        world.mon._follower_stop.set()
        world.mon._standby_cancel.set()
        world.mon._probe_stop.set()
        with world.mon._pause_lock:
            if world.mon._pause_timer is not None:
                world.mon._pause_timer.cancel()
        thread = world.mon._wake_thread
        if thread is not None:
            thread.join(timeout=2)
