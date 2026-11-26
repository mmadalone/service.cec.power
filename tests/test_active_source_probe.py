"""0.9.1: the standby check's <Request Active Source>. Before 0.9.1 cec-ctl got "-n" after the
message, where it does nothing: cec-ctl waited for the reply itself and the kernel handed the
answer to cec-ctl alone, so the follower never saw it. The fake cec-ctl models that
(FakeSubprocess._answer_request): an answer reaches the follower only when cec-ctl doesn't wait."""
import threading

import pytest

REQUEST = "--request-active-source"
CONSOLE = (0.3, 4, 0x20, 0x00)        # a console (logical address 4) at 2.0.0.0
TV_OWN_SOURCE = (0.3, 0, 0x00, 0x00)  # the TV (logical address 0) on its own apps


def requests(env):
    return [cmd for cmd in env.sub.popens if REQUEST in cmd]


def standby_sent(env):
    return any("--standby" in cmd for cmd in env.sub.popens)


def screensaver_on(env, displayed="1.0.0.0", **settings):
    """The screensaver is on and the add-on has `displayed` as the input on screen."""
    mon = env.start(**settings)
    mon._displayed_pa = displayed
    mon._acted_pa = displayed
    env.kodi.infobools["System.ScreenSaverActive"] = True
    return mon


def test_no_reply_flag_comes_before_the_request(env):
    mon = env.start()
    mon._probe_active_source()
    expected = ["/usr/bin/cec-ctl", "-d", mon.cec_device, "-n", REQUEST]
    assert mon.cmds["request_active_source"] == expected
    assert requests(env) == [expected]


def test_another_devices_answer_suppresses_standby(env):
    mon = screensaver_on(env)
    env.sub.active_source_answer = CONSOLE
    mon._evaluate_and_fire_standby()
    assert env.sub.swallowed == 0
    assert not standby_sent(env)
    log = env.log_text()
    assert "bus: ACTIVE_SOURCE (LA 4) -> active source = 2.0.0.0 (was 1.0.0.0)" in log
    assert "probe: fresh observation phys-addr=2.0.0.0" in log
    assert "SUPPRESS_OTHER_ACTIVE (displayed source is 2.0.0.0, not us 1.0.0.0)" in log


def test_no_answer_while_kodi_shows_fires_after_the_full_watch(env):
    mon = screensaver_on(env)
    start = env.clock.monotonic()
    mon._evaluate_and_fire_standby()
    log = env.log_text()
    assert "probe: no fresh observation within 2.0s" in log
    assert "standby decision: FIRE" in log
    assert any(cmd[3:] == ["--standby", "--to", "15"] for cmd in env.sub.popens)
    assert env.clock.monotonic() - start >= 2.0


def test_tv_answer_on_its_own_source_beats_unknown(env):
    # Right after a Kodi restart the input is unknown; with "send standby when unknown" on,
    # standby used to be sent even though the TV was on its own apps.
    mon = screensaver_on(env, displayed=None, standby_on_unknown_state=True)
    env.sub.active_source_answer = TV_OWN_SOURCE
    mon._evaluate_and_fire_standby()
    assert not standby_sent(env)
    assert "SUPPRESS_OTHER_ACTIVE (displayed source is 0.0.0.0, not us 1.0.0.0)" \
        in env.log_text()
    assert mon._tv_power is True  # the TV talked, so it is on


def test_same_address_answer_ends_the_watch_early(env):
    mon = screensaver_on(env, displayed="2.0.0.0")
    env.sub.active_source_answer = CONSOLE
    start = env.clock.monotonic()
    mon._evaluate_and_fire_standby()
    log = env.log_text()
    assert "probe: fresh observation phys-addr=2.0.0.0" in log
    assert "bus: ACTIVE_SOURCE (LA 4)" not in log  # same input: no change to report
    assert env.clock.monotonic() - start < 2.0
    assert "SUPPRESS_OTHER_ACTIVE" in log


def test_answer_during_the_countdown_pauses_and_resumes_nothing(env):
    # The night path: a paused video under the screensaver, a console answers a periodic
    # question, then the user comes back and the screensaver closes.
    mon = screensaver_on(env)
    env.play_video(paused=True)
    env.sub.active_source_answer = CONSOLE
    mon._probe_active_source()
    env.join_pause_timer()
    assert mon._displayed_pa == "2.0.0.0"
    assert env.kodi.pauses == 0
    env.screensaver(False)  # wake + switch to Kodi (self-claim)
    env.join_pause_timer()
    assert mon._displayed_pa == "1.0.0.0"
    assert env.kodi.pauses == 0  # nothing paused, nothing resumed
    assert env.kodi.infobools["Player.Paused"] is True


