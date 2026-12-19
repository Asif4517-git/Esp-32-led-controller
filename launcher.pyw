"""
Desktop launcher for ESP 32 RGB Controller.

Double-clicking this file:

1. Starts the controller (app_v2.py) in the background, with no console window.
   It is told to switch the strip ON in the mode you used last.
2. Waits until the controller is actually pushing frames.
3. Opens the dashboard in your default browser, on the page you last used.

Run it again while the controller is already running and it simply opens the
browser - it never starts a second copy.

Pass --no-browser when it is launched at Windows startup: the lights come on
but no browser window is opened.

Logs land in controller.log (application log) and controller_console.log
(everything the process printed), both next to this file.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_AVAILABLE = True
except Exception:
    pystray = None
    Image = ImageDraw = None
    TRAY_AVAILABLE = False

BASE = Path(__file__).resolve().parent
PORT = 5000
BASE_URL = f"http://localhost:{PORT}"

# Windows process flags: leave no console window behind
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def server_status(timeout: float = 1.5):
    """Return the controller's ready state, or None when it is not running."""
    try:
        with urllib.request.urlopen(f"{BASE_URL}/api/ready", timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def start_controller():
    """Launch app_v2.py detached, with autostart and file logging enabled."""
    env = dict(os.environ)
    env["LED_AUTOSTART"] = "1"
    env["LED_LOG"] = str(BASE / "controller.log")

    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0

    console = open(BASE / "controller_console.log", "ab")
    try:
        subprocess.Popen(
            [sys.executable, str(BASE / "app_v2.py")],
            cwd=str(BASE),
            env=env,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=console,
            stderr=console,
            close_fds=True,
        )
    finally:
        console.close()


def last_page() -> str:
    try:
        with urllib.request.urlopen(f"{BASE_URL}/api/last-page", timeout=2) as r:
            return json.load(r).get("page", "home")
    except Exception:
        return "home"


def open_dashboard():
    page = last_page()
    if page in ("", "home", None):
        url = BASE_URL
    elif page in ("custom", "sound", "settings"):
        url = f"{BASE_URL}/{page}"
    else:
        url = BASE_URL
    try:
        webbrowser.open(url)
    except Exception:
        pass


def api_post(path: str, body: dict):
    try:
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{BASE_URL}{path}", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=3) as response:
            return json.load(response)
    except Exception:
        return None


def _tray_image():
    image = Image.new("RGBA", (64, 64), (10, 14, 21, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((7, 7, 57, 57), radius=15, fill=(99, 102, 241, 255))
    draw.polygon([(35, 10), (20, 36), (31, 36), (26, 55),
                  (46, 27), (34, 27)], fill=(255, 255, 255, 255))
    return image


def run_tray():
    """Keep quick sound and lighting controls in the Windows notification area."""
    if not TRAY_AVAILABLE or "--no-tray" in sys.argv:
        return False

    def open_home(icon=None, item=None):
        webbrowser.open(BASE_URL)

    def open_sound(icon=None, item=None):
        webbrowser.open(f"{BASE_URL}/sound")

    def set_mode(mode):
        def handler(icon=None, item=None):
            api_post("/api/config", {"mode": mode, "power_on": mode != "off"})
        return handler

    def toggle_mute(icon=None, item=None):
        try:
            with urllib.request.urlopen(f"{BASE_URL}/api/sound/status", timeout=3) as r:
                data = json.load(r)
            if data.get("routing_mode") != "legacy":
                api_post("/api/sound/master", {"mute": not bool(data.get("master_mute"))})
                return
            default_id = (data.get("outputs") or {}).get("default_id")
            device = next((d for d in (data.get("outputs") or {}).get("devices", [])
                           if d.get("id") == default_id), None)
            if device:
                api_post("/api/sound/device", {
                    "device_id": default_id, "action": "mute",
                    "value": not bool(device.get("mute")),
                })
        except Exception:
            pass

    def quit_tray(icon, item=None):
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open dashboard", open_home, default=True),
        pystray.MenuItem("Sound Settings", open_sound),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Mute / unmute audio outputs", toggle_mute),
        pystray.MenuItem("Routing: Dual output", lambda icon, item: api_post("/api/sound/routing", {"mode": "dual"})),
        pystray.MenuItem("Routing: Amplifier only", lambda icon, item: api_post("/api/sound/routing", {"mode": "amplifier"})),
        pystray.MenuItem("Routing: Legacy / Speakers", lambda icon, item: api_post("/api/sound/routing", {"mode": "legacy"})),
        pystray.MenuItem("Lighting: Music", set_mode("music")),
        pystray.MenuItem("Lighting: Performance", set_mode("performance")),
        pystray.MenuItem("Lighting: Screen", set_mode("screen")),
        pystray.MenuItem("Lighting: Off", set_mode("off")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Close tray icon", quit_tray),
    )
    icon = pystray.Icon("asif-lighting-control", _tray_image(),
                        "ESP 32 RGB Controller", menu)
    icon.run()
    return True


def main():
    status = server_status()

    if status is None:
        start_controller()

        # Wait up to 30 s for the controller to answer and push its first frame
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(0.4)
            status = server_status()
            if status and status.get("ready"):
                break

    # Started by Windows at login: light the strip, but do not steal focus
    # with a browser window.
    if "--no-browser" not in sys.argv:
        open_dashboard()

    # The desktop launch keeps a notification-area icon alive for quick sound
    # and lighting controls. Windows-startup launches remain fully background.
    # A lock prevents repeated shortcut clicks creating duplicate tray icons.
    tray_lock = None
    try:
        if os.name == "nt":
            import msvcrt
            tray_lock = open(BASE / "controller_tray.lock", "a+")
            tray_lock.seek(0)
            msvcrt.locking(tray_lock.fileno(), msvcrt.LK_NBLCK, 1)
        run_tray()
    except OSError:
        pass
    finally:
        if tray_lock:
            tray_lock.close()


if __name__ == "__main__":
    main()
