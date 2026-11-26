"""0.7.0 behaviour the change touches: standby decisions, input-switch pause/resume, the TV
remote passthrough, speaker wake."""
import time


def popen_text(env):
    return [" ".join(cmd) for cmd in env.sub.popens]


def join_pause_timer(mon):
    timer = mon._pause_timer
    if timer is not None:
        timer.join(2)


# ------------------------------------------------------------------- standby decision
def standby(env, displayed, **settings):
    mon = env.start(**settings)
    mon._displayed_pa = displayed
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    return mon


def test_standby_fires_when_kodi_is_shown(env):
    standby(env, "1.0.0.0")
    assert any("--standby --to 15" in cmd for cmd in popen_text(env))
    # "-n" before the message: cec-ctl must not wait for (and swallow) the answer
    assert any("-n --request-active-source" in cmd for cmd in popen_text(env))
    assert "standby decision: FIRE" in env.log_text()


def test_standby_suppressed_on_another_input(env):
    standby(env, "2.0.0.0")
    assert not any("--standby" in cmd for cmd in popen_text(env))
    assert "SUPPRESS_OTHER_ACTIVE" in env.log_text()


def test_standby_suppressed_when_unknown(env):
    standby(env, None)
    assert "SUPPRESS_UNKNOWN" in env.log_text()


def test_standby_suppressed_in_gaming_mode(env):
    env.kodi.window_props["service.cec.power.gaming"] = "1"
    env.kodi.settings["gaming_mode"] = True
    standby(env, "1.0.0.0")
    assert "SUPPRESS_GAMING" in env.log_text()


def test_directed_standby_when_broadcast_is_off(env):
    standby(env, "1.0.0.0", standby_broadcast=False)
    assert any("--standby --to 0" in cmd for cmd in popen_text(env))


# ------------------------------------------------------------------- input switch
def test_switch_away_pauses_and_switch_back_resumes(env):
    mon = env.start()
    mon._displayed_pa = "1.0.0.0"
    mon._acted_pa = "1.0.0.0"
    env.play_video()
    env.bus(4, 15, 0x82, 0x20, 0x00)            # console takes over
    join_pause_timer(mon)
    assert env.kodi.pauses == 1 and env.kodi.infobools["Player.Paused"] is True
    env.bus(0, 15, 0x80, 0x20, 0x00, 0x10, 0x00)  # TV routes back to Kodi
    join_pause_timer(mon)
    assert env.kodi.pauses == 2 and env.kodi.infobools["Player.Paused"] is False
    assert any("--active-source" in cmd for cmd in popen_text(env))


def test_gaming_mode_suppresses_the_auto_pause(env):
    env.kodi.window_props["service.cec.power.gaming"] = "1"
    env.kodi.settings["gaming_mode"] = True
    mon = env.start()
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    env.bus(4, 15, 0x82, 0x20, 0x00)
    join_pause_timer(mon)
    assert env.kodi.pauses == 0


# ------------------------------------------------------------------- remote
def test_remote_key_becomes_a_kodi_button(env):
    env.start()
    env.bus(0, 4, 0x44, 0x01)
    assert ("Input.ButtonEvent", {"button": "up", "keymap": "R1"}) in env.kodi.jsonrpc_calls


def test_power_keys_are_never_forwarded(env):
    env.start()
    env.bus(0, 4, 0x44, 0x6D)
    assert not any(c[0] == "Input.ButtonEvent" for c in env.kodi.jsonrpc_calls)


def test_switched_off_key_group_is_not_forwarded(env):
    env.start(remote_numbers=False)
    env.bus(0, 4, 0x44, 0x25)
    assert not any(c[0] == "Input.ButtonEvent" for c in env.kodi.jsonrpc_calls)


def test_tv_power_query_is_answered(env):
    env.start()
    env.bus(0, 4, 0x8F)
    assert any("--report-power-status pwr-state=on" in cmd for cmd in popen_text(env))


# ------------------------------------------------------------------- speaker wake
def wait_boost(mon):
    deadline = time.monotonic() + 2
    while mon._wake_thread is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert mon._wake_thread is None


def test_speaker_wake_boosts_and_restores(env):
    mon = env.start()
    mon._start_speaker_wake("test")
    wait_boost(mon)
    assert ("Application.SetVolume", {"volume": 100}) in env.kodi.jsonrpc_calls
    assert env.kodi.volume == 53 and env.kodi.ae_muted is False
    assert env.mute_builtins() == 0


def test_speaker_wake_with_kodi_muted_unmutes_then_mutes_again(env):
    mon = env.start()
    env.kodi.user_toggle_mute()
    mon._start_speaker_wake("test")
    wait_boost(mon)
    assert env.kodi.ae_muted is True and env.kodi.volume == 53
    assert env.mute_builtins() == 2
    assert not any(c[0] == "Application.SetMute" for c in env.kodi.jsonrpc_calls)


def test_volume_changed_during_the_boost_is_kept(env):
    mon = env.start()
    with mon._wake_lock:
        mon._wake_prior = (53, False)
        mon._wake_thread = object()
    env.kodi.volume = 70
    with mon._wake_lock:
        mon._finish_speaker_wake()
    assert env.kodi.volume == 70


# ------------------------------------------------------------------- failed commands
def test_a_failed_tv_command_is_logged(env):
    mon = env.start()
    env.sub.popen_exit = 1                          # e.g. the adapter lost its address
    mon._wake_tv("screensaver dismissed -> TV wake")
    mon._reap()
    assert "screensaver dismissed -> TV wake: cec-ctl failed (exit 1)" in env.log_text()
    assert mon._procs == []


def test_commands_that_work_log_nothing_extra(env):
    mon = env.start()
    mon._wake_tv("screensaver dismissed -> TV wake")
    mon._reap()
    assert "cec-ctl failed" not in env.log_text() and mon._procs == []


def test_a_failed_adapter_setup_is_logged(env):
    mon = env.start()
    env.sub.run_exit = 2
    mon._configure_adapter()
    assert "adapter configure (cec-ctl --playback) failed (exit 2)" in env.log_text()
