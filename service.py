import errno
import fcntl
import json
import os
import select
import struct
import subprocess
import sys
import threading
import time
import xbmc
import xbmcaddon
import xbmcgui


CEC_CTL = "/usr/bin/cec-ctl"

# --- Linux kernel CEC userspace API (no CAP_NET_ADMIN needed for FOLLOWER) ---
# ioctl request codes (asm-generic _IOC, type 'a'), verified on-device against
# /usr/include/linux/cec.h on this Pi5 (kernel 6.18, aarch64).
CEC_S_MODE = 0x40046109            # _IOW('a', 9, __u32)
CEC_G_MODE = 0x80046108           # _IOR('a', 8, __u32)
CEC_RECEIVE = 0xC0386106          # _IOWR('a', 6, struct cec_msg)  (56 bytes)
CEC_ADAP_G_PHYS_ADDR = 0x80026101  # _IOR('a', 1, __u16)

# struct cec_msg is 56 bytes; we only need: len @16 (__u32), timeout @20 (__u32),
# msg[16] @32.
_CEC_MSG_SIZE = 56
_CEC_MSG_LEN_OFF = 16
_CEC_MSG_OFF = 32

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

_LA_TV = 0
_LA_BROADCAST = 0xF

_INVALID_PA = 0xFFFF
_DISPLAY_OFF = "off"  # sentinel for _displayed_pa: TV is in standby (not showing Kodi)

_PROBE_BUDGET_S = 2.0
_PROBE_POLL_S = 0.25

# TV power liveness watchdog. This TV reports power-status "on" whenever its panel is on
# — INCLUDING while its source menu is open — and gives no power-status reply only when
# actually off (standby), even though it still ACKs and keeps polling the Pi. So a single
# missing reply already means off; we just confirm with an immediate second probe to
# reject a rare one-off bus glitch, then pause. (It keeps polling in standby, so its
# spontaneous chatter is not a usable "on" signal — we must ask explicitly.)
_TV_WATCH_TICK_S = 1        # power-probe cadence while a video plays on Kodi
_TV_REPLY_TIMEOUT_MS = 500  # wait this long for the TV's power-status reply (cec-ctl default 1000)
# A remote key the TV forwards proves it is on. Holding a key floods the bus with key
# repeats, which delays the TV's power-status reply past _TV_REPLY_TIMEOUT_MS, so the
# watchdog trusts a recent key instead of the probe.
_TV_KEY_ALIVE_S = 3

_ADDON_ID = "service.cec.power"
_OSD_NAME = "Kodi"
_GAMING_MODE_PROPERTY = "service.cec.power.gaming"
_HOME_WINDOW_ID = 10000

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
_NOTIFY_SPEAKERS_WAKE = "speakers_wake"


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
        "request_active_source": [CEC_CTL, "-d", cec_device,
                                  "--request-active-source", "-n"],
    }


