"""Memory soak: 24 simulated hours of normal use (films, live TV stopped and tuned in again,
music with the TV off, screensaver nights, remote keys). The add-on's own state must stay
bounded - no leftover processes, threads or queued requests, nothing uncollectable - and the
Python memory allocated by its code must not grow. No real background threads are started;
the harness's recorders are emptied before each measurement so they can't fake a leak."""
import gc
import threading
import tracemalloc

from conftest import SERVICE_PY

HOURS = 24
WARMUP_HOURS = 4
# Bytes allocated by cec_power.py and still alive after 20 more hours. Not zero: CPython keeps
# a small internal cache around open() (the marker file), measured +4.8 KB after 100 saves,
# +8.2 KB after 5,000 and +8.4 KB after 20,000 (Python 3.13.5). A real leak - anything kept per
# watchdog pass (~2,500 a simulated hour) - passes this limit within the first hours.
GROWTH_LIMIT = 32 * 1024


def clear_recorders(env):
    for record in (env.sub.runs, env.sub.popens, env.tv.probes, env.kodi.logs,
                   env.kodi.builtins, env.kodi.jsonrpc_calls, env.kodi.dialogs, env.kodi.opens):
        record.clear()


def tv_off(env):
    env.tv.power = "silent"
    env.run(20)
    env.join_pause_timer()


def tv_on(env):
    env.tv_on_routing()
    env.join_pause_timer()


def keys(env):
    for _ in range(5):
        env.bus(0, 4, 0x44, 0x01)      # "up" (not the speaker-wake key: no boost thread)
        env.bus(0, 4, 0x45)


def evening_film(env):
    env.play_video()
    env.player.onAVStarted()
    env.run(40 * 60, step=2.0)
    keys(env)
    tv_off(env)                        # paused
    env.run(18 * 60, step=5.0)
    tv_on(env)                         # resumed
    env.run(60, step=2.0)
    env.stop_playback()
    env.player.onPlayBackStopped()
    env.deliver()


def live_tv(env):
    env.play_live(channel=5)
    env.player.onAVStarted()
    env.run(30 * 60, step=2.0)
    tv_off(env)                        # paused, then stopped
    env.run(28 * 60, step=5.0)
    tv_on(env)                         # tuned in again
    env.run(60, step=2.0)
    env.stop_playback()
    env.player.onPlayBackStopped()
    env.deliver()


def music_with_the_tv_off(env):
    tv_off(env)
    env.play_music()
    env.player.onAVStarted()
    env.run(20 * 60, step=5.0)
    env.stop_playback()
    env.player.onPlayBackStopped()
    env.run(38 * 60, step=10.0)
    tv_on(env)


def screensaver_night(env):
    env.screensaver(True)
    env.mon._evaluate_and_fire_standby()   # the countdown ran out
    env.tv.power = "silent"
    env.run(30 * 60, step=10.0)
    env.screensaver(False)                 # you come back: TV wake
    tv_on(env)
    env.run(29 * 60, step=10.0)
    env.mon.onSettingsChanged()


SCENARIOS = (evening_film, live_tv, music_with_the_tv_off, screensaver_night)


def assert_bounded(env, start_threads):
    mon = env.mon
    mon._reap()
    assert mon._procs == []
    assert len(mon._probe_reqs) <= 16
    assert len(mon._off_rechecks) <= 2
    assert threading.active_count() <= start_threads


def test_24_hours_stay_bounded_and_flat(env):
    mon = env.start(input_switch_debounce_ms=0)
    mon._displayed_pa = "1.0.0.0"
    start_threads = threading.active_count()
    only_addon = [tracemalloc.Filter(True, str(SERVICE_PY))]
    tracemalloc.start()
    try:
        baseline = None
        for hour in range(HOURS):
            SCENARIOS[hour % len(SCENARIOS)](env)
            env.deliver()
            assert_bounded(env, start_threads)
            clear_recorders(env)
            if hour + 1 == WARMUP_HOURS:
                gc.collect()
                baseline = tracemalloc.take_snapshot().filter_traces(only_addon)
        gc.collect()
        final = tracemalloc.take_snapshot().filter_traces(only_addon)
    finally:
        tracemalloc.stop()
    assert gc.garbage == []
    growth = sum(stat.size_diff for stat in final.compare_to(baseline, "filename"))
    assert growth < GROWTH_LIMIT, final.compare_to(baseline, "lineno")[:5]
    # It really ran: TV-off actions happened every simulated day.
    assert env.kodi.stops >= 5 and env.kodi.pauses >= 10
