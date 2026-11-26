"""service.cec.power: names the service (cec_power) and the RunScript start file share, and
the RunScript handling itself. Imports only Kodi's own modules, so a RunScript (gaming mode,
speaker wake) never loads the service code."""
import xbmc
import xbmcaddon
import xbmcgui

ADDON_ID = "service.cec.power"
GAMING_MODE_PROPERTY = "service.cec.power.gaming"  # Home window property, "1" = on
HOME_WINDOW_ID = 10000
NOTIFY_SPEAKERS_WAKE = "speakers_wake"  # JSONRPC.NotifyAll message the service listens for


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("[{0}] script: {1}".format(ADDON_ID, msg), level)


def run_script(argv):
    """RunScript(service.cec.power, gaming=on|off|toggle) and
    RunScript(service.cec.power, speakers=wake).

    Without arguments (started from Programs, or a bare RunScript) it opens the add-on's
    settings: the service is started by Kodi only, so a second copy can never run. Unknown
    arguments are only logged, so a typo in an automation never opens a dialog over a film."""
    args = [arg.strip() for arg in argv[1:] if arg.strip()]
    if not args:
        xbmcaddon.Addon().openSettings()
        return
    if any(arg.lower() == "speakers=wake" for arg in args):
        # The boost itself runs in the service: one at a time, restored on exit.
        xbmc.executebuiltin("NotifyAll({0},{1})".format(ADDON_ID, NOTIFY_SPEAKERS_WAKE))
        return
    target = None
    for arg in args:
        if arg.lower().startswith("gaming="):
            target = arg.split("=", 1)[1].strip().lower()
            break
    if target is None:
        _log("unknown arguments {0!r} (use gaming=on|off|toggle or speakers=wake)"
             .format(args), xbmc.LOGWARNING)
        return
    win = xbmcgui.Window(HOME_WINDOW_ID)
    current = win.getProperty(GAMING_MODE_PROPERTY) == "1"
    if target in ("on", "1", "true"):
        new_val = True
    elif target in ("off", "0", "false"):
        new_val = False
    elif target == "toggle":
        new_val = not current
    else:
        _log("unknown gaming arg {0!r}".format(target), xbmc.LOGWARNING)
        return
    win.setProperty(GAMING_MODE_PROPERTY, "1" if new_val else "")
    try:
        xbmcaddon.Addon().setSettingBool("gaming_mode", new_val)
    except Exception as exc:  # noqa: BLE001 - the property above already took effect
        _log("setSettingBool failed: {0}".format(exc), xbmc.LOGWARNING)
    xbmc.log("[{0}] gaming-mode -> {1}".format(ADDON_ID, new_val), xbmc.LOGINFO)
