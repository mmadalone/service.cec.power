"""Screensaver standby countdown while the TV is already off: no REQUEST_ACTIVE_SOURCE rounds
(checked every round) and no pointless standby, but only when a probe found the TV off
recently; a stale or wrong "off" takes today's path. The loop also stops at once when told
to (it used to sit in a 60 s Kodi wait while Kodi's callback thread waited 2 s for it)."""
import threading
import time


def queries(env):
    return sum(1 for cmd in env.sub.popens if "--request-active-source" in cmd)


def standbys(env):
    return sum(1 for cmd in env.sub.popens if "--standby" in cmd)


def run_probe_loop(env, seconds, during=None):
    """Run _periodic_probe_loop (60 s rounds) for `seconds` of fake time on this thread.
    during(elapsed) is called at every wait."""
    mon = env.mon
    start = env.clock.monotonic()
    real_wait = mon.waitForAbort

    stop = threading.Event()

    def wait(timeout=None):
        elapsed = env.clock.monotonic() - start
        if during is not None:
            during(elapsed)
        if elapsed >= seconds:
            stop.set()
        return real_wait(timeout)          # always advances the clock (no endless inner loop)

    env.monkeypatch.setattr(mon, "waitForAbort", wait)
    mon._probe_stop = stop
    mon._periodic_probe_loop(stop)


def tv_off_fresh(env, **settings):
    mon = env.start(**settings)
    env.step()
    mon._displayed_pa = "1.0.0.0"
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    return mon


def test_no_bus_queries_while_the_tv_is_off(env):
    tv_off_fresh(env)
    run_probe_loop(env, 600)
    assert queries(env) == 0


def test_bus_queries_while_the_tv_is_on(env):
    mon = env.start()
    mon._tv_power = True
    run_probe_loop(env, 600)
    assert queries(env) == 10                      # t = 0, 62, ... 558 s (2 s per probe)


def test_queries_resume_when_the_tv_comes_on_during_the_countdown(env):
    mon = tv_off_fresh(env)

    def tv_on_after_3_minutes(elapsed):
        if elapsed >= 180:
            with mon._bus_lock:
                mon._tv_power = True

    run_probe_loop(env, 600, tv_on_after_3_minutes)
    assert 6 <= queries(env) <= 8


def test_final_standby_skipped_when_a_check_just_found_the_tv_off(env):
    mon = tv_off_fresh(env)
    env.run(60)                                    # the 30 s probes keep "off" fresh
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    assert standbys(env) == 0 and queries(env) == 0
    assert "standby decision: SKIP_TV_OFF" in env.log_text()


def test_stale_off_with_the_mute_off_still_sends_standby(env):
    mon = env.start(mute_on_tv_off=False)
    mon._tv_power = True
    mon._displayed_pa = "1.0.0.0"
    env.tv.power = "silent"
    mon._request_probe()
    env.step(0.1)                                  # one requested check: TV off
    assert mon._tv_power is False
    env.run(120)                                   # nothing to watch: no more checks
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    assert standbys(env) == 1
    assert "SKIP_TV_OFF" not in env.log_text()


def test_tv_back_on_before_the_end_fires_as_today(env):
    mon = tv_off_fresh(env)
    env.tv_on_routing()                            # back on, showing Kodi
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    assert standbys(env) == 1
    assert "standby decision: FIRE" in env.log_text()


def blocking_kodi_wait(env, monkeypatch):
    """Kodi's real waitForAbort: blocks for the whole timeout unless Kodi aborts."""
    monkeypatch.setattr(env.mon, "waitForAbort",
                        lambda timeout=None: env.kodi.abort.wait(timeout))


def test_stopping_the_probe_loop_returns_at_once(env, monkeypatch):
    mon = tv_off_fresh(env)                         # TV off: the loop goes straight to its wait
    blocking_kodi_wait(env, monkeypatch)
    env.real_start_probe_loop(mon)
    thread = mon._probe_thread
    time.sleep(0.2)
    started = time.monotonic()
    mon._stop_probe_loop()                          # e.g. the screensaver closed: wake the TV now
    assert time.monotonic() - started < 0.3
    thread.join(2)
    assert not thread.is_alive()


def test_a_new_loop_never_revives_an_old_one(env, monkeypatch):
    mon = tv_off_fresh(env)
    blocking_kodi_wait(env, monkeypatch)
    env.real_start_probe_loop(mon)
    old = mon._probe_thread
    time.sleep(0.2)
    mon._stop_probe_loop()
    env.real_start_probe_loop(mon)                  # the screensaver starts again at once
    new = mon._probe_thread
    assert new is not old and new.is_alive()
    old.join(2)
    assert not old.is_alive() and new.is_alive()
    mon._stop_probe_loop()
    new.join(2)
    assert not new.is_alive()
