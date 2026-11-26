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
