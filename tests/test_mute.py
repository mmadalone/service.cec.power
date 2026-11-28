"""Mute while the TV is off: who mutes, who unmutes, and whose choice wins."""


def tv_goes_off(env):
    """Start with the TV on, then the user switches it off with its remote; returns after the
    idle probe found it off (and the add-on reacted)."""
    mon = env.start()
    env.step()
    assert mon._tv_power is True
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    return mon


def jsonrpc_setmute_calls(env):
    return [c for c in env.kodi.jsonrpc_calls if c[0] == "Application.SetMute"]


# ------------------------------------------------------------------- basic mute
def test_idle_tv_off_mutes_once_with_the_builtin(env):
    mon = tv_goes_off(env)
    assert env.kodi.ae_muted is True and env.kodi.m_muted is True
    assert mon._mute_owned is True
    assert env.mute_builtins() == 1
    assert ("Mute", False) in env.kodi.builtins       # posted, never wait=True
    assert not any(wait for _, wait in env.kodi.builtins)
    assert jsonrpc_setmute_calls(env) == []        # never JSON-RPC SetMute (AirPlay DACP)
    assert env.marker_path().exists()
    assert "TV off -> Kodi muted" in env.log_text()
    env.run(60)
    assert env.mute_builtins() == 1                # no repeated toggling


def test_tv_on_with_its_remote_unmutes(env):
    mon = tv_goes_off(env)
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is False and env.kodi.m_muted is False
    assert mon._mute_owned is False
    assert env.mute_builtins() == 2
    assert "TV on -> Kodi unmuted" in env.log_text()


def test_tv_on_after_our_wake_unmutes_at_its_first_message(env):
    tv_goes_off(env)
    env.bus(0, 15, 0x82, 0x00, 0x00)   # <Active Source> 0.0.0.0, nothing else yet
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_remote_key_from_tv_unmutes(env):
    tv_goes_off(env)
    env.bus(0, 4, 0x44, 0x01)
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_tv_power_poll_is_not_tv_on_evidence(env):
    mon = tv_goes_off(env)
    env.bus(0, 4, 0x8F)                # the TV polls us in standby too
    env.step(0.1)
    assert mon._tv_power is False and env.kodi.ae_muted is True


def test_console_active_source_is_not_tv_on_evidence(env):
    mon = tv_goes_off(env)
    env.bus(4, 15, 0x82, 0x20, 0x00)
    env.step(0.1)
    assert mon._tv_power is False and env.kodi.ae_muted is True


def test_false_off_is_undone_by_the_quick_recheck(env):
    mon = tv_goes_off(env)
    env.tv.power = "on"                 # it was on after all, and silent on the bus
    env.run(3)
    assert mon._tv_power is True
    assert env.kodi.ae_muted is False


# ------------------------------------------------------------------- whose choice
def test_a_mute_the_user_set_before_tv_off_is_never_undone(env):
    mon = env.start()
    env.step()
    env.kodi.user_toggle_mute()        # user mutes with the TV on
    env.deliver()
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False and mon._mute_owned is False
    env.tv_on_routing()
    env.run(5)
    assert env.kodi.ae_muted is True   # still the user's mute
    assert env.mute_builtins() == 0


def test_user_unmute_while_off_wins_until_the_tv_has_been_on(env):
    mon = tv_goes_off(env)
    env.kodi.user_toggle_mute()        # user unmutes from the UC Remote
    env.step(0.1)                      # OnVolumeChanged -> kick -> re-read
    assert mon._mute_owned is False
    assert "leaving the sound alone" in env.log_text()
    env.run(120)
    assert env.kodi.ae_muted is False  # not re-muted while the TV stays off
    env.tv_on_routing()
    env.step(0.1)
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    assert env.kodi.ae_muted is True   # next TV-off period: muted again


def test_override_lapses_after_a_quick_on_off_cycle_between_passes(env):
    mon = tv_goes_off(env)
    env.kodi.user_toggle_mute()
    env.step(0.1)
    mon._set_tv_power(True, "test")    # TV on and off again before the next pass
    mon._set_tv_power(False, "test")
    env.step(0.1)
    assert env.kodi.ae_muted is True


def test_muting_is_not_retried_at_once_when_it_did_not_take(env):
    mon = env.start()
    env.step()
    env.kodi.messenger_running = False  # Kodi drops the posted toggle (only while quitting)
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is False
    tries = env.mute_builtins()
    env.run(15)
    assert env.mute_builtins() == tries          # no new toggle while the last one is pending
    env.kodi.messenger_running = True
    env.run(15)                                  # after 30 s a fresh marker runs: muted again
    assert "a posted mute toggle hasn't run in Kodi for 30 s" in env.log_text()
    assert "Kodi runs posted commands again -> reading the mute afresh" in env.log_text()
    assert env.kodi.ae_muted is True and mon._mute_owned is True


