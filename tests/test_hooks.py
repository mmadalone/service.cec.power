"""Screensaver, resume, player and notification hooks; TV messages; settings; logging."""


def tv_off(env, **settings):
    mon = env.start(**settings)
    env.step()
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    return mon


def woke_tv(env):
    return any("--image-view-on" in " ".join(cmd) for cmd in env.sub.popens)


# ------------------------------------------------------------------- screensaver
def test_music_closing_the_screensaver_with_the_tv_off_leaves_it_off(env):
    mon = tv_off(env)
    env.play_music()
    mon.onScreensaverDeactivated()
    assert not woke_tv(env)
    assert "screensaver closed by music while the TV is off" in env.log_text()


def test_video_closing_the_screensaver_with_the_tv_off_wakes_it(env):
    mon = tv_off(env)
    env.play_video()
    mon.onScreensaverDeactivated()
    assert woke_tv(env)
    assert mon._wake_sent_at is not None
    assert mon._displayed_pa == "1.0.0.0"   # self-claim, as before


def test_music_wakes_the_tv_when_keep_music_is_off(env):
    mon = tv_off(env, mute_keep_music=False)
    env.play_music()
    mon.onScreensaverDeactivated()
    assert woke_tv(env)


def test_screensaver_with_tv_on_wakes_as_before(env):
    mon = env.start()
    env.step()
    env.play_music()
    mon.onScreensaverDeactivated()
    assert woke_tv(env)


def test_screensaver_closing_with_tv_off_asks_for_a_probe(env):
    mon = tv_off(env)
    mon.onScreensaverDeactivated()
    assert mon._probe_reqs != []


# ------------------------------------------------------------------- resume / start
def test_resume_with_the_tv_known_off_wakes_it_even_if_kodi_seems_shown(env):
    mon = tv_off(env)
    mon._displayed_pa = "1.0.0.0"           # stale after our own standby
    env.play_video()
    mon._on_playback_resumed()
    assert woke_tv(env)
    assert any("--active-source" in " ".join(cmd) for cmd in env.sub.popens)


def test_resume_music_with_the_tv_off_leaves_it_off(env):
    mon = tv_off(env)
    env.play_music()
    mon._on_playback_resumed()
    assert not woke_tv(env)


def test_resume_with_tv_on_showing_kodi_does_nothing(env):
    mon = env.start()
    env.step()
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    mon._on_playback_resumed()
    assert not woke_tv(env)


def test_resume_with_tv_on_another_input_switches_as_before(env):
    mon = env.start()
    env.step()
    mon._displayed_pa = "2.0.0.0"
    env.play_music()
    mon._on_playback_resumed()
    assert woke_tv(env)


def test_playback_start_with_the_tv_believed_off_probes_now(env):
    mon = tv_off(env)
    count = len(env.tv.probes)
    env.tv.power = "on"                      # it was a false "off"
    env.play_video()
    mon._on_playback_started()
    env.step(0.1)
    assert len(env.tv.probes) == count + 1
    assert mon._tv_power is True and env.kodi.ae_muted is False


def test_player_callbacks_reach_the_monitor(env):
    mon = env.start()
    player = env.svc.CECPlayer(mon)
    for callback in (player.onAVStarted, player.onAVChange, player.onPlayBackStopped,
                     player.onPlayBackEnded, player.onPlayBackResumed):
        mon._watch_kick.clear()
        callback()
        assert mon._watch_kick.is_set()


def test_player_callback_errors_are_logged_not_raised(env, monkeypatch):
    mon = env.start()
    player = env.svc.CECPlayer(mon)

    def boom():
        raise ValueError("x")

    monkeypatch.setattr(mon, "_on_playback_started", boom)
    player.onAVStarted()
    assert "onAVStarted error: x" in env.log_text()


# ------------------------------------------------------------------- notifications
def test_volume_change_notification_wakes_the_watchdog(env):
    mon = env.start()
    mon._watch_kick.clear()
    mon.onNotification("xbmc", "Application.OnVolumeChanged", '{"muted":false,"volume":53}')
    assert mon._watch_kick.is_set()


def test_speakers_wake_notification_still_works(env):
    mon = env.start()
    mon.onNotification("service.cec.power", "Other.speakers_wake", "")
    assert ("Application.SetVolume", {"volume": 100}) in env.kodi.jsonrpc_calls


# ------------------------------------------------------------------- TV messages
def test_tv_messages_never_call_into_kodi(env):
    mon = tv_off(env)
    before = (len(env.kodi.jsonrpc_calls), len(env.kodi.builtins))
    env.bus(0, 4, 0x90, 0x01)               # power report: standby
    env.bus(0, 15, 0x36)                    # <Standby>
    env.bus(0, 15, 0x84, 0x00, 0x00, 0x00)  # some other broadcast
    env.bus(0, 15, 0x82, 0x00, 0x00)        # <Active Source> 0.0.0.0
    assert (len(env.kodi.jsonrpc_calls), len(env.kodi.builtins)) == before
    assert mon._tv_power is True


def test_standby_report_and_standby_message_ask_for_a_probe_later(env):
    mon = env.start()
    env.step()
    mon._probe_reqs = []
    env.bus(0, 4, 0x90, 0x01)
    assert mon._probe_reqs != []
    mon._probe_reqs = []
    env.bus(0, 15, 0x36)
    assert mon._probe_reqs != []
    assert "TV sent <Standby>" in env.log_text()


def test_other_tv_messages_while_off_ask_for_a_probe_at_most_every_10s(env):
    mon = tv_off(env)
    mon._probe_reqs = []
    env.bus(0, 15, 0x84, 0x00, 0x00, 0x00)
    assert mon._probe_reqs != []
    mon._probe_reqs = []
    env.bus(0, 15, 0x84, 0x00, 0x00, 0x00)
    assert mon._probe_reqs == []
    env.clock.advance(10)
    env.bus(0, 15, 0x84, 0x00, 0x00, 0x00)
    assert mon._probe_reqs != []


def test_routing_change_log_names_the_old_address(env):
    env.start()
    env.bus(0, 15, 0x80, 0x20, 0x00, 0x10, 0x00)
    assert "ROUTING_CHANGE from 2.0.0.0 -> active source = 1.0.0.0" in env.log_text()


def test_own_standby_asks_for_a_probe_after_5s(env):
    mon = env.start(standby_probe_active_source=False)
    env.step()
    mon._displayed_pa = "1.0.0.0"
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    assert any("--standby" in " ".join(cmd) for cmd in env.sub.popens)
    assert abs(mon._probe_reqs[-1] - (env.clock.monotonic() + 5)) < 1e-6


# ------------------------------------------------------------------- settings / logging
def test_older_settings_definition_without_the_new_ids(env):
    del env.kodi.settings["mute_on_tv_off"]
    del env.kodi.settings["mute_keep_music"]
    mon = env.start()
    assert mon.mute_on_tv_off is True and mon.mute_keep_music is True


def test_verbose_log_output_shows_debug_lines_at_info(env):
    mon = env.start(debug_logging=True)
    mon._log("detail", env.svc.xbmc.LOGDEBUG)
    assert (env.svc.xbmc.LOGINFO, "[service.cec.power] detail") in env.kodi.logs


def test_debug_lines_are_dropped_without_verbose(env):
    mon = env.start()
    mon._log("detail", env.svc.xbmc.LOGDEBUG)
    assert all("detail" not in msg for _, msg in env.kodi.logs)


def test_settings_log_line_mentions_the_mute_settings(env):
    env.start()
    assert "mute_tv_off=True keep_music=True" in env.log_text()
