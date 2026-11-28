"""0.9.1: taking the CEC device. When Kodi updates or reinstalls the add-on it waits up to 5 s
for the old copy to stop; an old copy that overran that can still hold the exclusive follower
for a moment. A busy device is retried for _CLAIM_RETRY_S before the shared-mode fallback."""
import errno
import struct
import types

import pytest

EXCL, SHARED = 0x21, 0x11


class FakeIoctl:
    """fcntl stand-in. CEC_S_MODE: each exclusive claim takes the next `script` entry
    ("ok", "busy" or an errno); the shared mode always succeeds. CEC_ADAP_G_PHYS_ADDR: 1.0.0.0.
    on_call(n) runs before the n-th mode claim."""

    def __init__(self, svc, script, on_call=None):
        self.svc = svc
        self.script = list(script)
        self.on_call = on_call
        self.modes = []

    def ioctl(self, fd, request, arg, *rest):
        if request == self.svc.CEC_ADAP_G_PHYS_ADDR:
            arg[:] = struct.pack("=H", 0x1000)
            return 0
        if request != self.svc.CEC_S_MODE:
            raise OSError(errno.ENOTTY, "unexpected ioctl")
        mode = struct.unpack("=I", arg)[0]
        self.modes.append(mode)
        if self.on_call is not None:
            self.on_call(len(self.modes))
        if mode == SHARED:
            return arg
        step = self.script.pop(0) if self.script else "busy"
        if step == "busy":
            raise OSError(errno.EBUSY, "Device or resource busy")
        if step != "ok":
            raise OSError(step, "error")
        return arg


class FakeOs:
    """os stand-in for the supervisor: open and close are recorded, the rest is the real os."""

    def __init__(self, real):
        self._real = real
        self.opened = 0
        self.closed = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def open(self, path, flags, *args):  # noqa: A003 (os API)
        self.opened += 1
        return 100 + self.opened

    def close(self, fd):
        self.closed.append(fd)


def claim(env, script):
    mon = env.start(follower=False)
    fake = FakeIoctl(env.svc, script)
    env.svc.fcntl = types.SimpleNamespace(ioctl=fake.ioctl)
    return mon, fake


def test_free_device_is_claimed_at_once(env):
    mon, fake = claim(env, ["ok"])
    start = env.clock.monotonic()
    assert mon._claim_follower(3) == EXCL
    assert fake.modes == [EXCL]
    assert env.clock.monotonic() == start
    assert "is busy" not in env.log_text()
    assert env.kodi.dialogs == []


@pytest.mark.parametrize("busy", [1, 3, 9])
def test_busy_then_free_claims_exclusive(env, busy):
    mon, fake = claim(env, ["busy"] * busy + ["ok"])
    start = env.clock.monotonic()
    assert mon._claim_follower(3) == EXCL
    assert fake.modes == [EXCL] * (busy + 1)
    assert env.clock.monotonic() - start == pytest.approx(busy * 0.5)
    log = env.log_text()
    assert log.count("is busy -> retrying for up to 5 s") == 1
    assert "is free again after {0:.1f} s -> exclusive follower".format(busy * 0.5) in log
    assert "another CEC stack" not in log
    assert env.kodi.dialogs == []


def test_busy_throughout_falls_back_after_the_window(env):
    mon, fake = claim(env, ["busy"] * 50)
    start = env.clock.monotonic()
    assert mon._claim_follower(3) == SHARED
    assert env.clock.monotonic() - start == pytest.approx(5.0)
    assert fake.modes == [EXCL] * 11 + [SHARED]
    assert "another CEC stack" in env.log_text()
    assert len(env.kodi.dialogs) == 1
    fake.script = ["busy"] * 50
    assert mon._claim_follower(3) == SHARED
    assert len(env.kodi.dialogs) == 1  # warned once per session


@pytest.mark.parametrize("how", ["stop", "abort"])
def test_stop_during_the_retry_returns_at_once(env, how):
    mon, fake = claim(env, ["busy"] * 50)

    def stop_at_third_claim(n):
        if n == 3:
            if how == "stop":
                mon._follower_stop.set()
            else:
                env.kodi.abort.set()

    fake.on_call = stop_at_third_claim
    start = env.clock.monotonic()
    assert mon._claim_follower(3) is None
    assert env.clock.monotonic() - start <= 1.5
    assert SHARED not in fake.modes
    assert "another CEC stack" not in env.log_text()
    assert env.kodi.dialogs == []


@pytest.mark.parametrize("script", [[errno.EPERM], [errno.EINVAL], [errno.ENODEV],
                                    ["busy", errno.ENODEV]])
def test_other_errors_still_raise(env, script):
    mon, fake = claim(env, script)
    with pytest.raises(OSError) as caught:
        mon._claim_follower(3)
    assert caught.value.errno == script[-1]
    assert SHARED not in fake.modes