# ------------------------------------------------------------------- music
def test_music_started_with_the_tv_off_plays_and_remutes_10s_after_it_stops(env):
    mon = tv_goes_off(env)
    env.play_music()
    mon._on_playback_started()         # onAVStarted
    env.step(0.1)
    assert env.kodi.ae_muted is False
    assert "music playing with the TV off -> Kodi unmuted" in env.log_text()
    env.run(30)
    assert env.kodi.ae_muted is False
    env.stop_playback()
    mon._kick_watch()                  # onPlayBackStopped
    env.run(9)
    assert env.kodi.ae_muted is False
    env.run(2)
    assert env.kodi.ae_muted is True and mon._mute_owned is True


def test_music_playing_when_the_tv_goes_off_is_never_muted(env):
    mon = env.start()
    env.step()
    env.play_music()
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    assert env.kodi.ae_muted is False and env.mute_builtins() == 0


def test_keep_music_off_mutes_music_too(env):
    mon = env.start(mute_keep_music=False)
    env.step()
    env.play_music()
    env.tv.power = "silent"
    env.step()
    assert mon._tv_power is False
    assert env.kodi.ae_muted is True


def test_paused_music_still_counts_as_music(env):
    tv_goes_off(env)
    env.play_music(paused=True)
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_video_with_the_tv_off_stays_muted(env):
    tv_goes_off(env)
    env.play_video()
    env.step(0.1)
    assert env.kodi.ae_muted is True


# ------------------------------------------------------------------- settings / stack
def test_switching_the_setting_off_gives_the_sound_back(env):
    mon = tv_goes_off(env)
    env.kodi.settings["mute_on_tv_off"] = False
    mon.onSettingsChanged()
    env.step(0.1)
    assert env.kodi.ae_muted is False and mon._mute_owned is False


def test_libcec_fallback_releases_the_mute(env):
    mon = tv_goes_off(env)
    mon._follower_mode = env.svc._CEC_MODE
    mon._kick_watch()
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_follower_restarting_holds_the_mute(env):
    mon = tv_goes_off(env)
    mon._follower_mode = None
    mon._kick_watch()
    env.run(5)
    assert env.kodi.ae_muted is True and mon._mute_owned is True


def test_gaming_mode_does_not_block_the_mute(env):
    env.kodi.window_props["service.cec.power.gaming"] = "1"
    env.kodi.settings["gaming_mode"] = True
    tv_goes_off(env)
    assert env.kodi.ae_muted is True


def test_quitting_stops_mute_changes(env):
    mon = tv_goes_off(env)
    mon.onNotification("xbmc", "System.OnQuit", '{"exitcode":0}')
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is True and mon._mute_owned is True


# ------------------------------------------------------------------- speaker wake
def fake_boost(mon, prior_muted):
    """A speaker-wake boost in progress, without its worker thread."""
    with mon._wake_lock:
        mon._wake_prior = (53, prior_muted)
        mon._wake_thread = object()


def end_boost(mon):
    with mon._wake_lock:
        mon._finish_speaker_wake()


def test_boost_while_off_is_not_taken_for_a_user_unmute(env):
    mon = tv_goes_off(env)
    fake_boost(mon, prior_muted=True)
    with mon._wake_lock:
        mon._set_mute(False)           # what _start_speaker_wake does
    env.step(0.1)
    assert mon._mute_owned is True     # not an override
    end_boost(mon)
    env.step(0.1)
    assert env.kodi.ae_muted is True and mon._mute_owned is True


def test_tv_on_during_a_boost_ends_unmuted(env):
    mon = tv_goes_off(env)
    fake_boost(mon, prior_muted=True)
    with mon._wake_lock:
        mon._set_mute(False)
    env.tv_on_routing()
    env.step(0.1)
    assert mon._wake_prior == (53, False) and mon._mute_owned is False
    end_boost(mon)
    env.step(0.1)
    assert env.kodi.ae_muted is False


def test_tv_off_during_a_boost_mutes_when_it_ends(env):
    mon = env.start()
    env.step()
    fake_boost(mon, prior_muted=False)
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    assert env.kodi.ae_muted is False               # boost still running
    assert mon._wake_prior == (53, True) and mon._mute_owned is True
    end_boost(mon)
    assert env.kodi.ae_muted is True


def test_boost_with_the_users_own_mute_is_not_taken_over(env):
    mon = env.start()
    env.step()
    env.kodi.user_toggle_mute()
    env.deliver()
    fake_boost(mon, prior_muted=True)
    with mon._wake_lock:
        mon._set_mute(False)
    env.tv.power = "silent"
    env.run(10)
    assert mon._mute_owned is False and mon._wake_prior == (53, True)
    end_boost(mon)
    env.tv_on_routing()
    env.run(3)
    assert env.kodi.ae_muted is True                # the user's mute stays


def wait_for_boost_end(mon, seconds=2.0):
    import time
    deadline = time.monotonic() + seconds   # real time: the worker runs on the fake clock
    while mon._wake_thread is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert mon._wake_thread is None


def test_real_speaker_wake_while_off_ends_muted(env):
    mon = tv_goes_off(env)
    mon._start_speaker_wake("test")
    wait_for_boost_end(mon)
    env.step(0.1)
    assert ("Application.SetVolume", {"volume": 100}) in env.kodi.jsonrpc_calls
    assert env.kodi.volume == 53
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    assert jsonrpc_setmute_calls(env) == []
