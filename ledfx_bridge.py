"""Own a separate, local LedFx instance; never share the controller's Python environment."""
from pathlib import Path
import os
import subprocess
import threading
import time
import requests


class LedFxBridge:
    def __init__(self, root):
        self.root = Path(root)
        self.url = "http://127.0.0.1:8889"
        self.lock = threading.RLock()
        self.process = None
        self.active = False
        self.virtual_id = None
        self.error = None
        self.audio_name = None
        self.audio_error = None
        self.last_check = 0
        self.last_audio_check = 0
        self.target = None

    def request(self, method, path, data=None):
        response = requests.request(method, self.url + path, json=data, timeout=5)
        response.raise_for_status()
        body = response.json()
        if body.get("status") in ("failed", "failure", "error"):
            raise RuntimeError(str(body.get("payload", body)))
        return body

    def start(self):
        if self.process and self.process.poll() is None:
            return
        python = self.root / ".ledfx-runtime/Scripts/python.exe"
        if not python.exists():
            raise RuntimeError("LedFx is not installed. See docs/LEDFX.md for the free setup command.")
        # Refuse to take over another LedFx instance using the dedicated port.
        try:
            requests.get(self.url + "/api/info", timeout=.4).raise_for_status()
        except requests.RequestException:
            pass
        else:
            raise RuntimeError("Port 8889 is already used by another app. Stop that instance before enabling LedFx here.")
        directory = self.root / ".ledfx-controller"
        directory.mkdir(exist_ok=True)
        with (directory / "console.log").open("ab") as log:
            self.process = subprocess.Popen([str(python), str(self.root / "ledfx_runner.py"), str(os.getpid()), "--offline", "--no-tray",
                "--host", "127.0.0.1", "--port", "8889", "--config", str(directory)],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        deadline = time.monotonic()+25
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("LedFx exited. Check .ledfx-controller/console.log.")
            try:
                self.request("GET", "/api/info")
                return
            except requests.RequestException:
                time.sleep(.15)
        raise RuntimeError("LedFx did not start in time. Check .ledfx-controller/console.log.")

    def select_windows_audio(self, output_name):
        audio = self.request("GET", "/api/audio/devices")
        if not output_name:
            raise RuntimeError("Windows has no default playback output for LedFx to follow.")
        is_cable = output_name.casefold().startswith("cable input (")
        if is_cable:
            candidates = [(index, name) for index, name in audio["devices"].items()
                          if "CABLE Output" in name and "16ch" not in name]
            missing = "CABLE Output is missing in LedFx. Reconnect VB-Cable and retry."
        else:
            expected = f"Windows WASAPI: {output_name} [Loopback]".casefold()
            candidates = [(index, name) for index, name in audio["devices"].items()
                          if name.casefold() == expected]
            missing = f"LedFx cannot listen to {output_name}. Check the managed LedFx loopback setup."
        if not candidates:
            raise RuntimeError(missing)
        index, name = min(candidates, key=lambda item: not item[1].startswith("Windows WASAPI:"))
        if str(audio.get("active_device_index")) != str(index) or audio.get("active_device_name") != name:
            self.request("PUT", "/api/audio/devices", {"audio_device": int(index)})
        self.audio_name = name

    def follow_windows_audio(self, get_output_name, enabled=True):
        now = time.monotonic()
        if now - self.last_audio_check < 2:
            return
        self.last_audio_check = now
        try:
            if enabled:
                self.select_windows_audio(get_output_name())
            else:
                self.audio_name = self.request("GET", "/api/audio/devices").get("active_device_name")
            self.audio_error = None
        except Exception as exc:
            self.audio_error = str(exc)

    def enable(self, ip, count, output_name="CABLE Input (VB-Audio Virtual Cable)", follow_windows=True):
        with self.lock:
            try:
                self.start()
                if follow_windows:
                    self.select_windows_audio(output_name)
                devices = self.request("GET", "/api/devices")["devices"]
                device = next((d for d in devices.values() if d["config"].get("name") == "Controller music"), None)
                if device and (device["config"].get("ip_address") != ip or device["config"].get("pixel_count") != count):
                    self.request("DELETE", "/api/devices/" + device["id"])
                    device = None
                if device is None:
                    device = self.request("POST", "/api/devices", {"type": "ddp", "config": {
                        "name": "Controller music", "ip_address": ip, "pixel_count": count,
                        "port": 4048, "refresh_rate": 60}})["device"]
                virtuals = self.request("GET", "/api/virtuals")["virtuals"]
                self.virtual_id = next((vid for vid, v in virtuals.items()
                    if any(segment[0] == device["id"] for segment in v.get("segments", []))), None)
                if not self.virtual_id:
                    raise RuntimeError("LedFx did not create a lighting output for this strip.")
                if not virtuals[self.virtual_id].get("effect", {}).get("type"):
                    self.request("POST", f"/api/virtuals/{self.virtual_id}/effects", {"type": "spectrum", "config": {}})
                self.request("PUT", f"/api/virtuals/{self.virtual_id}", {"active": True})
                self.active = True
                self.target = (ip, count)
                self.error = None
                self.last_check = time.monotonic()
            except Exception as exc:
                self.error = str(exc)
                self.disable()
                raise

    def disable(self):
        with self.lock:
            # Kill only the process created here. Once it exits there can be no
            # competing DDP frames, including after a failed HTTP stop request.
            if self.process and self.process.poll() is None:
                if self.virtual_id:
                    try:
                        self.request("PUT", f"/api/virtuals/{self.virtual_id}", {"active": False})
                    except Exception:
                        pass
                self.process.terminate()
                try:
                    self.process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=3)
            self.process = None
            self.active = False

    def check(self):
        if self.active and (not self.process or self.process.poll() is not None):
            self.active = False
            self.error = "LedFx stopped. Turn it on again, or use the controller effects."
            raise RuntimeError(self.error)
        if self.active and time.monotonic()-self.last_check > 2:
            self.last_check = time.monotonic()
            # Pausing or disabling a virtual is an intentional control action.
            # It must never tear down the service or resume controller frames.
            self.request("GET", "/api/info")

    def status(self):
        return {"active": self.active, "error": self.error or self.audio_error, "audio_source": self.audio_name,
                "url": self.url, "installed": (self.root / ".ledfx-runtime/Scripts/python.exe").exists()}