def test_supervisor_closes_the_device_when_stopped_mid_retry(env):
    mon, fake = claim(env, ["busy"] * 50)
    fake_os = FakeOs(env.svc.os)
    env.svc.os = fake_os
    fake.on_call = lambda n: n == 3 and mon._follower_stop.set()
    mon._follower_supervisor()
    assert fake_os.closed == [101]
    assert not mon._adapter_ready.is_set()
    assert not any("--playback" in cmd for cmd in env.sub.runs)
    log = env.log_text()
    assert "CEC follower started" not in log
    assert "CEC follower stopped" in log


def test_supervisor_sets_up_the_adapter_after_a_late_claim(env, monkeypatch):
    mon, fake = claim(env, ["busy", "busy", "ok"])
    fake_os = FakeOs(env.svc.os)
    env.svc.os = fake_os
    monkeypatch.setattr(mon, "_follower_loop", lambda fd: mon._follower_stop.set())
    mon._follower_supervisor()
    assert sum(1 for cmd in env.sub.runs if "--playback" in cmd) == 1
    assert mon._adapter_ready.is_set()
    assert "CEC follower started on {0} (mode=0x21)".format(mon.cec_device) in env.log_text()
    assert fake_os.closed == [101]


# ---------------------------------------------------------- 0.9.3: hand-over wiring
def test_the_hand_over_is_read_once_before_the_follower_counts_as_ready(env, monkeypatch):
    mon, fake = claim(env, ["ok", "ok"])
    env.svc.os = FakeOs(env.svc.os)
    seen = []
    monkeypatch.setattr(mon, "_adopt_handover", lambda mode, can_hear: seen.append(
        ("adopt", mode, can_hear, mon._adapter_ready.is_set(), mon._follower_mode)))
    monkeypatch.setattr(mon, "_start_handed_over_countdown", lambda: seen.append(
        ("countdown", mon._adapter_ready.is_set())))
    runs = []

    def loop(fd):
        runs.append(fd)
        if len(runs) == 1:
            raise OSError("bus gone")     # the supervisor starts the follower again
        mon._follower_stop.set()

    monkeypatch.setattr(mon, "_follower_loop", loop)
    mon._follower_supervisor()
    assert len(runs) == 2
    assert seen[0] == ("adopt", EXCL, True, False, None)  # no power check can run in between
    assert seen[1] == ("countdown", True)             # its probes only once the adapter is ready
    assert [s[0] for s in seen].count("adopt") == 1   # once per copy


@pytest.mark.parametrize("mode, stamped", [(EXCL, True), (SHARED, False)])
def test_only_an_exclusive_follower_with_nothing_left_to_read_marks_quiet(env, mode, stamped):
    mon = env.start(follower=False)
    mon._follower_mode = mode
    calls = []

    def select(r, w, x, timeout):
        calls.append(env.clock.monotonic())     # the wait starts here ...
        env.clock.advance(1.0)                  # ... and times out with nothing to read
        if len(calls) == 2:
            mon._follower_stop.set()
        return [], [], []

    env.svc.select = types.SimpleNamespace(select=select)
    mon._follower_loop(7)
    # Stamped with the start of the last empty wait: a message arriving as it ended is
    # never counted as heard.
    assert (mon._quiet_at == calls[-1]) is stamped


def test_a_failed_reopen_keeps_the_last_quiet_moment(env, monkeypatch):
    mon, fake = claim(env, ["ok"])
    real = FakeOs(env.svc.os)
    quiet = []

    class FlakyOs(FakeOs):
        def open(self, path, flags, *args):  # noqa: A003 (os API)
            if self.opened == 1:
                mon._follower_stop.set()
                raise OSError(errno.ENODEV, "gone")
            return super().open(path, flags, *args)

    env.svc.os = FlakyOs(real._real)

    def loop(fd):
        mon._quiet_at = env.clock.monotonic()   # heard everything up to here
        quiet.append(mon._quiet_at)
        env.clock.advance(3.0)
        raise OSError("bus gone")

    monkeypatch.setattr(mon, "_follower_loop", loop)
    mon._follower_supervisor()
    assert mon._quiet_at == quiet[0]            # not moved by the failed reopen


@pytest.mark.parametrize("why", ["no physical address", "adapter setup failed"])
def test_a_deaf_follower_doesnt_take_the_hand_over(env, monkeypatch, why):
    mon, fake = claim(env, ["ok"])
    env.svc.os = FakeOs(env.svc.os)
    if why == "no physical address":
        real_ioctl = fake.ioctl

        def ioctl(fd, request, arg, *rest):
            if request == env.svc.CEC_ADAP_G_PHYS_ADDR:
                arg[:] = struct.pack("=H", 0xFFFF)   # f.f.f.f: HDMI not connected
                return 0
            return real_ioctl(fd, request, arg, *rest)

        env.svc.fcntl = types.SimpleNamespace(ioctl=ioctl)
    else:
        monkeypatch.setattr(mon, "_configure_adapter", lambda: False)
    seen = []
    monkeypatch.setattr(mon, "_adopt_handover", lambda mode, can_hear: seen.append(can_hear))
    monkeypatch.setattr(mon, "_follower_loop", lambda fd: mon._follower_stop.set())
    mon._follower_supervisor()
    assert seen == [False]
