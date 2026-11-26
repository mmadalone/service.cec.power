"""Watchdog: when it probes, and when two silent probes become an "off" verdict."""


def learn_on(env):
    mon = env.start()
    env.step()
    assert mon._tv_power is True
    return mon


# ------------------------------------------------------------------------- cadence
def test_first_probe_waits_for_the_adapter(env):
    mon = env.start()
    mon._adapter_ready.clear()
    env.run(3)
    assert env.tv.probes == []
    mon._adapter_ready.set()
    env.step()
    assert env.tv.probes == [1000]
    assert mon._tv_power is True


def test_idle_with_mute_on_probes_every_10s(env):
    learn_on(env)
    count = len(env.tv.probes)
    env.run(9)
    assert len(env.tv.probes) == count
    env.step()
    assert len(env.tv.probes) == count + 1
    assert env.tv.probes[-1] == 1000


def test_video_on_kodi_probes_every_second_with_500ms(env):
    mon = learn_on(env)
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    count = len(env.tv.probes)
    env.run(3)
    assert env.tv.probes[count:] == [500, 500, 500]


def test_music_kept_audible_uses_the_slow_cadence(env):
    learn_on(env)
    env.play_music()
    count = len(env.tv.probes)
    env.run(9)
    assert len(env.tv.probes) == count


def test_music_with_keep_music_off_uses_the_fast_cadence(env):
    learn_on(env)
    env.kodi.settings["mute_keep_music"] = False
    env.mon.onSettingsChanged()
    env.play_music()
    count = len(env.tv.probes)
    env.run(3)
    assert env.tv.probes[count:] == [500, 500, 500]


def test_pause_only_and_idle_never_probes(env):
    mon = env.start(mute_on_tv_off=False)
    env.run(30)
    assert env.tv.probes == []
    assert mon._tv_power is None


def test_requests_are_dropped_when_nothing_is_watched(env):
    mon = env.start(mute_on_tv_off=False, tv_off_video=0, tv_off_livetv=0,
                    switch_source_on_resume=False)
    mon._request_probe()
    env.step()
    assert env.tv.probes == []
    assert mon._probe_reqs == []


def test_request_runs_at_once_and_one_made_during_a_probe_is_kept(env):
    mon = learn_on(env)
    env.tv.script = [lambda: (mon._request_probe(), "on")[1]]
    mon._request_probe()
    env.step(0.1)
    assert len(env.tv.probes) == 2          # startup probe + requested one
    assert mon._probe_reqs != []            # the request made during that probe survives
    env.step(0.1)
    assert len(env.tv.probes) == 3


def test_delayed_request_waits(env):
    mon = learn_on(env)
    count = len(env.tv.probes)
    mon._request_probe(5.0)
    env.run(4)
    assert len(env.tv.probes) == count
    env.step()
    assert len(env.tv.probes) == count + 1


def test_unknown_results_back_off_to_the_idle_cadence(env):
    mon = env.start()
    env.tv.power = "enonet"
    env.run(5)
    assert len(env.tv.probes) == 5 and mon._tv_power is None
    assert "inconclusive 5 times" in env.log_text()
    env.run(9)
    assert len(env.tv.probes) == 5
    env.step()
    assert len(env.tv.probes) == 6


def test_off_rechecks_at_3_and_10s_then_every_30s(env):
    mon = learn_on(env)
    env.tv.power = "silent"
    env.run(10)                       # idle probe at 10 s: silent + confirm -> off
    assert mon._tv_power is False
    count = len(env.tv.probes)
    env.run(3)
    assert len(env.tv.probes) == count + 1
    env.run(7)
    assert len(env.tv.probes) == count + 2
    env.run(29)
    assert len(env.tv.probes) == count + 2
    env.step()
    assert len(env.tv.probes) == count + 3


def test_only_one_probe_in_flight(env):
    learn_on(env)
    env.tv.power = "silent"
    env.run(40)
    assert env.kernel.max_inflight == 1


