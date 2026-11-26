"""Start files and RunScript: the service is started by Kodi only (service_entry.py), RunScript
goes through script_entry.py and cec_common.run_script and never loads the service code."""
import ast
import runpy
import sys
import types

from conftest import LIB_DIR


def imported_modules(path):
    tree = ast.parse(path.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
    return names


# ----------------------------------------------------------------- RunScript handling
def test_no_arguments_open_the_settings(env):
    env.common.run_script(["script_entry.py"])
    assert env.kodi.settings_opened == 1
    assert env.kodi.builtins == [] and env.kodi.window_props == {}


def test_blank_arguments_count_as_none(env):
    env.common.run_script(["script_entry.py", " ", ""])
    assert env.kodi.settings_opened == 1


def test_speakers_wake_notifies_the_service(env):
    env.common.run_script(["script_entry.py", "speakers=wake"])
    assert env.kodi.builtins == [("NotifyAll(service.cec.power,speakers_wake)", False)]
    assert env.kodi.settings_opened == 0


def test_gaming_on_off_toggle(env):
    prop = env.common.GAMING_MODE_PROPERTY
    env.common.run_script(["script_entry.py", "gaming=on"])
    assert env.kodi.window_props[prop] == "1" and env.kodi.settings["gaming_mode"] is True
    env.common.run_script(["script_entry.py", "gaming=toggle"])
    assert env.kodi.window_props[prop] == "" and env.kodi.settings["gaming_mode"] is False
    env.common.run_script(["script_entry.py", "gaming=toggle"])
    assert env.kodi.window_props[prop] == "1"
    env.common.run_script(["script_entry.py", "gaming=off"])
    assert env.kodi.window_props[prop] == ""
    assert "gaming-mode -> False" in env.log_text()
    assert env.kodi.settings_opened == 0


def test_unknown_gaming_value_only_warns(env):
    env.common.run_script(["script_entry.py", "gaming=maybe"])
    assert env.kodi.window_props == {}
    assert "unknown gaming arg 'maybe'" in env.log_text()


def test_unknown_arguments_only_warn(env):
    env.common.run_script(["script_entry.py", "gamng=on"])
    assert env.kodi.settings_opened == 0
    assert env.kodi.builtins == [] and env.kodi.window_props == {}
    assert "unknown arguments" in env.log_text()


def test_service_and_script_share_the_same_names(env):
    assert env.svc._ADDON_ID == env.common.ADDON_ID == "service.cec.power"
    assert env.svc._GAMING_MODE_PROPERTY == env.common.GAMING_MODE_PROPERTY
    assert env.svc._HOME_WINDOW_ID == env.common.HOME_WINDOW_ID
    assert env.svc._NOTIFY_SPEAKERS_WAKE == env.common.NOTIFY_SPEAKERS_WAKE


# ------------------------------------------------------------------------ start files
def test_script_start_never_loads_the_service_code():
    assert imported_modules(LIB_DIR / "script_entry.py") == {"sys", "cec_common"}
    assert imported_modules(LIB_DIR / "cec_common.py") == {"xbmc", "xbmcaddon", "xbmcgui"}


def test_script_entry_passes_its_arguments(monkeypatch):
    seen = []
    stub = types.ModuleType("cec_common")
    stub.run_script = seen.append
    monkeypatch.setitem(sys.modules, "cec_common", stub)
    monkeypatch.setattr(sys, "argv", ["script_entry.py", "gaming=on"])
    runpy.run_path(str(LIB_DIR / "script_entry.py"), run_name="__main__")
    assert seen == [["script_entry.py", "gaming=on"]]


def test_service_entry_runs_main(monkeypatch):
    calls = []
    stub = types.ModuleType("cec_power")
    stub.main = lambda: calls.append("main")
    monkeypatch.setitem(sys.modules, "cec_power", stub)
    runpy.run_path(str(LIB_DIR / "service_entry.py"), run_name="__main__")
    assert calls == ["main"]


def test_main_runs_and_stops_cleanly(env, monkeypatch):
    cls = env.svc.CECMonitor
    monkeypatch.setattr(cls, "_start_follower", lambda self_: None)
    monkeypatch.setattr(cls, "_start_power_watch", lambda self_: None)
    env.kodi.abort.set()   # Kodi is already stopping: main() must go straight to shutdown
    env.svc.main()
    text = env.log_text()
    assert "[service.cec.power] started" in text
    assert "[service.cec.power] stopped" in text