def _format_pa(pa):
    return "%d.%d.%d.%d" % ((pa >> 12) & 0xF, (pa >> 8) & 0xF,
                            (pa >> 4) & 0xF, pa & 0xF)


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

        # Active-source tracking. _displayed_pa = best estimate of the HDMI input
        # currently shown on the TV, taken from the most recent of (a) real CEC bus
        # broadcasts and (b) our own active-source assertions. _bus_pa_at timestamps
        # bus-only observations (for probe freshness logging). All times monotonic.
        self._displayed_pa = None
        self._displayed_at = None
        self._bus_pa_at = None

        self._screensaver_activated_at = None

        # Periodic active-source probe (while screensaver is up).
        self._probe_thread = None
        self._probe_stop = threading.Event()

        # CEC follower reader (continuous, supervised).
        self._cec_fd = None
        self._follower_thread = None
        self._follower_stop = threading.Event()

        # Pause-on-input-switch state.
        self._pause_lock = threading.Lock()
        self._pause_timer = None
        self._pending_pa = None
        self._acted_pa = None
        self._we_paused = False

        # TV power liveness watchdog state.
        self._power_watch_thread = None
        self._power_watch_stop = threading.Event()

        # TV remote passthrough state. _tv_key_at (monotonic, under _bus_lock) is the
        # last key the TV forwarded; the hold fields track the speaker-wake key.
        self._tv_key_at = None
        self._remote_lock = threading.Lock()
        self._hold_start = None
        self._hold_last = None
        self._hold_fired = False
        self._tap_timer = None
        self._busy_warned = False

        # Speaker-wake boost state (under _wake_lock).
        self._wake_lock = threading.Lock()
        self._wake_thread = None
        self._wake_until = None
        self._wake_prior = None  # (volume, muted) from before the boost

        self._home_window = xbmcgui.Window(_HOME_WINDOW_ID)
        self._read_settings()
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
        self.pause_on_tv_off = addon.getSettingBool("pause_on_tv_off")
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
            "debounce={11}ms switch_resume={12} tv_off={13} dev={14} pa={15} gaming={16}".format(
                self.standby_enabled, self.standby_delay_min, self.standby_only_if_active,
                self.standby_probe_active_source, self.standby_on_unknown_state,
                self.standby_periodic_probe_s, self.standby_broadcast, self.wake_enabled,
                self.wake_active_source, self.pause_on_input_switch,
                self.pause_resume_on_return, self.input_switch_debounce_ms,
                self.switch_source_on_resume, self.pause_on_tv_off, self.cec_device,
                self.phys_addr, gaming_setting),
            force=True,
        )
        self._log("settings: remote={0} groups={1} wake_key={2} wake_s={3}".format(
            self.remote_enabled, ",".join(sorted(self.remote_groups)) or "none",
            "0x{0:02x}".format(self.speaker_wake_code) if self.speaker_wake_code else "off",
            self.speaker_wake_seconds), force=True)

    def _read_gaming_property(self):
        return self._home_window.getProperty(_GAMING_MODE_PROPERTY) == "1"

    def _write_gaming_property(self, on):
        self._home_window.setProperty(_GAMING_MODE_PROPERTY, "1" if on else "")

    def _log(self, msg, level=xbmc.LOGINFO, force=False):
        if force or self.debug or level >= xbmc.LOGINFO:
            xbmc.log("[service.cec.power] " + msg, level)

    # --------------------------------------------------------------- transmit/fire
    def _reap(self):
        with self._procs_lock:
            self._procs = [p for p in self._procs if p.poll() is None]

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
                self._procs.append(proc)
            self._log(label)
        except Exception as exc:
            self._log("{0} failed: {1}".format(label, exc), xbmc.LOGERROR, force=True)

    def onSettingsChanged(self):
        self._read_settings()
        if not self.standby_enabled:
            self._cancel_standby_timer()

    # ------------------------------------------------------- active-source tracking
    def _update_displayed(self, pa_str, source, from_bus):
        """Record the input the TV is currently showing.

        from_bus=True  -> a real CEC broadcast we received.
        from_bus=False -> our own active-source assertion (a self-claim, always to us).
        Either path runs the pause/resume evaluation on a *transition*, so returning
        to Kodi via a wake self-claim resumes auto-paused playback and the de-dup
        tracker stays in sync; only a real bus observation updates the standby
        freshness timestamp. Most-recent wins: a later real switch-away supersedes a
        self-claim, so a stale self-claim can never spoof a standby FIRE.
        """
        with self._bus_lock:
            prev = self._displayed_pa
            now = time.monotonic()
            self._displayed_pa = pa_str
            self._displayed_at = now
            if from_bus:
                self._bus_pa_at = now
        if prev != pa_str:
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

    def _stop_follower(self):
        self._follower_stop.set()
        thread = self._follower_thread
        self._follower_thread = None
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=3)

    # --------------------------------------------------------- TV power watchdog
    def _start_power_watch(self):
        if self._power_watch_thread is not None and self._power_watch_thread.is_alive():
            return
        self._power_watch_stop.clear()
        self._power_watch_thread = threading.Thread(
            target=self._power_watch_loop, daemon=True)
        self._power_watch_thread.start()
        self._log("TV power watchdog started (pause_on_tv_off={0})".format(
            self.pause_on_tv_off), force=True)

    def _stop_power_watch(self):
        self._power_watch_stop.set()
        thread = self._power_watch_thread
        self._power_watch_thread = None
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _power_watch_loop(self):
        # Lightweight: wakes every _TV_WATCH_TICK_S, does cheap in-process checks, and
        # only touches the CEC bus when a playing TV has gone unexpectedly quiet.
        while not self._power_watch_stop.is_set():
            if self.waitForAbort(_TV_WATCH_TICK_S):
                return
            if self._power_watch_stop.is_set():
                return
            try:
                self._power_watch_tick()
            except Exception as exc:
                self._log("power watchdog error: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)

    def _power_watch_tick(self):
        if not self.pause_on_tv_off:
            return
        # Cheap info-label gate (no object construction) — when idle this is all that runs.
        if not xbmc.getCondVisibility("Player.HasVideo") \
                or xbmc.getCondVisibility("Player.Paused"):
            return
        with self._bus_lock:
            displayed = self._displayed_pa
        # Only our case: a video is playing and the TV should be showing Kodi. If the
        # TV is on another input the input-switch path already handled the pause.
        if displayed != self.phys_addr:
            return
        # The TV reports "on" whenever its panel is on (menu included), so one missing
        # power-status reply already means off — confirm immediately to reject a one-off
        # bus glitch, then pause. A key the TV just forwarded also means on (and while a
        # key is held its repeats delay the reply past our timeout).
        if self._tv_key_recent() or self._tv_reports_on():
            return
        if self._tv_key_recent() or self._tv_reports_on():
            return
        self._log("TV reports no power status (off) while playing on Kodi -> pausing",
                  force=True)
        self._update_displayed(_DISPLAY_OFF, "TV-off", from_bus=True)

    def _tv_reports_on(self):
        """True only if the TV actively reports power-status 'on' (its panel is on, menu
        or not). False when it does not reply (off/standby). On any probe error, assume
        on so we never pause on a probe failure."""
        try:
            out = subprocess.run(
                [CEC_CTL, "-d", self.cec_device, "--to", "0",
                 "--give-device-power-status", "--timeout", str(_TV_REPLY_TIMEOUT_MS)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=4, text=True).stdout
        except Exception as exc:
            self._log("TV power probe error: {0}".format(exc), xbmc.LOGWARNING)
            return True
        return "pwr-state: on" in out

    def _tv_key_recent(self):
        with self._bus_lock:
            at = self._tv_key_at
        return at is not None and time.monotonic() - at < _TV_KEY_ALIVE_S

    def _configure_adapter(self):
        """Claim the Playback logical address so the adapter stays configured and
        the follower can receive. Required now that Kodi's libCEC is disabled.

        This is the configuration the TV was verified to forward its remote keys to:
        CEC 2.0 with an OSD name and the RC-profile menu flags (SUBTITLE is only
        forwarded with these). --no-rc-passthrough stops the kernel from also turning
        the keys into keyboard events, which Kodi would read on top of our buttons."""
        try:
            subprocess.run([CEC_CTL, "-d", self.cec_device, "--playback",
                            "--osd-name", _OSD_NAME, "--no-rc-passthrough",
                            "--rc-src-dev-root", "--rc-src-dev-setup", "--rc-src-contents",
                            "--rc-src-media-top", "--rc-src-media-context"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5)
        except Exception as exc:
            self._log("adapter configure (cec-ctl --playback) failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)

    def _assert_phys_addr(self, fd):
        try:
            buf = bytearray(2)
            fcntl.ioctl(fd, CEC_ADAP_G_PHYS_ADDR, buf)
            pa = struct.unpack('=H', bytes(buf))[0]
            if pa == _INVALID_PA:
                self._log(
                    "WARNING: {0} reports physical address f.f.f.f (unconfigured); "
                    "CEC reception will NOT work on this device".format(self.cec_device),
                    xbmc.LOGERROR, force=True)
            else:
                self._log("CEC adapter physical address = {0}".format(_format_pa(pa)),
                          force=True)
        except Exception as exc:
            self._log("could not read physical address: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)

    def _claim_follower(self, fd):
        """Become the exclusive follower and return the mode set. If another CEC stack
        already is (Kodi's own CEC Adapter / libCEC), warn and fall back to a
        non-exclusive follower; the adapter configuration is then left to that stack,
        since reconfiguring it underneath libCEC only makes the two fight."""
        try:
            fcntl.ioctl(fd, CEC_S_MODE, struct.pack('=I', _CEC_MODE_EXCL))
            return _CEC_MODE_EXCL
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise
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
                if mode == _CEC_MODE_EXCL:
                    self._configure_adapter()
                self._assert_phys_addr(fd)
                self._cec_fd = fd
                self._log("CEC follower started on {0} (mode=0x{1:02x})".format(
                    self.cec_device, mode), force=True)
                backoff = 1.0
                self._follower_loop(fd)
            except Exception as exc:
                self._log("CEC follower error: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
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
            try:
                ready, _, _ = select.select([fd], [], [], 1.0)
            except (OSError, ValueError):
                return
            if not ready:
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
        if opcode in (OP_USER_CONTROL_PRESSED, OP_USER_CONTROL_RELEASED):
            if initiator == _LA_TV:
                with self._bus_lock:
                    self._tv_key_at = time.monotonic()
                if opcode == OP_USER_CONTROL_PRESSED and length >= 3:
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
        # NB: we intentionally do NOT act on a received <Standby>. This TV sends none on
        # power-off (the power watchdog handles that); a <Standby> we *do* see comes from
        # another source (e.g. the console going to standby as it loses the active-source
        # claim), which must not pause Kodi.
        if opcode == OP_ACTIVE_SOURCE and length >= 4:
            pa = (msg[2] << 8) | msg[3]
            name = 'ACTIVE_SOURCE'
        elif opcode == OP_SET_STREAM_PATH and length >= 4:
            pa = (msg[2] << 8) | msg[3]
            name = 'SET_STREAM_PATH'
        elif opcode == OP_ROUTING_CHANGE and length >= 6:
            pa = (msg[4] << 8) | msg[5]   # new-phys-addr
            name = 'ROUTING_CHANGE'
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

    # ------------------------------------------------------------ active-source probe
    def _start_probe_loop(self):
        if not self.standby_probe_active_source:
            return
        if self.standby_periodic_probe_s <= 0:
            return
        with self._state_lock:
            if self._probe_thread is not None and self._probe_thread.is_alive():
                return
            self._probe_stop.clear()
            self._probe_thread = threading.Thread(
                target=self._periodic_probe_loop, daemon=True)
            self._probe_thread.start()
        self._log("periodic probe loop started (every {0}s)".format(
            self.standby_periodic_probe_s))

    def _stop_probe_loop(self):
        with self._state_lock:
            thread = self._probe_thread
            self._probe_thread = None
            self._probe_stop.set()
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2)
            self._log("periodic probe loop stopped")

    def _periodic_probe_loop(self):
        try:
            self._probe_active_source()
        except Exception as exc:
            self._log("periodic probe exception: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)
        while not self._probe_stop.is_set():
            interval = max(1, int(self.standby_periodic_probe_s))
            if self.waitForAbort(interval):
                return
            if self._probe_stop.is_set():
                return
            try:
                self._probe_active_source()
            except Exception as exc:
                self._log("periodic probe exception: {0}".format(exc),
                          xbmc.LOGWARNING, force=True)

    def _probe_active_source(self, budget_s=_PROBE_BUDGET_S):
        """Broadcast REQUEST_ACTIVE_SOURCE; the active source (if any) replies and
        the follower records it. Best-effort: confirms 'another source is active'
        reliably; cannot positively confirm us (nobody answers for Kodi)."""
        probe_start = time.monotonic()
        self._fire("request_active_source", "probe: REQUEST_ACTIVE_SOURCE broadcast")
        deadline = probe_start + budget_s
        while time.monotonic() < deadline:
            if self.waitForAbort(_PROBE_POLL_S):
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

    def _schedule_standby(self, delay_secs):
        self._cancel_standby_timer()
        self._standby_cancel.clear()
        with self._lock:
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
        self._delayed_standby()

    def _cancel_standby_timer(self):
        self._standby_cancel.set()
        with self._lock:
            thread = self._standby_thread
            self._standby_thread = None
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=2)
            self._log("standby timer cancelled")
        self._stop_probe_loop()

    # ------------------------------------------------------------ screensaver hooks
    def onScreensaverActivated(self):
        self._cancel_standby_timer()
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
        if not self.wake_enabled:
            self._log("screensaver dismissed; TV wake disabled in settings")
            return
        self._fire("image_view_on", "screensaver dismissed -> TV wake")
        if self.wake_active_source:
            self._fire("active_source", "  + active source (HDMI input switch)")
            self._update_displayed(self.phys_addr, "self-claim", from_bus=False)

    # ------------------------------------------------------ pause on input switch
    def _schedule_pause_eval(self, pa_str):
        if not self.pause_on_input_switch:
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
        with self._pause_lock:
            pa_str = self._pending_pa
            if pa_str == self._acted_pa:
                return
            self._acted_pa = pa_str
        try:
            if pa_str == self.phys_addr:
                self._maybe_resume()
            else:
                self._maybe_pause(pa_str)
        except Exception as exc:
            self._log("pause/resume eval failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)

    def _maybe_pause(self, pa_str):
        if self._read_gaming_property():
            return
        player = xbmc.Player()
        if player.isPlayingVideo() and not xbmc.getCondVisibility("Player.Paused"):
            player.pause()
            self._we_paused = True
            reason = ("TV standby" if pa_str == _DISPLAY_OFF
                      else "input switched to {0}".format(pa_str))
            self._log("{0} -> pause Kodi playback".format(reason), force=True)

    def _maybe_resume(self):
        if not self.pause_resume_on_return:
            self._we_paused = False
            return
        if self._we_paused and xbmc.getCondVisibility("Player.Paused") \
                and xbmc.Player().isPlaying():
            xbmc.Player().pause()
            self._log("input returned to Kodi -> resume playback", force=True)
        self._we_paused = False

    def _on_playback_resumed(self):
        # Kodi playback was un-paused. The user is now driving playback, so we no
        # longer "own" any pause. If the TV is currently on another input, pull it
        # back to Kodi (One Touch Play) so resuming actually shows Kodi on screen.
        self._we_paused = False
        if not self.switch_source_on_resume:
            return
        with self._bus_lock:
            displayed = self._displayed_pa
        if displayed == self.phys_addr:
            return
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
            self._start_speaker_wake("held {0} key".format(button))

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
                    self._jsonrpc("Application.SetMute", {"mute": False})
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
                # Kodi is exiting: restore now so the boosted volume is never saved.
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
            if muted and not now_muted:
                self._jsonrpc("Application.SetMute", {"mute": True})
        except Exception as exc:
            self._log("speaker wake restore failed: {0}".format(exc),
                      xbmc.LOGWARNING, force=True)

    def _stop_speaker_wake(self):
        thread = self._wake_thread
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=3)


class CECPlayer(xbmc.Player):
    """Bridges Kodi player events to the monitor (Monitor can't see player events)."""

    def __init__(self, monitor):
        super().__init__()
        self._mon = monitor

    def onPlayBackResumed(self):
        try:
            self._mon._on_playback_resumed()
        except Exception as exc:
            xbmc.log("[service.cec.power] onPlayBackResumed error: {0}".format(exc),
                     xbmc.LOGWARNING)


def _run_script_entry(argv):
    """Handle RunScript(service.cec.power, gaming=on|off|toggle) and
    RunScript(service.cec.power, speakers=wake) invocations.

    Returns True if this invocation was a script call (and was handled);
    False if it should fall through to service startup.
    """
    if len(argv) <= 1:
        return False
    if any(arg.strip().lower() == "speakers=wake" for arg in argv[1:]):
        # The boost itself runs in the service: one at a time, restored on exit.
        xbmc.executebuiltin("NotifyAll({0},{1})".format(_ADDON_ID, _NOTIFY_SPEAKERS_WAKE))
        return True
    target = None
    for arg in argv[1:]:
        if arg.startswith("gaming="):
            target = arg.split("=", 1)[1].strip().lower()
            break
    if target is None:
        return False
    win = xbmcgui.Window(_HOME_WINDOW_ID)
    current = win.getProperty(_GAMING_MODE_PROPERTY) == "1"
    if target in ("on", "1", "true"):
        new_val = True
    elif target in ("off", "0", "false"):
        new_val = False
    elif target == "toggle":
        new_val = not current
    else:
        xbmc.log("[service.cec.power] script: unknown gaming arg {0!r}".format(
            target), xbmc.LOGWARNING)
        return True
    win.setProperty(_GAMING_MODE_PROPERTY, "1" if new_val else "")
    try:
        xbmcaddon.Addon().setSettingBool("gaming_mode", new_val)
    except Exception as exc:
        xbmc.log("[service.cec.power] script: setSettingBool failed: {0}".format(
            exc), xbmc.LOGWARNING)
    xbmc.log("[service.cec.power] gaming-mode -> {0}".format(new_val),
             xbmc.LOGINFO)
    return True


if __name__ == "__main__":
    if _run_script_entry(sys.argv):
        sys.exit(0)
    monitor = CECMonitor()
    player = CECPlayer(monitor)
    xbmc.log("[service.cec.power] started", xbmc.LOGINFO)
    while not monitor.abortRequested():
        if monitor.waitForAbort(60):
            break
        monitor._reap()
    monitor._cancel_standby_timer()
    monitor._stop_pause_timer()
    monitor._stop_remote()
    monitor._stop_speaker_wake()
    monitor._stop_power_watch()
    monitor._stop_follower()
    monitor._reap()
    del player
    xbmc.log("[service.cec.power] stopped", xbmc.LOGINFO)