def test_probe_power_is_only_called_by_the_watchdog_pass(env):
    import inspect
    source = inspect.getsource(env.svc)
    callers = [line.strip() for line in source.splitlines() if "self._probe_power(" in line]
    assert len(callers) == 2 and all("first =" in c or "second =" in c for c in callers)


# ------------------------------------------------------------------------- verdicts
def test_two_silent_probes_make_off(env):
    mon = learn_on(env)
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    assert env.tv.probes[-2:] == [1000, 1000]
    assert "TV power: on -> off (no power-status reply)" in env.log_text()


def test_one_silent_probe_then_on_keeps_on(env):
    mon = learn_on(env)
    env.tv.script = ["silent", "on"]
    env.run(10)
    assert mon._tv_power is True


def test_to_on_reply_counts_as_on(env):
    mon = env.start()
    env.tv.power = "to-on"
    env.step()
    assert mon._tv_power is True


def test_tv_message_during_the_probes_rejects_off(env):
    mon = learn_on(env)

    def routing_then_silent():
        env.bus(0, 15, 0x80, 0x00, 0x00, 0x10, 0x00)
        return "silent"

    env.tv.script = ["silent", routing_then_silent]
    env.run(10)
    assert mon._tv_power is True
    assert "the TV just sent a message" in env.log_text()


def test_late_power_report_during_the_probes_rejects_off(env):
    mon = learn_on(env)

    def late_reply_then_silent():
        env.bus(0, 4, 0x90, 0x00)     # reply to probe 1 that came after cec-ctl gave up
        return "silent"

    env.tv.script = ["silent", late_reply_then_silent]
    env.run(10)
    assert mon._tv_power is True


def test_no_off_verdict_while_the_tv_wakes_up(env):
    mon = learn_on(env)
    mon._mark_wake_sent()
    env.tv.power = "silent"
    mon._request_probe()
    env.step(0.1)
    assert mon._tv_power is True
    assert "the TV is still waking up" in env.log_text()
    env.run(8)
    mon._request_probe()
    env.step(0.1)
    assert mon._tv_power is False


def test_input_change_during_the_probes_rejects_off(env):
    mon = learn_on(env)

    def console_then_silent():
        env.bus(4, 15, 0x82, 0x20, 0x00)  # console claims active source (not TV evidence)
        return "silent"

    env.tv.script = ["silent", console_then_silent]
    env.run(10)
    assert mon._tv_power is True
    assert "the TV changed input meanwhile" in env.log_text()


def test_recent_remote_key_skips_the_probe(env):
    mon = learn_on(env)
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    env.tv.power = "silent"
    count = len(env.tv.probes)
    env.bus(0, 4, 0x44, 0x01)   # key "up" from the TV
    env.run(2)
    assert len(env.tv.probes) == count
    assert mon._tv_power is True


def test_unknown_probe_never_changes_the_state(env):
    mon = learn_on(env)
    env.tv.script = ["silent", "enonet"]
    env.run(10)
    assert mon._tv_power is True


# ------------------------------------------------------------- TV-off pause (videos)
def test_video_on_kodi_tv_off_pauses_and_mutes(env):
    mon = learn_on(env)
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    env.tv.power = "silent"
    env.step()
    timer = mon._pause_timer
    timer.join(2)
    assert mon._displayed_pa == "off"
    assert env.kodi.pauses == 1
    assert env.kodi.ae_muted is True
    assert "TV is off while Kodi plays a video -> pause" in env.log_text()
    assert "TV off -> paused the video" in env.log_text()


def test_keep_playing_mute_on_mutes_without_pausing(env):
    mon = learn_on(env)
    env.kodi.settings["tv_off_video"] = 0
    mon.onSettingsChanged()
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    env.tv.power = "silent"
    env.step()
    assert mon._displayed_pa == "1.0.0.0"
    assert env.kodi.pauses == 0
    assert env.kodi.ae_muted is True
