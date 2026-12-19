"""Restricted same-origin JSON proxy and lighting handoff for local LedFx."""
import json
import re
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
import requests


class PanelError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def local_host(value):
    parsed = urlsplit(str(value or "http://127.0.0.1:8888"))
    try:
        port = parsed.port or 80
    except ValueError as exc:
        raise PanelError("Enter a valid LedFx port.", 400) from exc
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or not 1024 <= port <= 65535 or port == 5000):
        raise PanelError("Use a local LedFx address, such as http://127.0.0.1:8888 or :8889.", 400)
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    return f"http://{host}:{port}"


def allowed(method, path):
    reads = {"/api/info", "/api/devices", "/api/virtuals", "/api/scenes", "/api/audio/devices",
             "/api/config", "/api/schema", "/api/schemas"}
    if method == "GET" and path in reads:
        return True
    if method == "GET" and re.fullmatch(r"/api/effects/[a-zA-Z0-9_-]+/presets",path):
        return True
    if method in {"PUT", "POST", "DELETE"} and path == "/api/scenes":
        return True
    if method == "PUT" and path in {"/api/config", "/api/audio/devices", "/api/virtuals"}:
        return True
    if method == "POST" and path == "/api/virtuals":
        return True
    return bool(re.fullmatch(r"/api/virtuals/[a-zA-Z0-9_-]+(?:/effects)?", path)
                and method in {"GET", "PUT", "POST"})


class LedFxPanel:
    def __init__(self, root):
        self.root = Path(root)
        self.host = None
        self.ip = None
        self.last_check = 0
        self.error = None
        self.lock = threading.RLock()

    def call(self, host, method, path, body=None):
        host = local_host(host)
        method = str(method).upper()
        if not allowed(method, path):
            raise PanelError("This LedFx operation is not available in the panel.", 400)
        # Do not relay arbitrary config imports, server settings, or URL-bearing
        # integration fields. Effects are validated by LedFx's own schemas.
        if path == "/api/config" and method == "PUT":
            if not isinstance(body, dict) or set(body)-{"audio", "global_brightness"}:
                raise PanelError("Only audio and global brightness settings can be changed here.", 400)
            if "audio" in body and (not isinstance(body["audio"], dict) or set(body["audio"])-{"audio_device", "delay_ms", "min_volume"}):
                raise PanelError("Unsupported audio setting.", 400)
        if path == "/api/scenes" and method == "POST":
            if not isinstance(body, dict) or set(body)-{"name", "snapshot", "virtuals", "scene_tags", "scene_image"}:
                raise PanelError("Only scene snapshots and effect configurations can be saved here.", 400)
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(method, host+path, json=body, timeout=(1.5, 12), allow_redirects=False)
            try:
                data = response.json()
            except ValueError as exc:
                raise PanelError("This address did not return LedFx JSON. Check the port.") from exc
            if not response.ok or 300 <= response.status_code < 400 or data.get("status") in {"error", "failed", "failure"}:
                detail = data.get("detail") or data.get("reason") or data.get("error") or data.get("payload") or data
                if isinstance(detail, dict):
                    detail = detail.get("reason") or detail.get("message") or str(detail)
                raise PanelError(str(detail), response.status_code if response.status_code >= 400 else 409)
            return data
        except requests.RequestException as exc:
            raise PanelError("LedFx not reachable. Start LedFx on this PC and check the address and port.") from exc

    def backup_scene(self, host, scene_id):
        scene = self.call(host, "GET", "/api/scenes")["scenes"].get(scene_id)
        if scene is None:
            raise PanelError("That scene no longer exists. Refresh the panel.", 404)
        folder = self.root / ".local-audio-backups/ledfx-scenes"
        folder.mkdir(parents=True, exist_ok=True)
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f") + ".json"
        (folder/name).write_text(json.dumps({"host":local_host(host), "id":scene_id,"scene":scene},indent=2), encoding="utf-8")

    def check(self, host):
        if time.monotonic()-self.last_check > 3 or host != self.host:
            self.call(host,"GET","/api/info")
            self.last_check = time.monotonic()
            self.error = None

    def release(self):
        """Stop only virtuals mapped to this controller's WLED before it sends."""
        with self.lock:
            if not self.host:
                return
            devices = self.call(self.host,"GET","/api/devices")["devices"]
            ids = set()
            for key,d in devices.items():
                address = str(d.get("config",{}).get("ip_address","")).removeprefix("http://").removeprefix("https://").strip("/").split(":")[0]
                try:
                    if address and (address == self.ip or socket.gethostbyname(address) == self.ip):
                        ids.add(key)
                except OSError:
                    pass
            virtuals = self.call(self.host,"GET","/api/virtuals")["virtuals"]
            for key,v in virtuals.items():
                if v.get("active") and any(seg[0] in ids for seg in v.get("segments",[])):
                    self.call(self.host,"PUT",f"/api/virtuals/{key}",{"active":False})
            self.forget()

    def forget(self):
        self.host = None
        self.ip = None

    def status(self):
        return {"host":self.host,"error":self.error}
