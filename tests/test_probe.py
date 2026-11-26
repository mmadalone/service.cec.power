"""The cec-ctl power probe (the fallback since 0.9.0): printouts -> on / off / unknown."""
import pytest

from conftest import CEC_OUTPUTS


@pytest.mark.parametrize("outcome,expected", [
    ("on", True),
    ("to-on", True),            # coming on counts as on (was "off" before 0.8.0)
    ("standby", False),
    ("to-standby", False),
    ("silent", False),          # ACKed, no reply: this TV in standby
    ("silent-busy", False),     # same, with a retry flag in the status line
    ("nack", False),            # nothing at logical address 0
    ("reserved", None),
    ("feature-abort", None),
    ("aborted", None),
    ("rx-aborted", None),
    ("arb-lost", None),
    ("enonet", None),           # transmit never happened (no Sequence line)
    ("unconfigured", None),     # empty stdout, message on stderr
])
def test_classify_every_cec_ctl_outcome(env, outcome, expected):
    assert env.svc._classify_power_reply(CEC_OUTPUTS[outcome]) is expected


def test_classify_handles_missing_output(env):
    assert env.svc._classify_power_reply(None) is None


def test_probe_command_line(env):
    mon = env.start()
    mon._probe_fallback = True
    assert mon._probe_power(500) is True
    cmd = env.sub.runs[-1]
    assert cmd[0] == "/usr/bin/cec-ctl"
    assert cmd[cmd.index("-d") + 1] == "/nonexistent/cec0"
    assert "-s" in cmd
    assert cmd[cmd.index("--to") + 1] == "0"
    assert cmd[cmd.index("--timeout") + 1] == "500"


def test_probe_exception_is_unknown_not_on(env, monkeypatch):
    mon = env.start()
    mon._probe_fallback = True

    def boom(*args, **kwargs):
        raise env.sub.TimeoutExpired(cmd="cec-ctl", timeout=4)

    monkeypatch.setattr(env.sub, "run", boom)
    assert mon._probe_power(500) is None


def test_probe_logs_details_only_when_verbose(env):
    mon = env.start(debug_logging=True)
    mon._probe_fallback = True
    mon._probe_power(1000)
    assert "TV power probe (1000 ms): on, 29 ms" in env.log_text()
