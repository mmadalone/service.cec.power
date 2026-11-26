"""Screensaver standby countdown while the TV is already off: no REQUEST_ACTIVE_SOURCE rounds
(checked every round) and no pointless standby, but only when a probe found the TV off
recently; a stale or wrong "off" takes today's path."""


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

    def wait(timeout=None):
        elapsed = env.clock.monotonic() - start
        if during is not None:
            during(elapsed)
        if elapsed >= seconds:
            mon._probe_stop.set()
        return real_wait(timeout)          # always advances the clock (no endless inner loop)

    env.monkeypatch.setattr(mon, "waitForAbort", wait)
    mon._probe_stop.clear()
    mon._periodic_probe_loop()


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
    assert queries(env) == 11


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
