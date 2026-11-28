"""0.9.3: never wait on Kodi's main thread. While Kodi stops the add-on (turned off, updated,
reinstalled) its main thread waits for the add-on; xbmc.executebuiltin(..., True) holds Python's
shared lock while it waits for that thread, so Kodi hung for good (seen 2026-11-28). Mute toggles
are now posted and confirmed by a SetProperty marker posted after them. The fake Kodi runs posted
builtins in order, after `gui_delay`, and not while `main_thread_busy`; any wait=True builtin, or
a Player.PlayPause / Player.Open while Kodi stops the add-on, fails the test (conftest)."""
import pathlib
import re

import pytest

KODI = "1.0.0.0"
SYNC = "service.cec.power.sync"


def tv_on(env, **settings):
    mon = env.start(**settings)
    env.step()
    assert mon._tv_power is True
    return mon


def owned_mute(env):
    """The TV went off and the add-on muted Kodi."""
    mon = tv_on(env)
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    return mon


def mutes(env):
    return env.mute_builtins()


def step_until(env, condition, passes=20):
    for _ in range(passes):
        env.step()
        if condition():
            return
    raise AssertionError("condition not reached in {0} passes".format(passes))


# ------------------------------------------------------- Kodi stops the add-on
def test_a_stop_while_holding_the_mute_gives_it_back_after_the_stop(env):
    mon = owned_mute(env)
    start = env.clock.monotonic()
    env.kodi.abort.set()
    env.kodi.main_thread_busy = True
    mon.shutdown()
    assert env.clock.monotonic() - start < 0.1          # no waiting for Kodi
    assert env.kodi.ae_muted is True                    # not yet: Kodi waits for the add-on
    env.kodi.main_thread_busy = False
    env.kodi.run_posted()                               # the stop is over
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False
    assert env.marker() == "released\n"
    assert "add-on stopping -> Kodi unmutes once the add-on has stopped" in env.log_text()


@pytest.mark.parametrize("tv, muted_after", [("silent", True), ("on", False)])
def test_the_next_copy_after_a_stop(env, tv, muted_after):
    mon = owned_mute(env)
    env.tv.power = tv
    env.restart_addon(mon)
    env.run(6)
    assert env.kodi.ae_muted is muted_after
    if muted_after:
        assert "startup: TV off -> Kodi muted" in env.log_text()


