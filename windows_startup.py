"""Optional per-user Windows sign-in launch; no elevation or scheduled tasks."""
import os
import subprocess
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "ESP32 RGB Audio Controller"
BASE = Path(__file__).resolve().parent


def startup_status():
    if os.name != "nt":
        return {"available": False, "enabled": False, "message": "Windows sign-in launch is unavailable on this platform."}
    import winreg
    enabled = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            enabled = bool(winreg.QueryValueEx(key, VALUE)[0])
    except OSError:
        pass
    shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/ESP 32 RGB Controller.lnk"
    enabled |= shortcut.exists()
    return {"available": True, "enabled": enabled, "message": "Enabled for this Windows user at sign-in (no browser)." if enabled else "Disabled. Enable to restore routing and show the tray at sign-in."}


def set_startup(enabled):
    import winreg
    executable = Path(sys.executable)
    pythonw = executable.with_name("pythonw.exe")
    if pythonw.exists():
        executable = pythonw
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, VALUE, 0, winreg.REG_SZ,
                             subprocess.list2cmdline([str(executable), str(BASE / "launcher.pyw"), "--no-browser"]))
        else:
            try:
                winreg.DeleteValue(key, VALUE)
            except FileNotFoundError:
                pass
    # Retain the older app-created Startup shortcut as a reversible backup,
    # avoiding two launchers and allowing the switch to actually disable it.
    shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/ESP 32 RGB Controller.lnk"
    if shortcut.exists():
        shortcut.replace(shortcut.with_suffix(".lnk.disabled-by-controller"))
    return startup_status()