def test_fake_cec_ctl_swallows_the_answer_when_it_waits(env):
    # Pins the harness's model of cec-ctl and the kernel, which the tests above rely on.
    mon = env.start()
    mon._displayed_pa = "1.0.0.0"
    env.sub.active_source_answer = CONSOLE
    env.sub.Popen(["/usr/bin/cec-ctl", "-d", mon.cec_device, REQUEST, "-n"])  # before 0.9.1
    mon.waitForAbort(1.0)
    assert env.sub.swallowed == 1
    assert mon._displayed_pa == "1.0.0.0"
    env.sub.Popen(["/usr/bin/cec-ctl", "-d", mon.cec_device, "--reply-to-followers",
                   REQUEST, "-n"])
    mon.waitForAbort(1.0)
    assert env.sub.swallowed == 1
    assert mon._displayed_pa == "2.0.0.0"


# --- answers that arrive after the add-on took the input itself (review of 0.9.1)
@pytest.mark.parametrize("answer", [None, CONSOLE], ids=["no_answer", "answer_in_flight"])
def test_a_late_answer_does_not_undo_the_wake(env, answer):
    # The console is shown and the add-on paused Kodi for it. A periodic question goes out and
    # the user comes back 0.25 s later (wake + switch to Kodi); the console's answer to the
    # question arrives after that and must not put the console back.
    mon = screensaver_on(env, displayed="2.0.0.0")
    mon._tv_power = True
    mon._we_paused = True
    env.play_video(paused=True)
    env.sub.active_source_answer = answer
    deliver = env.kodi.on_wait
    returned = []

    def user_returns_then_deliver():
        if not returned:
            returned.append(True)
            env.screensaver(False)  # <Image View On> + <Active Source> + self-claim
        deliver()

    env.kodi.on_wait = user_returns_then_deliver
    mon._probe_active_source(stop=mon._probe_stop)
    env.kodi.on_wait = deliver
    mon.waitForAbort(0.25)  # the answer (if any) is delivered now
    env.join_pause_timer()
    assert mon._displayed_pa == "1.0.0.0"
    assert env.kodi.infobools["Player.Paused"] is False  # the add-on's pause was resumed
    ignored = "bus: ACTIVE_SOURCE (LA 4) 2.0.0.0 ignored" in env.log_text()
    assert ignored == (answer is not None)


def test_only_answers_inside_the_question_window_are_dropped(env):
    mon = env.start()
    mon._displayed_pa = mon._acted_pa = "1.0.0.0"
    with mon._bus_lock:
        mon._question_at = env.clock.monotonic()  # a question went out
    env.clock.advance(0.2)
    mon._update_displayed("1.0.0.0", "self-claim", from_bus=False)  # then Kodi took the input
    env.clock.advance(0.3)
    env.bus(4, 15, 0x82, 0x20, 0x00)  # the console's answer to that question
    assert mon._displayed_pa == "1.0.0.0"
    env.clock.advance(2.0)  # outside the window: a real announcement again
    env.bus(4, 15, 0x82, 0x20, 0x00)
    assert mon._displayed_pa == "2.0.0.0"


def test_an_answer_without_a_later_claim_counts(env):
    mon = env.start()
    mon._displayed_pa = mon._acted_pa = "1.0.0.0"
    mon._update_displayed("1.0.0.0", "self-claim", from_bus=False)  # Kodi took the input ...
    env.clock.advance(1.0)
    with mon._bus_lock:
        mon._question_at = env.clock.monotonic()  # ... before the question went out
    env.clock.advance(0.3)
    env.bus(4, 15, 0x82, 0x20, 0x00)
    assert mon._displayed_pa == "2.0.0.0"


def test_a_stopped_round_asks_nothing(env):
    mon = env.start()
    stop = threading.Event()
    stop.set()
    mon._probe_active_source(stop=stop)
    assert requests(env) == []


# --- a repeated input is no input change (review of 0.9.1)
def test_a_repeated_input_is_no_input_change(env):
    mon = env.start()
    env.bus(4, 15, 0x82, 0x20, 0x00)  # the console is shown: 2.0.0.0
    changed_at = mon._displayed_at
    env.clock.advance(5)
    env.bus(4, 15, 0x82, 0x20, 0x00)  # it says so again (e.g. answering a question)
    assert mon._displayed_at == changed_at  # what the "off" vetoes compare
    assert mon._bus_pa_at == env.clock.monotonic()  # the probe still sees a fresh answer


def test_a_repeated_input_does_not_veto_stage_2(env):
    mon = env.start()
    mon._tv_power = False
    env.bus(4, 15, 0x82, 0x20, 0x00)  # console shown: 2.0.0.0
    env.clock.advance(100)
    mon._off_since = env.clock.monotonic()  # the TV went off
    snapshot = mon._displayed_at
    env.clock.advance(0.3)
    env.bus(4, 15, 0x82, 0x20, 0x00)  # a late answer repeating the same input
    env.clock.advance(2.7)
    started = env.clock.monotonic()  # the +3 s re-check
    with mon._bus_lock:
        assert mon._stage2_veto(started, snapshot, started) is None
