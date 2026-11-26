"""The in-process TV power probe (0.9.0): the same kernel message cec-ctl sends, read the way
_classify_power_reply reads cec-ctl's printout, on a blocking handle of its own; programming
errors fall back to cec-ctl for the session."""
import errno
import os
import struct
import threading
import time

import pytest

# --- cec-ctl's printout of a finished transmit, ported from v4l-utils 1.30.1 (cec-ctl.cpp
# transmit block, cec-info.cpp tx_status2s / rx_status2s / cec_status2s, linux/cec.h
# cec_msg_status_is_ok), written independently of the add-on's code.
_HEADER = "Transmit from Playback Device 1 to TV (4 to 0):\nGIVE_DEVICE_POWER_STATUS (0x8f)\n"
_PWR_NAMES = {0: "on", 1: "standby", 2: "to-on", 3: "to-standby"}


def status_is_ok(tx, rx):
    if tx and not tx & 0x01:
        return False
    if rx and not rx & 0x01:
        return False
    if not tx and not rx:
        return False
    return not rx & 0x04


def tx_status2s(tx):
    s = "Tx" if tx else ""
    for bit, text in ((0x01, ", OK"), (0x02, ", Arbitration Lost (1)"),
                      (0x04, ", Not Acknowledged (1)"), (0x08, ", Low Drive (1)"),
                      (0x10, ", Error (1)"), (0x40, ", Aborted"), (0x80, ", Timeout"),
                      (0x20, ", Max Retries")):
        if tx & bit:
            s += text
    return s


def rx_status2s(rx):
    s = "Rx" if rx else ""
    for bit, text in ((0x01, ", OK"), (0x02, ", Timeout"), (0x04, ", Feature Abort"),
                      (0x08, ", Aborted")):
        if rx & bit:
            s += text
    return s


def status2s(tx, rx):
    s = tx_status2s(tx) if tx else ""
    if rx:
        s = (s + ", " if s else "") + rx_status2s(rx)
    return s


def log_reply(reply):
    if reply[1] == 0x90:
        return "REPORT_POWER_STATUS (0x90):\n\tpwr-state: {0} (0x{1:02x})\n".format(
            _PWR_NAMES.get(reply[2], str(reply[2])), reply[2])
    return ("FEATURE_ABORT (0x00):\n\tabort-msg: 143 (0x8f, GIVE_DEVICE_POWER_STATUS)\n"
            "\treason: unrecognized-op (0x00)\n")


def cec_ctl_printout(tx, rx, reply):
    out = _HEADER
    if rx & (0x01 | 0x04):
        out += "    Received from TV (0):\n    " + log_reply(reply)
    out += "\tSequence: 12 Tx Timestamp: 105.513s"
    if rx:
        out += " Rx Timestamp: 105.542s\n\tApproximate response time: 29 ms"
    out += "\n"
    if not status_is_ok(tx, rx):
        out += "\t" + status2s(tx, rx) + "\n"
    return out


def kernel_result(tx, rx, reply):
    buf = bytearray(56)
    msg = reply if reply is not None else [0x40, 0x8F]
    struct.pack_into("=I", buf, 16, len(msg))
    buf[32:32 + len(msg)] = bytes(msg)
    buf[48] = 0x90
    buf[49] = rx
    buf[50] = tx
    return buf


def replies_for(rx):
    if rx & 0x04:
        return [[0x04, 0x00, 0x8F, 0x00]]                  # <Feature Abort>
    if rx & 0x01:
        return [[0x04, 0x90, value] for value in range(5)]  # <Report Power Status>
    return [None]                                          # nothing copied in


def test_reads_every_kernel_result_like_cec_ctls_printout(env):
    checked = 0
    for tx in range(256):
        for rx in range(16):
            for reply in replies_for(rx):
                inprocess = env.svc._classify_power_msg(kernel_result(tx, rx, reply))
                printout = env.svc._classify_power_reply(cec_ctl_printout(tx, rx, reply))
                assert inprocess is printout, (hex(tx), hex(rx), reply)
                checked += 1
    assert checked > 5000


@pytest.mark.parametrize("outcome,expected", [
    ("on", True), ("to-on", True), ("standby", False), ("to-standby", False),
    ("silent", False), ("silent-busy", False), ("nack", False), ("reserved", None),
    ("feature-abort", None), ("aborted", None), ("rx-aborted", None), ("arb-lost", None),
    ("enonet", None), ("unconfigured", None),
])
def test_every_outcome_matches_the_cec_ctl_reading(env, outcome, expected):
    from conftest import CEC_OUTPUTS
    mon = env.start()
    env.tv.script = [outcome]
    assert mon._probe_power(1000) is expected
    assert env.svc._classify_power_reply(CEC_OUTPUTS[outcome]) is expected


# ------------------------------------------------------------------ what is sent
@pytest.mark.parametrize("timeout", [500, 1000])
def test_sends_exactly_what_cec_ctl_sends(env, timeout):
    mon = env.start()
    assert mon._probe_power(timeout) is True
    assert env.kernel.sent == [(2, timeout, 0, bytes([0x40, 0x8F]), 0x90)]
    assert env.sub.runs == []                       # no cec-ctl process


def test_uses_its_own_blocking_handle(env, monkeypatch):
    seen = []
    monkeypatch.setattr(env.svc.os, "open", lambda path, flags: seen.append(flags) or 7)
    assert env.real_cec_open("/dev/x") == 7
    assert seen == [os.O_RDWR]                      # not O_NONBLOCK like the follower's


