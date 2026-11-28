"""The marker and Kodi 21's startup mute bug; giving the mute back when the add-on stops."""
import threading


def reach_startup_check(env, seconds=4):
    env.run(seconds)


# ------------------------------------------------------------------- startup
def test_no_marker_means_no_startup_action(env):
    mon = env.start()
    assert mon._mute_startup_pending is False
    reach_startup_check(env)
    assert env.mute_builtins() == 0


def test_marker_tv_off_kodi_startup_bug_mutes_on_the_second_toggle(env):
    env.write_marker()
    env.kodi.restart_with_saved_mute()      # audible, but "muted" inside
    env.tv.power = "silent"
    mon = env.start()
    assert mon._mute_startup_pending is True
    reach_startup_check(env)
    assert mon._tv_power is False
    assert env.mute_builtins() == 2         # 1st only cleared the inner flag
    assert env.kodi.ae_muted is True and env.kodi.m_muted is True
    assert mon._mute_owned is True and env.marker_path().exists()
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False


def test_marker_tv_on_kodi_startup_bug_repaired_with_one_silent_toggle(env):
    env.write_marker()
    env.kodi.restart_with_saved_mute()
    mon = env.start()
    reach_startup_check(env)
    assert env.mute_builtins() == 1
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False  # mute key works again
    assert not env.marker_path().exists()
    assert mon._mute_startup_pending is False
    assert "Kodi 21 restart fix" in env.log_text()


def test_marker_tv_on_without_the_bug_toggles_twice_and_ends_audible(env):
    env.write_marker()
    mon = env.start()
    reach_startup_check(env)
    assert env.mute_builtins() == 2
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False
    assert not env.marker_path().exists()
    assert mon._mute_owned is False


def test_marker_kodi_muted_tv_off_adopts_the_mute(env):
    env.write_marker()
    env.kodi.m_muted = env.kodi.ae_muted = True   # add-on restarted without Kodi restarting
    env.tv.power = "silent"
    mon = env.start()
    reach_startup_check(env)
    assert mon._mute_owned is True and env.mute_builtins() == 0
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_marker_held_kodi_muted_tv_on_gives_the_mute_back(env):
    env.write_marker("held\n")                    # the add-on's mute survived an add-on restart
    env.kodi.m_muted = env.kodi.ae_muted = True
    mon = env.start()
    reach_startup_check(env)
    assert env.kodi.ae_muted is False and mon._mute_owned is False
    assert not env.marker_path().exists()


def test_marker_released_kodi_muted_tv_on_is_left_to_the_user(env):
    env.write_marker("released\n")
    env.kodi.m_muted = env.kodi.ae_muted = True
    mon = env.start()
    reach_startup_check(env)
    assert mon._mute_owned is False and env.mute_builtins() == 0
    assert env.kodi.ae_muted is True
    assert not env.marker_path().exists()


def test_startup_check_waits_for_kodi_and_the_tv_then_gives_up(env):
    env.write_marker()
    env.kodi.restart_with_saved_mute()
    env.tv.power = "enonet"                 # TV state never becomes known
    mon = env.start()
    env.run(2)
    assert mon._mute_startup_pending is True
    env.run(26)
    assert mon._mute_startup_pending is True and env.mute_builtins() == 0
    env.run(3)
    assert mon._mute_startup_pending is False
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False
    assert not env.marker_path().exists()


def test_startup_check_with_the_feature_off_still_cleans_up(env):
    env.write_marker()
    env.kodi.restart_with_saved_mute()
    env.start(mute_on_tv_off=False)
    reach_startup_check(env)
    assert env.kodi.m_muted is False and not env.marker_path().exists()


def test_marker_is_written_before_the_first_mute(env):
    seen = []
    mon = env.start()
    env.step()
    original = env.kodi.builtin

    def spy(command, wait=False):
        seen.append(env.marker_path().exists())
        original(command, wait)

    env.kodi.builtin = spy
    env.svc.xbmc.executebuiltin = spy
    env.tv.power = "silent"
    env.run(10)
    assert mon._mute_owned is True and seen and all(seen)   # Mute and its marker


def test_unreadable_profile_folder_does_not_break_muting(env):
    env.kodi.profile_dir.parent.mkdir(parents=True, exist_ok=True)
    env.kodi.profile_dir.write_text("not a folder")   # makedirs/open will fail
    mon = env.start()
    env.step()
    env.tv.power = "silent"
    env.run(10)
    assert mon._mute_owned is True and env.kodi.ae_muted is True
    assert "could not write" in env.log_text()


# ------------------------------------------------------------------- shutdown
def owned_mute(env):
    mon = env.start()
    env.step()
    env.tv.power = "silent"
    env.run(10)
    assert mon._mute_owned is True
    return mon


def test_add_on_stop_gives_the_sound_back(env):
    mon = owned_mute(env)
    mon.shutdown()
    assert env.kodi.ae_muted is False and mon._mute_owned is False
    assert env.marker_path().exists()       # the next start's check still runs
    assert "add-on stopping -> Kodi unmuted" in env.log_text()


def test_kodi_quit_keeps_the_mute_for_the_next_start(env):
    mon = owned_mute(env)
    mon.onNotification("xbmc", "System.OnQuit", '{"exitcode":0}')
    builtins = env.mute_builtins()
    mon.shutdown()
    assert env.mute_builtins() == builtins
    assert env.kodi.ae_muted is True and env.marker_path().exists()
    assert "the next start clears it" in env.log_text()


def test_quit_without_the_onquit_notification_is_harmless(env):
    mon = owned_mute(env)
    env.kodi.messenger_running = False
    mon.shutdown()
    assert env.kodi.ae_muted is True and env.marker_path().exists()   # the toggle was dropped
    assert "add-on stopping -> Kodi unmutes once the add-on has stopped" in env.log_text()
    env.kodi.restart_with_saved_mute()    # Kodi saved its mute; it starts "muted" inside
    env.kodi.messenger_running = True
    env.start()
    env.run(5)                            # the TV is still off: muted again, flag and sound alike
    assert env.kodi.m_muted is True and env.kodi.ae_muted is True
    assert "startup: TV off -> Kodi muted" in env.log_text()


def test_shutdown_stops_a_running_watchdog_quickly(env):
    import time
    mon = env.start()
    thread = threading.Thread(target=mon._power_watch_loop, daemon=True)
    mon._power_watch_thread = thread
    thread.start()
    started = time.monotonic()
    mon.shutdown()
    assert not thread.is_alive()
    assert time.monotonic() - started < 1.5


def test_shutdown_lets_a_boost_restore_before_releasing(env):
    mon = owned_mute(env)
    mon._start_speaker_wake("test")
    mon.shutdown()
    assert mon._wake_thread is None
    assert env.kodi.ae_muted is False and env.kodi.volume == 53