def test_a_toggle_still_pending_at_the_stop_is_counted(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 5.0                    # Kodi's main thread is busy for a while
    env.tv.power = "silent"
    env.run(10)                                 # the mute is posted but hasn't run yet
    assert env.kodi.ae_muted is False and mon._mute_post is not None
    assert mon._mute_owned is True              # tentative
    env.kodi_stops_addon(mon)
    env.clock.advance(6)                        # both toggles run after the stop, in order
    assert env.kodi.ae_muted is False
    assert mutes(env) == 2


def test_a_boost_cut_short_by_the_stop_doesnt_put_the_mute_back(env):
    mon = owned_mute(env)
    with mon._wake_lock:
        mon._wake_prior = (53, True)
        mon._wake_thread = object()
        mon._set_mute(False)                    # the boost unmutes
    assert env.kodi.ae_muted is False
    before = mutes(env)
    env.kodi.abort.set()
    env.kodi.main_thread_busy = True
    with mon._wake_lock:
        mon._finish_speaker_wake()              # the boost's worker restores on abort
    mon.shutdown()
    env.kodi.main_thread_busy = False
    env.kodi.run_posted()
    assert mutes(env) == before                 # no re-mute posted
    assert env.kodi.ae_muted is False
    assert env.marker() == "released\n"


def test_disable_then_your_mute_then_enable_leaves_your_mute_alone(env):
    mon = owned_mute(env)
    env.kodi_stops_addon(mon)                   # turned off with the TV off
    env.kodi.abort.clear()
    assert env.kodi.ae_muted is False
    env.kodi.user_toggle_mute()                 # later, your own mute
    mon2 = env.start()
    env.run(6)
    assert env.kodi.ae_muted is True and mon2._mute_owned is False
    assert "startup: Kodi is muted -> leaving that mute to you" in env.log_text()


# ------------------------------------------------------------------ Kodi slow
def test_with_kodi_slow_mute_and_unmute_end_right_without_a_second_toggle(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 3.0
    env.tv.power = "silent"
    env.run(12)
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    assert mutes(env) == 1
    env.tv_on_routing()
    env.run(6)
    assert env.kodi.ae_muted is False and mon._mute_owned is False
    assert mutes(env) == 2


def test_with_kodi_slow_the_start_up_fix_goes_on_at_the_next_pass(env):
    env.write_marker("released\n")
    env.kodi.restart_with_saved_mute()         # audible, but "muted" inside
    env.kodi.gui_delay = 3.0
    mon = tv_on(env)
    env.run(2)                                 # the check posts toggle 1; Kodi needs 3 s
    assert mon._mute_fix_step == 1 and mon._mute_startup_pending is True
    assert "service.cec.power.mute_checked" not in env.kodi.window_props
    assert env.marker() == "held\n"             # "held" while the fix runs
    env.run(3)                                 # the next pass goes on once it has run
    assert mon._mute_fix_step == 0 and mon._mute_startup_pending is False
    assert env.kodi.m_muted is False and env.kodi.ae_muted is False
    assert env.kodi.window_props.get("service.cec.power.mute_checked") == "1"
    assert "cleared any mute Kodi saved from the last session" in env.log_text()
    assert env.marker() is None


def test_a_copy_stopped_between_the_fix_toggles_leaves_a_mute_the_next_copy_gives_back(
        env, monkeypatch):
    env.write_marker("released\n")              # the usual state: not "held"
    env.kodi.restart()                          # a Kodi start without a saved mute
    mon = tv_on(env)
    real = mon._post_mute
    posts = []

    def post(expect):
        posts.append(expect)
        if len(posts) == 2:
            raise SystemExit                    # Kodi kills the copy just before toggle 2
        real(expect)

    monkeypatch.setattr(mon, "_post_mute", post)
    with pytest.raises(SystemExit):
        env.run(5)
    assert env.kodi.ae_muted is True            # toggle 1 muted (no saved flag to clear)
    assert env.marker() == "held\n"             # so the next copy knows it is the add-on's
    monkeypatch.undo()
    # Killed: no shutdown. Kodi starts the next copy (an update) in the same run.
    env.clock.advance(0.5)
    env.start()
    env.run(6)
    assert env.kodi.ae_muted is False
    assert "startup: TV on -> gave back this add-on's mute" in env.log_text()


def test_a_stop_after_the_first_fix_toggle_muted_posts_the_second(env):
    env.write_marker("released\n")
    env.kodi.restart()                          # no saved mute: toggle 1 mutes
    env.kodi.gui_delay = 3.0
    mon = tv_on(env)
    env.run(2)
    assert mon._mute_fix_step == 1 and env.kodi.ae_muted is False
    env.clock.advance(1.5)                      # toggle 1 runs, before the next pass
    assert env.kodi.ae_muted is True
    env.kodi_stops_addon(mon)                   # e.g. turned off right now
    env.clock.advance(3)                        # toggle 2, posted at the stop, runs
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False
    assert env.marker() == "released\n"


def test_a_stop_while_the_first_fix_toggle_waits_leaves_it_to_the_next_start(env):
    env.write_marker("released\n")
    env.kodi.restart()
    env.kodi.gui_delay = 3.0
    mon = tv_on(env)
    env.run(2)
    assert mon._mute_fix_step == 1
    env.kodi_stops_addon(mon)
    assert env.marker() == "held\n"
    assert "add-on stopping during the start-up mute fix -> the next start checks the mute" \
        in env.log_text()


def test_a_stop_while_the_first_start_up_mute_waits_doesnt_guess(env):
    env.write_marker("held\n")
    env.kodi.restart_with_saved_mute()         # this toggle may only clear the saved flag
    env.kodi.gui_delay = 3.0
    env.tv.power = "silent"
    mon = env.start()
    step_until(env, lambda: mon._mute_post is not None)   # TV off -> mute, posted, not run yet
    assert mon._mute_owned is True and mon._predicted_muted() is None
    env.kodi_stops_addon(mon)
    assert "add-on stopping: could not unmute Kodi" in env.log_text()   # no guessed toggle
    assert env.marker() == "held\n"
    env.clock.advance(3)                        # the toggle runs: it only cleared the flag
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False


def test_a_slow_start_up_unmute_isnt_taken_for_yours(env):
    env.write_marker("held\n")
    env.kodi.user_toggle_mute()                 # Kodi muted, by this add-on (marker "held")
    env.kodi.window_props["service.cec.power.started"] = "1"      # an add-on restart
    env.kodi.window_props["service.cec.power.mute_checked"] = "1"
    env.kodi.gui_delay = 3.0
    env.play_music()                            # TV off, but music keeps the sound on
    env.tv.power = "silent"
    mon = env.start()
    env.run(8)
    assert env.kodi.ae_muted is False
    assert "leaving the sound alone" not in env.log_text()
    assert mon._mute_override_epoch is None
    env.stop_playback()
    env.run(15)
    assert env.kodi.ae_muted is True            # muted again once the music is over


def test_an_interrupted_fix_doesnt_leave_a_held_marker_behind(env):
    env.write_marker("released\noverride\n")
    env.kodi.restart_with_saved_mute()
    env.kodi.gui_delay = 3.0
    env.tv.power = "silent"
    mon = env.start()
    step_until(env, lambda: mon._mute_fix_step == 1)
    env.kodi_stops_addon(mon)                   # toggle 1 still waiting: marker "held"
    env.kodi.abort.clear()
    env.kodi.gui_delay = 0.0
    env.clock.advance(3)
    mon2 = env.start()
    env.run(6)
    assert env.kodi.ae_muted is False and mon2._mute_owned is False
    assert env.marker() == "released\noverride\n"


def test_a_pending_fix_toggle_doesnt_stall_each_watchdog_pass(env):
    env.write_marker("released\n")
    env.kodi.restart_with_saved_mute()
    env.kodi.gui_delay = 8.0
    mon = tv_on(env)
    env.run(2)                                  # toggle 1 posted; Kodi needs 8 s
    assert mon._mute_fix_step == 1
    start = env.clock.monotonic()
    env.step()
    assert env.clock.monotonic() - start == pytest.approx(1.0)   # no extra 2 s wait


def test_a_stop_on_kodis_main_thread_unmutes_at_once(env):
    mon = owned_mute(env)
    env.kodi_stops_addon(mon, from_main_thread=True)   # it keeps running posted commands
    assert env.kodi.ae_muted is False
    assert "add-on stopping -> Kodi unmuted" in env.log_text()


# ------------------------------------------------------- nothing else waits
def test_once_kodi_stops_the_add_on_the_watchdog_changes_no_mute(env):
    mon = tv_on(env)
    env.kodi.abort.set()
    env.tv.power = "silent"
    env.run(10)
    assert mutes(env) == 0 and env.kodi.ae_muted is False
    assert mon._mute_owned is False


def test_once_kodi_stops_the_add_on_nothing_pauses_or_tunes_in(env):
    mon = tv_on(env)
    env.play_live()
    env.kodi.abort.set()
    env.tv.power = "silent"
    env.run(20)
    env.join_pause_timer()
    calls = [m for m, _ in env.kodi.jsonrpc_calls]
    assert "Player.PlayPause" not in calls and "Player.Open" not in calls
    assert env.kodi.pauses == 0 and mon._retune_channel is None


def test_set_mute_never_runs_kodi_callbacks_while_it_waits(env, monkeypatch):
    mon = tv_on(env)
    env.kodi.gui_delay = 1.0

    def no_callbacks(timeout=None):
        raise AssertionError("waitForAbort runs Kodi callbacks while _wake_lock is held")

    monkeypatch.setattr(mon, "waitForAbort", no_callbacks)
    with mon._wake_lock:
        assert mon._set_mute(True) is True
    assert env.kodi.ae_muted is True


# ----------------------------------------------------------- the marker itself
def test_the_marker_confirms_each_toggle_with_its_own_token(env):
    mon = tv_on(env)
    with mon._wake_lock:
        mon._post_mute(True)
        first = mon._mute_post[0]
        assert mon._wait_mute_post() is True
        mon._post_mute(False)
        second = mon._mute_post[0]
        assert mon._wait_mute_post() is True
    assert first != second and env.kodi.window_props[SYNC] == second
    posted = [c for c, wait in env.kodi.builtins if c.startswith("SetProperty")]
    assert posted == ["SetProperty({0},{1},home)".format(SYNC, t) for t in (first, second)]


def test_waiting_for_the_marker_gives_up_after_2_s(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 10.0
    start = env.clock.monotonic()
    with mon._wake_lock:
        mon._post_mute(True)
        assert mon._wait_mute_post() is False
    assert env.clock.monotonic() - start == pytest.approx(2.0, abs=0.05)


def test_waiting_for_the_marker_stops_at_once_on_abort(env):
    mon = tv_on(env)
    env.kodi.main_thread_busy = True
    env.kodi.abort.set()
    start = env.clock.monotonic()
    with mon._wake_lock:
        mon._post_mute(True)
        assert mon._wait_mute_post() is False
    assert env.clock.monotonic() == start
    env.kodi.main_thread_busy = False


def test_a_missing_marker_is_followed_by_a_fresh_one_before_the_mute_is_read_again(env):
    mon = tv_on(env)
    env.kodi.messenger_running = False          # Kodi drops it (only while quitting)
    with mon._wake_lock:
        mon._post_mute(True)
        assert mon._mute_post_landed() is False
        env.clock.advance(30)
        assert mon._mute_post_landed() is False     # a fresh marker goes out instead
        assert mon._predicted_muted() is None       # until it shows, the outcome is unknown
        assert "checking that Kodi runs posted commands" in env.log_text()
        env.kodi.messenger_running = True
        env.clock.advance(30)                       # and another one, which Kodi runs
        assert mon._mute_post_landed() is False
        assert mon._mute_post_landed() is True
    assert "Kodi runs posted commands again -> reading the mute afresh" in env.log_text()


def test_the_prediction_is_unknown_once_the_marker_is_overdue(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 100.0
    with mon._wake_lock:
        mon._post_mute(True)
        env.clock.advance(30)
        assert mon._predicted_muted() is None   # this very call posts the fresh marker


def test_no_builtin_waits_on_kodis_main_thread():
    lib = pathlib.Path(__file__).resolve().parent.parent / "resources" / "lib"
    for path in lib.glob("*.py"):
        for line in path.read_text().splitlines():
            if "executebuiltin(" in line and not line.lstrip().startswith("#"):
                assert not re.search(r"executebuiltin\(.*,\s*(True|wait\s*=\s*True)\s*\)", line), \
                    "{0}: {1}".format(path.name, line.strip())


def test_set_mute_posts_nothing_while_a_toggle_is_pending(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 10.0
    with mon._wake_lock:
        assert mon._set_mute(True) is None          # posted, not run within 2 s
        before = mutes(env)
        assert mon._set_mute(False) is None         # e.g. a speaker wake right after
    assert mutes(env) == before


def test_with_kodi_slow_the_watchdog_waits_instead_of_muting_again(env):
    mon = tv_on(env)
    env.kodi.gui_delay = 8.0
    env.tv.power = "silent"
    env.run(16)                                     # through the whole 8 s Kodi needs
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    assert env.log_text().count("-> Kodi muted") == 1
    assert env.mute_builtins() == 1


@pytest.mark.parametrize("what", ["pause", "resume"])
def test_once_kodi_stops_the_add_on_an_input_switch_doesnt_pause_or_resume(env, what):
    mon = tv_on(env)
    env.tv_on_routing()
    env.join_pause_timer()
    env.play_video(paused=(what == "resume"))
    if what == "resume":
        mon._we_paused = True
        env.bus(0, 15, 0x82, 0x00, 0x00)            # TV on its apps first (no pause: paused)
        env.join_pause_timer()
    env.kodi.abort.set()
    if what == "pause":
        env.bus(0, 15, 0x82, 0x00, 0x00)            # the TV switches to its apps
    else:
        env.bus(0, 15, 0x86, 0x10, 0x00)            # the TV comes back to Kodi
    env.join_pause_timer()
    assert "Player.PlayPause" not in [m for m, _ in env.kodi.jsonrpc_calls]