def test_the_fake_kernel_rejects_a_wrong_buffer_size(env):
    fd = env.kernel.open("/dev/x")
    with pytest.raises(AssertionError):
        env.kernel.ioctl(fd, env.kernel.TRANSMIT, bytearray(55))


def test_unconfigured_adapter_sends_nothing(env):
    mon = env.start()
    env.tv.script = ["unconfigured"]
    assert mon._probe_power(1000) is None
    assert env.kernel.sent == []


# ------------------------------------------------------------------ errors
@pytest.mark.parametrize("err", [errno.ENONET, errno.EBUSY, errno.EPERM, errno.ENOMEM])
def test_bus_conditions_are_unknown(env, err):
    mon = env.start()
    env.kernel.errors = [err]
    assert mon._probe_power(1000) is None
    assert mon._probe_fallback is False and mon._probe_power(1000) is True


@pytest.mark.parametrize("errs", [[errno.ENOTTY], [errno.EFAULT],
                                  [errno.EINVAL, errno.EINVAL, errno.EINVAL]])
def test_programming_errors_fall_back_to_cec_ctl(env, errs):
    mon = env.start()
    env.kernel.errors = list(errs)
    results = [mon._probe_power(1000) for _ in errs]
    assert results == [None] * len(errs) and mon._probe_fallback is True
    assert env.kernel.fds == set()                  # handle closed
    assert mon._probe_power(1000) is True
    assert env.sub.runs and env.sub.runs[-1][0] == "/usr/bin/cec-ctl"
    assert env.log_text().count("using cec-ctl from now on") == 1


def test_a_single_einval_is_a_reconfigure_race(env):
    mon = env.start()
    env.kernel.errors = [errno.EINVAL, errno.EINVAL]
    assert mon._probe_power(1000) is None and mon._probe_power(1000) is None
    assert mon._probe_power(1000) is True           # counter resets on success
    env.kernel.errors = [errno.EINVAL, errno.EINVAL]
    mon._probe_power(1000)
    mon._probe_power(1000)
    assert mon._probe_fallback is False


@pytest.mark.parametrize("err", [errno.ENODEV, errno.EBADF, errno.EIO])
def test_device_errors_reopen_the_handle(env, err):
    mon = env.start()
    assert mon._probe_power(1000) is True
    env.kernel.errors = [err]
    assert mon._probe_power(1000) is None
    assert env.kernel.fds == set()
    assert mon._probe_power(1000) is True
    assert len(env.kernel.opened) == 2


def test_device_setting_change_reopens_the_handle(env):
    mon = env.start()
    mon._probe_power(1000)
    env.kodi.settings["cec_device"] = "/nonexistent/cec1"
    mon.onSettingsChanged()
    assert mon._probe_power(1000) is True
    assert env.kernel.opened == ["/nonexistent/cec0", "/nonexistent/cec1"]
    assert env.kernel.closed == 1


def test_open_failure_is_unknown_and_logged_once(env):
    mon = env.start()
    env.kernel.open_error = errno.EACCES
    assert mon._probe_power(1000) is None and mon._probe_power(1000) is None
    assert env.log_text().count("cannot open") == 1
    env.kernel.open_error = None
    assert mon._probe_power(1000) is True
    assert "TV power probes run in-process on /nonexistent/cec0" in env.log_text()


def test_debug_log_names_the_in_process_probe(env):
    mon = env.start(debug_logging=True)
    mon._probe_power(500)
    assert "TV power probe (500 ms, in-process): on, 29 ms" in env.log_text()


# ------------------------------------------------------------------ the watchdog thread
def test_watchdog_closes_its_handle_when_it_stops(env):
    mon = env.start()
    mon._tv_power = True
    env.clock.advance(20)                          # a probe is due at the first pass
    thread = threading.Thread(target=mon._power_watch_loop, daemon=True)
    mon._power_watch_thread = thread
    thread.start()
    mon._watch_kick.set()
    deadline = time.monotonic() + 3
    while not env.kernel.sent and time.monotonic() < deadline:
        time.sleep(0.01)
    mon._power_watch_stop.set()
    mon._watch_kick.set()
    thread.join(3)
    assert not thread.is_alive() and env.kernel.sent and env.kernel.fds == set()


def test_a_slow_kernel_still_stops_inside_the_budget(env):
    """Shutdown during a probe: the kernel's wait can't be cut short, but no confirm probe
    starts after it, so the add-on stops within its 4 s budget."""
    mon = env.start()
    mon._tv_power = True
    mon._displayed_pa = "1.0.0.0"
    env.play_video()                               # 1 s watch: first probe, then a confirm
    env.tv.power = "silent"
    env.kernel.delay = 1.0
    env.clock.advance(2)
    thread = threading.Thread(target=mon._power_watch_loop, daemon=True)
    mon._power_watch_thread = thread
    thread.start()
    mon._watch_kick.set()
    deadline = time.monotonic() + 3
    while not env.kernel.sent and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()
    mon.shutdown()
    assert time.monotonic() - started < 4.0
    thread.join(3)
    assert not thread.is_alive()
    assert len(env.kernel.sent) == 1               # no confirm probe after the stop
    assert mon._tv_power is True                   # and no "off" verdict
