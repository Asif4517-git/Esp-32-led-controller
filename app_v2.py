"""
ESP 32 RGB Controller
=====================

A local Flask dashboard that drives a WLED (ESP32) LED strip from what the PC
is doing. Four modes:

    performance  CPU / RAM / GPU rotation, one colour per metric
    music        WASAPI loopback -> FFT -> per-LED spectrum
    screen       screen capture -> dominant / average / bands / edges
    custom       WLED's own effects, colours and palettes over HTTP JSON

Transport
---------
* performance / music / screen are realtime modes. Frames are pushed with DDP
  (UDP 4048), which runs at 30-60 fps and is what WLED expects for live data.
* custom is handed back to WLED's own engine with a single HTTP JSON POST, so
  effects animate on the ESP32 itself, smoothly and with no network chatter.

Everything is guarded: an unreachable device never crashes the app, and a
watchdog re-finds the strip (DHCP changes, power cycles) automatically.
"""

import atexit
import copy
import json
import logging
import math
import os
import socket
import sys
import threading
import time
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request, g

from audio_analysis import AudioAnalyzer
from audio_capture import AudioCapture, list_audio_devices
from audio_monitor import SoundMonitor
from audio_dsp import EqualizerAPOController, EQ_PRESETS, clean_profile
# Core Audio must initialize COM before PortAudio/sounddevice is imported by
# audio_router; otherwise Windows can lock this process into an incompatible
# apartment and endpoint control becomes unavailable.
from windows_audio import (
    WindowsAudioController,
    WindowsMasterVolumeMonitor,
    AudioControlError,
    APP_VOLUME_CONTEXT,
)
from audio_router import DualOutputRouter, default_route_control
from audio_recovery import RoutingRecovery
from audio_idle import IdleOutputMute
from ledfx_bridge import LedFxBridge
from ledfx_panel import LedFxPanel, PanelError, local_host
from urllib.parse import urlsplit
from windows_startup import startup_status, set_startup
from music_renderers import create_renderer
from screen_capture import ScreenCapture
from system_monitor import get_all_stats
from wled_ddp import DDPController
import wled_palettes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True,
)

# When the desktop shortcut starts us there is no console to read, so keep a
# log file next to the app (the launcher sets LED_LOG).
_log_path = os.environ.get("LED_LOG")
if _log_path:
    try:
        _file_handler = logging.FileHandler(_log_path, encoding="utf-8")
        _file_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        logging.getLogger().addHandler(_file_handler)
    except Exception:
        pass

app = Flask(__name__)


@app.before_request
def serialize_sound_mutations():
    if request.method == "POST" and request.path.startswith("/api/sound/"):
        audio_routing_lock.acquire()
        g.sound_mutation_locked = True


@app.teardown_request
def release_sound_mutation(_error):
    if getattr(g, "sound_mutation_locked", False):
        g.sound_mutation_locked = False
        audio_routing_lock.release()

# ============================================================================
# GLOBAL STATE
# ============================================================================

config = {}
ddp: DDPController = None
off_volume_sender: DDPController = None

# Workers (only the ones the current mode needs are kept alive)
audio_capture: AudioCapture = None
audio_analyzer: AudioAnalyzer = None
music_renderer = None
screen_capture: ScreenCapture = None

# Windows audio endpoint control and real Equalizer APO DSP. These services are
# independent from WLED: audio controls stay usable even when the strip is off.
windows_audio = WindowsAudioController()
equalizer_apo = EqualizerAPOController()
sound_monitor = SoundMonitor()
audio_router = DualOutputRouter()
router_analyzer = AudioAnalyzer(sample_rate=48000, num_bands=8)
router_analysis_lock = threading.Lock()
audio_routing_lock = threading.RLock()
config_lock = threading.RLock()
BASE_DIR = Path(__file__).resolve().parent
idle_output_mute = IdleOutputMute(windows_audio, audio_router)
ledfx_bridge = LedFxBridge(BASE_DIR)
ledfx_panel = LedFxPanel(BASE_DIR)
routing_recovery = RoutingRecovery(BASE_DIR / "audio_routing_recovery.json", windows_audio, equalizer_apo)
routing_warning = None
router_retry_at = 0.0
router_retry_delay = 3.0
owns_audio_session = False
_master_save_timer: threading.Timer = None
_master_save_lock = threading.Lock()
_volume_light_lock = threading.Lock()
VOLUME_LIGHT_FRAME_INTERVAL = 1 / 60


class VolumeLightAnimation:
    attack = 0.12
    release = 0.35
    duration = 1.1

    def __init__(self):
        self.last_change = None
        self.fade_started = 0.0
        self.fade_from = 0.0
        self.fill_started = 0.0
        self.fill_from = 0.0
        self.target = 0

    def sample(self, now):
        if self.last_change is None or now - self.last_change >= self.duration:
            return None
        fade_in = smoothstep((now - self.fade_started) / self.attack)
        fade_out = smoothstep((self.last_change + self.duration - now) / self.release)
        opacity = min(self.fade_from + (1 - self.fade_from) * fade_in, fade_out)
        progress = smoothstep((now - self.fill_started) / self.attack)
        fill = self.fill_from + (self.target - self.fill_from) * progress
        return fill, opacity

    def update(self, lit, now):
        current = self.sample(now)
        if current is None:
            self.fade_from = 0.0
            self.fade_started = now
            self.fill_from = lit
            self.fill_started = now
        else:
            fill, opacity = current
            # Extend the hold while the volume changes. Only restart the fade
            # if the bar was already fading out, and continue from that level.
            if now - self.last_change >= self.duration - self.release:
                self.fade_from = opacity
                self.fade_started = now
            if lit != self.target:
                self.fill_from = fill
                self.fill_started = now
        self.target = lit
        self.last_change = now


_volume_light = VolumeLightAnimation()


def show_volume_light(volume: float, muted: bool = False):
    """Queue a visual pulse; only the lighting loop may write to WLED."""
    if not config.get("volume_light_enabled", True):
        return
    count = max(1, int(config.get("led_count", 8) or 8))
    percent = 0.0 if muted else max(0.0, min(100.0, float(volume)))
    lit = math.ceil(percent * count / 100.0)
    with _volume_light_lock:
        _volume_light.update(lit, time.monotonic())


def volume_light_state(now: float = None):
    """Return the current LED fill and overlay opacity."""
    if not config.get("volume_light_enabled", True):
        return None
    with _volume_light_lock:
        return _volume_light.sample(time.monotonic() if now is None else now)


def volume_light_frame(base_colors, fill: float, blend: float):
    """Fade the moving edge of the white bar while its filled LEDs stay white."""
    colors = []
    for i, base in enumerate(base_colors):
        white = round(255 * clamp01(fill - i))
        colors.append(lerp_rgb(base, (white, white, white), blend))
    return colors


class LedFxVolumeHandoff:
    """Briefly pause only this strip's LedFx virtuals while showing a bar."""

    def __init__(self):
        self.host = None
        self.paused_ids = []
        self.sender = None
        self.target = None
        self.retry_at = 0.0

    def recover(self):
        journal = config.get("volume_light_ledfx_restore")
        if not journal or self.host or time.monotonic() < self.retry_at:
            return
        try:
            for virtual_id in journal.get("virtuals", []):
                ledfx_panel.call(journal["host"], "PUT", f"/api/virtuals/{virtual_id}", {"active": True})
        except Exception as exc:
            self.retry_at = time.monotonic() + 5.0
            loop_state["volume_light_error"] = f"Could not resume LedFx yet: {exc}"
            logging.warning("Volume light LedFx recovery waiting: %s", exc)
            return
        config.pop("volume_light_ledfx_restore", None)
        save_config()
        loop_state.pop("volume_light_error", None)

    def begin(self, host: str, ip: str, led_count: int):
        host = local_host(host)
        ip = DDPController._clean_ip(ip)
        if self.host == host and self.target == (ip, led_count) and self.sender is not None:
            return
        if self.host:
            self.restore()
            if self.host:
                raise RuntimeError("Waiting to hand the previous volume display back to LedFx")
        self.recover()
        if config.get("volume_light_ledfx_restore"):
            raise RuntimeError("Waiting to restore a previous LedFx volume display")

        devices = ledfx_panel.call(host, "GET", "/api/devices").get("devices", {})
        target_ids = set()
        for device_id, device in devices.items():
            address = DDPController._clean_ip((device.get("config") or {}).get("ip_address"))
            if address == ip:
                target_ids.add(device_id)
            elif address:
                try:
                    if socket.gethostbyname(address) == socket.gethostbyname(ip):
                        target_ids.add(device_id)
                except OSError:
                    pass
        if not target_ids:
            raise RuntimeError("LedFx has no output for this WLED strip; volume display cannot take control safely")
        virtuals = ledfx_panel.call(host, "GET", "/api/virtuals").get("virtuals", {})
        paused = [virtual_id for virtual_id, virtual in virtuals.items()
                  if virtual.get("active") and any(
                      segment and segment[0] in target_ids for segment in virtual.get("segments", []))]
        self.sender = DDPController(ip, led_count=led_count)
        self.target = (ip, led_count)
        self.host = host
        self.paused_ids = paused
        self.retry_at = 0.0
        if paused:
            # Persist the undo before mutating LedFx. Restart recovery can
            # reactivate these virtuals after an interrupted display.
            config["volume_light_ledfx_restore"] = {"host": host, "virtuals": paused}
            save_config()
            try:
                for virtual_id in paused:
                    ledfx_panel.call(host, "PUT", f"/api/virtuals/{virtual_id}", {"active": False})
            except Exception:
                self.restore()
                raise

    def send(self, colors):
        if self.sender is None:
            return False, "LedFx volume display is not ready"
        return self.sender.send_pixels(colors)

    def restore(self):
        if not self.host:
            self.recover()
            return
        if time.monotonic() < self.retry_at:
            return
        if self.sender is not None:
            ok, error = self.sender.release()
            if not ok:
                logging.warning("Could not release WLED volume display: %s", error)
        try:
            for virtual_id in self.paused_ids:
                ledfx_panel.call(self.host, "PUT", f"/api/virtuals/{virtual_id}", {"active": True})
        except Exception as exc:
            self.retry_at = time.monotonic() + 5.0
            loop_state["volume_light_error"] = f"Could not resume LedFx yet: {exc}"
            logging.warning("Could not restore LedFx after volume display: %s", exc)
            return
        config.pop("volume_light_ledfx_restore", None)
        save_config()
        if self.sender is not None:
            self.sender.close()
        self.sender = None
        self.host = None
        self.target = None
        self.paused_ids = []
        self.retry_at = 0.0
        loop_state.pop("volume_light_error", None)


ledfx_volume_handoff = LedFxVolumeHandoff()


def render_ledfx_volume(host: str, ip: str, led_count: int) -> bool:
    """Show the queued bar only after LedFx has stopped sending to this strip."""
    if volume_light_state() is None:
        if ledfx_volume_handoff.host:
            ledfx_volume_handoff.restore()
            last_colors.clear()
        else:
            ledfx_volume_handoff.recover()
        return False
    try:
        ledfx_volume_handoff.begin(host, ip, led_count)
        pulse = volume_light_state()
        if pulse is None:
            ledfx_volume_handoff.restore()
            last_colors.clear()
            return False
        fill, blend = pulse
        frame = volume_light_frame([(0, 0, 0)] * led_count, fill, blend)
        ok, error = ledfx_volume_handoff.send(frame)
        if not ok:
            raise RuntimeError(error or "Could not show the volume bar")
        last_colors[:] = frame
        loop_state.pop("volume_light_error", None)
        return True
    except Exception as exc:
        loop_state["volume_light_error"] = str(exc)
        logging.warning("LedFx volume display unavailable: %s", exc)
        ledfx_volume_handoff.restore()
        return False


def _schedule_config_save():
    global _master_save_timer
    with _master_save_lock:
        if _master_save_timer is not None:
            _master_save_timer.cancel()
        _master_save_timer = threading.Timer(0.35, save_config)
        _master_save_timer.daemon = True
        _master_save_timer.start()


def _on_windows_master_change(scalar: float, muted: bool, gain: float, external: bool):
    volume = round(max(0.0, min(100.0, float(scalar) * 100.0)), 1)
    audio_router.set_master(volume, bool(muted), gain=gain)
    if external:
        show_volume_light(volume, muted)
    if config:
        config["audio_master_volume"] = volume
        config["audio_master_mute"] = bool(muted)
        if external:
            _schedule_config_save()


master_volume_monitor = WindowsMasterVolumeMonitor(_on_windows_master_change)

# Threading
control_thread: threading.Thread = None
stop_event = threading.Event()

# Telemetry shared with the dashboard
stats_cache = {}
last_analysis = {}
last_error = None
frame_stats = {"fps": 0.0, "frames": 0}

device_online = None          # None = not checked yet
device_error = None
device_info = {}

perf_test_state = {"current": "cpu", "last_switch": 0.0, "rgb": None}

# Last colours actually pushed to the strip (dashboard preview)
last_colors = []

# Internals
_last_custom_payload = None   # dedupe key for custom mode
_last_power_sync = None       # True/False = last power state pushed to WLED
_realtime_pause_until = 0.0   # temporarily silence the control loop (tests)
_effects_cache = {"ts": 0.0, "names": [], "defaults": {}}
_palettes_cache = {"ts": 0.0, "names": []}
_custom_transition = 4      # WLED transition (units of 100 ms) for custom mode

# Control-loop heartbeat (surfaced in /api/stats so the UI can prove it is alive)
loop_state = {"mode": None, "ticks": 0, "last_tick": 0.0, "last_exc": None}

# Throttle for checking that WLED still holds the custom state we pushed.
_custom_verify_at = 0.0

# ============================================================================
# SINGLE-INSTANCE GUARD
# ============================================================================
# Windows lets two processes bind the same port, so two copies of this app can
# both drive the strip at once. They then fight: one pushes DDP frames while
# the other posts WLED effects, which looks like flickering and random colours.
# Hold an OS-level lock for the lifetime of the process; the OS drops it if the
# process dies, so a crash never leaves a stale lock behind.

_instance_lock = None

def acquire_single_instance():
    """Return True when this is the only controller process."""
    global _instance_lock
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "controller.lock")
    try:
        handle = open(lock_path, "a+")
    except Exception as e:
        logging.warning(f"Could not open instance lock ({e}); continuing")
        return True

    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False

    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    _instance_lock = handle
    return True

def another_controller_answering() -> bool:
    """True if something already serves the dashboard on port 5000."""
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:5000/api/ready",
                                    timeout=1.2) as r:
            json.load(r)
        return True
    except Exception:
        return False


# ============================================================================
# WLED HTTP HELPERS
# ============================================================================

def wled_post(payload: dict, timeout: float = 2.0):
    """POST a JSON command to WLED. Returns (ok, error). Never raises."""
    ip = config.get("esp32_ip")
    if not ip:
        return False, "No device address configured"
    try:
        r = requests.post(f"http://{ip}/json/state", json=payload, timeout=timeout)
        if r.status_code == 200:
            return True, None
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def wled_power(on: bool, transition: int = 0):
    """Turn the strip on or off through WLED itself.

    This matters when leaving a realtime mode: DDP stops and WLED would
    otherwise fall back to its stored effect (the "warm light" surprise).
    Sending on:false leaves the strip genuinely dark.
    """
    return wled_post({"on": bool(on), "transition": int(transition)}, timeout=2.0)

def wled_state_matches(body: dict) -> bool:
    """
    "Is the strip still showing what we set?"

    WLED can be reset by its own web UI, a preset, or another realtime sender,
    which leaves the dashboard claiming one thing while the strip shows
    another. Unknown answers count as a match so a flaky network never causes
    a storm of reposts.
    """
    ip = config.get("esp32_ip")
    if not ip:
        return True
    try:
        r = requests.get(f"http://{ip}/json/state", timeout=1.5)
        if r.status_code != 200:
            return True
        state = r.json()
    except Exception:
        return True

    def as_int(value, fallback=-999):
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    if state.get("live"):
        return False

    target = (body.get("seg") or [{}])[0]
    seg = (state.get("seg") or [{}])[0]

    if as_int(state.get("on", 0)) != as_int(body.get("on", 1)):
        return False
    if as_int(state.get("bri", -1)) != as_int(body.get("bri", -1)):
        return False
    for key in ("fx", "pal", "sx", "ix", "c1", "c2", "c3"):
        if as_int(seg.get(key)) != as_int(target.get(key)):
            return False
    try:
        actual = [as_int(v) for v in (seg.get("col") or [[0, 0, 0]])[0][:3]]
        wanted = [as_int(v) for v in (target.get("col") or [[0, 0, 0]])[0][:3]]
        if actual != wanted:
            return False
    except (TypeError, IndexError):
        pass
    return True


def fetch_device_info(host: str = None, timeout: float = 1.5):
    """Read /json/info. Returns (ok, info_dict, error)."""
    host = host or config.get("esp32_ip")
    if not host:
        return False, None, "No device address configured"
    try:
        r = requests.get(f"http://{host}/json/info", timeout=timeout)
        if r.status_code != 200:
            return False, None, f"HTTP {r.status_code}"
        info = r.json()
        if "ver" not in info:
            return False, None, "Not a WLED device"
        return True, info, None
    except Exception as e:
        return False, None, str(e)


def scan_for_wled(timeout: float = 0.35, max_workers: int = 64):
    """Sweep the local /24 for a device answering like WLED."""
    import concurrent.futures
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        return None

    base = ".".join(local_ip.split(".")[:3])
    if base in ("127.0.0", "0.0.0"):
        return None

    def probe(last_octet: int):
        host = f"{base}.{last_octet}"
        try:
            r = requests.get(f"http://{host}/json/info", timeout=timeout)
            if r.status_code != 200:
                return None
            info = r.json()
            if info.get("ver") and "leds" in info:
                return host
        except Exception:
            return None
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for result in pool.map(probe, range(1, 255)):
            if result:
                return result
    return None


def resolve_wled_host():
    """Configured address first, then mDNS, then a subnet scan."""
    for host in (config.get("esp32_ip"), "wled.local"):
        if not host:
            continue
        ok, info, err = fetch_device_info(host, timeout=1.2)
        if ok:
            return host, None
    found = scan_for_wled()
    if found:
        return found, None
    return None, "No WLED device found on the network"


def parse_effect_defaults(entries):
    """
    Parse /json/fxdata into {effect_id: {pal, sx, ix, c1, c2, c3, ...}}.

    Each entry looks like:
        "!,Duty cycle;!,!;!;01"
        "!,Spawning rate;!,!;!;12;ix=128,pal=0"

    The last ';' field holds WLED's own defaults for that effect. Applying them
    is what makes an effect actually animate: several effects render nothing
    useful unless their custom sliders (c1..c3) have their intended values.
    """
    defaults = {}
    if not isinstance(entries, list):
        return defaults

    for effect_id, entry in enumerate(entries):
        if not isinstance(entry, str) or "=" not in entry:
            continue
        last = entry.split(";")[-1]
        if "=" not in last:
            continue
        opts = {}
        for token in last.split(","):
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            key = key.strip()
            try:
                opts[key] = int(value)
            except (TypeError, ValueError):
                continue
        if opts:
            defaults[effect_id] = opts
    return defaults


def fetch_effect_data(host: str, max_age: float = 120):
    """Return (effect names, per-effect defaults), cached."""
    now = time.time()
    if _effects_cache["names"] and now - _effects_cache["ts"] < max_age:
        return _effects_cache["names"], _effects_cache["defaults"]

    names = []
    defaults = {}
    try:
        r = requests.get(f"http://{host}/json/effects", timeout=3)
        if r.status_code == 200:
            names = r.json()
    except Exception as e:
        logging.warning(f"Could not read WLED effects: {e}")

    try:
        r = requests.get(f"http://{host}/json/fxdata", timeout=4)
        if r.status_code == 200:
            defaults = parse_effect_defaults(r.json())
    except Exception as e:
        logging.warning(f"Could not read WLED effect metadata: {e}")

    if names:
        _effects_cache.update(ts=now, names=names, defaults=defaults)
    return _effects_cache["names"], _effects_cache["defaults"]

# WLED's fxdata leaves speed/intensity out for some effects. These name-based
# fallbacks give every effect a usable starting point, so the Custom page can
# offer a recommended value for each slider instead of a dead control.
_SLOW_EFFECT_HINTS = (
    "fire", "candle", "lava", "plasma", "breathe", "ocean", "sunset",
    "aurora", "sunrise", "smoke", "cloud", "fade", "melt", "glitter",
    "twinkle", "star", "peaceful", "gradient",
)
_FAST_EFFECT_HINTS = (
    "strobe", "chase", "scan", "comet", "theater", "knight", "blink",
    "flash", "beat", "bounce", "jump", "rainbow", "flow", "wave",
    "swirl", "ball", "runner", "sparkle", "party",
)

def _fallback_recommendation(name):
    """(speed, intensity) used only when fxdata has no sx/ix for this effect."""
    low = (name or "").lower()
    if any(word in low for word in _FAST_EFFECT_HINTS):
        return 190, 140
    if any(word in low for word in _SLOW_EFFECT_HINTS):
        return 96, 170
    return 128, 128

def with_recommendations(names, defaults):
    """
    Guarantee sx/ix for every effect.

    WLED's documented values always win; the fallbacks only fill in the blanks
    so both sliders can show a recommended value for every effect, not just
    the ones WLED ships defaults for.
    """
    filled = {k: dict(v) for k, v in defaults.items()}
    for effect_id, name in enumerate(names):
        opts = filled.setdefault(effect_id, {})
        speed, intensity = _fallback_recommendation(name)
        opts.setdefault("sx", speed)
        opts.setdefault("ix", intensity)
    return filled


# ============================================================================
# CONFIG
# ============================================================================

DEFAULT_CONFIG = {
    "esp32_ip": "wled.local",
    "led_count": 8,

    "mode": "off",
    "last_mode": "performance",
    "power_on": True,
    # Light the strip again automatically the next time the app launches
    "resume_on_start": True,

    # Performance rotation
    "perf_test_cycle_time": 5.0,
    "high_usage_threshold": 90,
    "brightness_min": 20,
    "brightness_max": 255,
    # Three-point colour ramps for the performance mode (0 %, 50 %, 100 % load)
    "perf_cpu_colors": [[0, 220, 70], [255, 190, 0], [255, 30, 20]],
    "perf_ram_colors": [[0, 60, 160], [0, 100, 220], [0, 140, 255]],
    "perf_gpu_colors": [[70, 0, 140], [130, 35, 200], [190, 70, 255]],
    "perf_dim_with_load": False,

    # Music
    "music_renderer": "spectrum",
    "ledfx_enabled": False,
    "ledfx_panel_host": "",
    "ledfx_panel_managed": False,
    "ledfx_follow_windows_audio": True,
    "music_color_palette": "default",
    "music_color_from": [0, 120, 255],
    "music_color_to": [255, 40, 80],
    "music_source": "system",
    "music_device_id": None,
    "music_fps": 60,
    "music_sensitivity": 1.6,
    "music_bass_sensitivity": 1.0,
    "music_mid_sensitivity": 1.0,
    "music_treble_sensitivity": 1.0,
    "music_reaction_speed": 0.55,
    "volume_light_enabled": True,

    # Sound Settings. Endpoint IDs are auto-detected and persisted after the
    # first successful scan. DSP profiles are keyed by endpoint ID.
    "audio_output_roles": {"speaker": None, "amplifier": None},
    "audio_master_volume": 50,
    "audio_master_mute": False,
    "audio_dsp_profiles": {},
    # legacy = Windows routes one endpoint (and may use Stereo Mix Listen).
    # dual/amplifier = VB-Cable capture plus in-app per-output DSP.
    "audio_routing_mode": "legacy",
    "audio_route_controls": {},

    # Screen
    "screen_mode": "dominant",
    "screen_monitor": 1,
    "screen_fps": 30,

    # Custom / manual
    "custom_color": [255, 0, 0],
    "custom_brightness": 200,
    "custom_effect": 0,
    "custom_effect_speed": 128,
    "custom_effect_intensity": 128,
    "custom_palette": 0,
    "custom_c1": 128,
    "custom_c2": 128,
    "custom_c3": 16,
}


def load_config():
    global config
    try:
        with open(BASE_DIR / "config.json", "r") as f:
            loaded = json.load(f)
    except Exception:
        loaded = {}

    config = copy.deepcopy(DEFAULT_CONFIG)
    config.update(loaded or {})

    # Older config files may miss newer keys
    for key, value in DEFAULT_CONFIG.items():
        config.setdefault(key, value)

    # Copy nested defaults instead of retaining shared mutable dictionaries.
    roles = config.get("audio_output_roles")
    if not isinstance(roles, dict):
        roles = {}
    config["audio_output_roles"] = {
        "speaker": roles.get("speaker"),
        "amplifier": roles.get("amplifier"),
    }
    if not isinstance(config.get("audio_dsp_profiles"), dict):
        config["audio_dsp_profiles"] = {}
    if config.get("audio_routing_mode") not in ("legacy", "dual", "amplifier"):
        config["audio_routing_mode"] = "legacy"
    if not isinstance(config.get("audio_route_controls"), dict):
        config["audio_route_controls"] = {}

    save_config()


def save_config():
    try:
        with config_lock:
            equalizer_apo._atomic_write(BASE_DIR / "config.json", json.dumps(config, indent=2))
    except Exception as e:
        logging.warning(f"Could not write config.json: {e}")


def _output_names() -> dict:
    return {d["id"]: d["name"] for d in windows_audio.list_outputs().get("devices", [])}


def _route_controls_for_roles(roles: dict) -> dict:
    controls = config.setdefault("audio_route_controls", {})
    for endpoint_id in (roles.get("speaker"), roles.get("amplifier")):
        if endpoint_id and endpoint_id not in controls:
            controls[endpoint_id] = default_route_control()
    return controls


def ensure_playable_default() -> bool:
    """When the router is down, never leave Windows playing into silent VB-Cable."""
    global routing_warning
    with audio_routing_lock:
        if audio_router.starting or audio_router.status().get("running"):
            return False
        state = windows_audio.list_outputs()
        devices = state.get("devices", [])
        default = next((d for d in devices if d.get("id") == state.get("default_id")), {})
        if "cable" not in default.get("name", "").lower():
            return False
        roles = config.get("audio_output_roles", {})
        fallback = next((d for role in ("speaker", "amplifier")
                         for d in devices if d.get("id") == roles.get(role)
                         and d.get("active") and "cable" not in d.get("name", "").lower()), None)
        if not fallback:
            routing_warning = "Dual sound is off and no physical sound output is available in Windows."
            return False
        if not config.get("audio_safety_default_restore"):
            config["audio_safety_default_restore"] = {
                "original_id": default["id"], "fallback_id": fallback["id"],
                "default_roles": windows_audio.default_roles()}
            save_config()
        windows_audio.set_default(fallback["id"])
        routing_warning = (routing_warning or "Dual sound stopped.") + f" Windows sound is playing through {fallback['name']} until dual sound can start."
        return True


def recover_audio_safety(reason: str):
    """Restore a failed session and keep Windows audible while a sink is missing."""
    global routing_warning, owns_audio_session
    with audio_routing_lock:
        idle_output_mute.stop()
        audio_router.stop()
        errors = routing_recovery.restore() if owns_audio_session or routing_recovery.load() else []
        owns_audio_session = bool(errors)
        routing_warning = reason + " " + ("Recovery needs attention: " + "; ".join(errors) if errors else "Saved Windows audio state restored.")
        ensure_playable_default()


def apply_audio_routing(mode: str) -> dict:
    """Disable the legacy mirror before opening streams, commit or roll back."""
    global routing_warning, router_retry_at, router_retry_delay, owns_audio_session
    mode = str(mode or "legacy").lower()
    if mode not in ("legacy", "dual", "amplifier"):
        raise ValueError("Unknown routing mode")
    with audio_routing_lock:
        previous_mode = config.get("audio_routing_mode", "legacy")
        if mode == "legacy":
            idle_output_mute.stop()
            master_volume_monitor.stop()
            audio_router.set_master(100.0, False, gain=1.0)
            audio_router.stop()
            audio_router.mode = "legacy"
            config.pop("audio_safety_default_restore", None)
            errors = routing_recovery.restore()
            owns_audio_session = bool(errors)
            if errors:
                raise AudioControlError("; ".join(errors))
            # Explicit Legacy selection must have a playable Windows path.
            state = windows_audio.list_outputs()
            default = next((d for d in state.get("devices", []) if d.get("is_default")), {})
            if "cable" in default.get("name", "").lower():
                speaker = config.get("audio_output_roles", {}).get("speaker")
                if speaker:
                    windows_audio.set_default(speaker)
                    routing_warning = "Legacy selected: Windows default changed to Speakers. Stereo Mix Listen restored to its saved state; mirroring may need manual setup."
            config["audio_routing_mode"] = "legacy"
            # Restore saved APO processing only in Legacy mode. Direct modes
            # own the DSP chain and must not be processed a second time.
            equalizer_apo.apply(config.get("audio_dsp_profiles", {}), _output_names())
            save_config()
            return audio_router.status()

        inventory = audio_router.devices(refresh=not audio_router.running)
        if not inventory.get("vb_cable_installed"):
            raise AudioControlError(
                (str(inventory.get("error")) + ". " if inventory.get("error") else "") +
                "VB-Cable is required. Install its free x64 driver, restart Windows, "
                "then set CABLE Input as the default Windows output."
            )
        roles = windows_audio.detect_roles(config.get("audio_output_roles"))
        required = ["amplifier"] if mode == "amplifier" else ["speaker", "amplifier"]
        if any(not roles.get(role) for role in required):
            raise AudioControlError("Select every physical output required by this routing mode.")
        names = _output_names()
        ids = [roles[role] for role in required]
        if len(set(ids)) != len(ids) or any("cable" in names.get(i, "").lower() for i in ids):
            raise AudioControlError("Choose distinct physical outputs; a cable endpoint would create a feedback loop.")
        missing = [role for role in required if roles[role] not in names]
        if missing:
            labels = {"speaker": "Speakers (back port)", "amplifier": "Amplifier (front port)"}
            raise AudioControlError(f"{', '.join(labels[role] for role in missing)} is not available in Windows. Reconnect or enable that output, then click Turn on dual sound.")
        current = windows_audio.list_outputs()
        safety = config.get("audio_safety_default_restore") or {}
        owns_fallback = safety and current.get("default_id") == safety.get("fallback_id")
        if current.get("default_id") != inventory.get("cable_render", {}).get("id") and not owns_fallback:
            raise AudioControlError("CABLE Input is not the Windows default output. Use the explicit Set CABLE Input default button, then apply routing.")
        controls = _route_controls_for_roles(roles)
        routing_recovery.prepare(ids)
        owns_audio_session = True
        try:
            idle_output_mute.stop()
            audio_router.stop()
            listen = windows_audio.stereo_mix_listen(False)
            if listen.get("error"):
                raise AudioControlError(listen["error"])
            # Only bypass this controller's include; unrelated APO settings
            # stay intact and are reported as additional processing.
            if equalizer_apo.config_dir():
                bypass_profiles = {endpoint_id: dict(profile, enabled=False)
                                   for endpoint_id, profile in config.get("audio_dsp_profiles", {}).items()}
                bypass = equalizer_apo.apply(bypass_profiles, names)
                if not bypass.get("success"):
                    raise AudioControlError(bypass.get("error", "Cannot bypass the managed APO include"))
            cable_id = (inventory.get("cable_render") or {}).get("id")
            if cable_id:
                try:
                    gain_state = windows_audio.endpoint_gain_state(cable_id)
                    if isinstance(gain_state, dict) and "gain" in gain_state:
                        audio_router.set_master(gain_state["volume"], gain_state["mute"], gain=gain_state["gain"])
                        config["audio_master_volume"] = gain_state["volume"]
                        config["audio_master_mute"] = gain_state["mute"]
                except Exception:
                    pass
            result = audio_router.start(mode, roles, names,
                                       config.get("audio_dsp_profiles", {}), controls)
            if not result.get("running"):
                raise AudioControlError(result.get("error") or "The direct audio router could not start.")
            windows_audio.reserve_router_endpoints(ids)
            idle_output_mute.start(ids)
            if cable_id:
                master_volume_monitor.start(cable_id)
            if owns_fallback:
                windows_audio.set_default(inventory["cable_render"]["id"])
                config.pop("audio_safety_default_restore", None)
        except Exception as exc:
            idle_output_mute.stop()
            master_volume_monitor.stop()
            audio_router.stop()
            errors = routing_recovery.restore()
            routing_warning = "Startup rolled back. " + ("; ".join(errors) if errors else "Previous endpoint levels, APO files and Stereo Mix Listen restored.")
            # Recover a previously running direct path before using safety output.
            restored = False
            if previous_mode != "legacy" and previous_mode != mode:
                try:
                    restored = bool(apply_audio_routing(previous_mode).get("running"))
                except Exception:
                    pass
            if not restored:
                speaker = roles.get("speaker")
                if speaker in names:
                    config["audio_safety_default_restore"] = {"original_id": inventory["cable_render"]["id"], "fallback_id": speaker,
                                                              "default_roles": windows_audio.default_roles()}
                    windows_audio.set_default(speaker)
                    routing_warning += " Safety fallback selected Speakers as Windows default. Set CABLE Input default to retry."
                    save_config()
            router_retry_at = time.monotonic() + 30
            raise AudioControlError(str(exc) + " " + routing_warning) from exc
        config["audio_output_roles"] = roles
        config["audio_routing_mode"] = mode
        save_config()
        routing_warning = None
        router_retry_delay = 3.0
        result["stereo_mix_listen"] = listen
        return result


def router_watchdog():
    """Restart direct routing after transient device unplug/reconnect."""
    global router_retry_at, router_retry_delay, routing_warning
    while not stop_event.is_set():
        mode = config.get("audio_routing_mode", "legacy")
        router_state = audio_router.status()
        if mode != "legacy" and not audio_router.starting and not router_state.get("running"):
            # A user or Windows can switch the default back to VB-Cable while
            # the physical output is missing. Guard this even during retry backoff.
            if audio_routing_lock.acquire(blocking=False):
                try:
                    if config.get("audio_routing_mode") == mode:
                        ensure_playable_default()
                except Exception:
                    logging.exception("Could not select the playable safety output")
                finally:
                    audio_routing_lock.release()
            now = time.monotonic()
            detail = audio_router.error_detail or {}
            if now >= router_retry_at and detail.get("retryable", True):
                router_retry_at = now + router_retry_delay
                try:
                    # Never race a user-initiated startup or mode transition.
                    if audio_routing_lock.acquire(blocking=False):
                        try:
                            if config.get("audio_routing_mode") != mode:
                                continue
                            audio_router.restarts += 1
                            apply_audio_routing(mode)
                        finally:
                            audio_routing_lock.release()
                except Exception as exc:
                    original = audio_router.error
                    try:
                        recover_audio_safety(str(exc))
                    except Exception as recovery_exc:
                        routing_warning = f"Audio recovery failed: {recovery_exc}"
                        logging.exception(routing_warning)
                    audio_router.error = original or str(exc)
                    router_retry_delay = min(60, router_retry_delay * 2)
                    router_retry_at = time.monotonic() + router_retry_delay
        elif mode == "dual" and not audio_router.starting and router_state.get("degraded"):
            # Keep the surviving output playing while polling Core Audio for the
            # invalidated/disconnected output to become active again.
            now = time.monotonic()
            outputs = router_state.get("outputs") or {}
            roles = config.get("audio_output_roles") or {}
            missing_ids = [roles.get(role) for role, info in outputs.items() if info.get("error") and roles.get(role)]
            if missing_ids and now >= router_retry_at:
                ready = True
                for eid in missing_ids:
                    try:
                        if not windows_audio.get_device(eid).get("active"):
                            ready = False
                            break
                    except Exception:
                        ready = False
                        break
                if ready and audio_routing_lock.acquire(blocking=False):
                    try:
                        router_retry_at = now + 3.0
                        if config.get("audio_routing_mode") == "dual":
                            audio_router.restarts += 1
                            apply_audio_routing("dual")
                    except Exception as exc:
                        logging.warning("Degraded dual router recovery attempt deferred: %s", exc)
                        router_retry_at = time.monotonic() + 5.0
                    finally:
                        audio_routing_lock.release()
        # In normal Windows routing (or while Dual waits for a device), the
        # taskbar controls the current physical default. Watch that endpoint
        # too so volume-key light feedback works outside active Dual mode.
        if not audio_router.starting and not audio_router.status().get("running"):
            try:
                default_id = windows_audio.list_outputs().get("default_id")
                if default_id:
                    master_volume_monitor.start(default_id)
            except Exception:
                logging.debug("Windows volume light monitor is waiting for a default output", exc_info=True)
        stop_event.wait(1.0)


def router_analysis_status() -> dict:
    samples = audio_router.read(2048)
    if samples is None or len(samples) < 2048:
        return SoundMonitor._empty()
    with router_analysis_lock:
        result = router_analyzer.analyze(samples)
    return {
        "bands": [round(float(x), 4) for x in result["bands"]],
        "bass": round(float(result["bass"]), 4),
        "mid": round(float(result["mid"]), 4),
        "treble": round(float(result["treble"]), 4),
        "vu_level": round(float(result["vu_level"]), 4),
        "beat": bool(result["beat_detected"]),
        "beat_strength": round(float(result.get("beat_strength", 0)), 4),
    }


# ============================================================================
# COLOUR / BRIGHTNESS MAPPING
# ============================================================================

def clamp01(v):
    return max(0.0, min(1.0, float(v)))


def lerp(a, b, t):
    return a + (b - a) * t


def lerp_rgb(c1, c2, t):
    t = clamp01(t)
    return (
        int(lerp(c1[0], c2[0], t)),
        int(lerp(c1[1], c2[1], t)),
        int(lerp(c1[2], c2[2], t)),
    )


def _rgb_from_value(raw, default):
    """Coerce a list/tuple or a hex string into an RGB triple."""
    if isinstance(raw, str):
        text = raw.strip().lstrip("#")
        try:
            if len(text) == 6:
                n = int(text, 16)
                return ((n >> 16) & 255, (n >> 8) & 255, n & 255)
        except ValueError:
            pass
        return tuple(default)

    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        try:
            return tuple(max(0, min(255, int(v))) for v in raw[:3])
        except (TypeError, ValueError):
            return tuple(default)
    return tuple(default)

def configured_colour(key: str, default):
    """Read an RGB triple from config. Lists and hex strings are accepted."""
    return _rgb_from_value(config.get(key, default), default)

# Default three-point ramps: 0 %, 50 %, 100 % load.
DEFAULT_RAMPS = {
    "perf_cpu_colors": [(0, 220, 70), (255, 190, 0), (255, 30, 20)],
    "perf_ram_colors": [(0, 60, 160), (0, 100, 220), (0, 140, 255)],
    "perf_gpu_colors": [(70, 0, 140), (130, 35, 200), (190, 70, 255)],
}

# Load percentage where the first ramp colour starts mixing into the second.
# 0 = the whole 0-50 % span blends; raise it to hold the low colour.
RAMP_LOW_STOP = 0.0

def configured_ramp(key: str):
    """Read a 0/50/100 % ramp from config, falling back per stop."""
    default = DEFAULT_RAMPS[key]
    raw = config.get(key)
    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        return list(default)
    return [_rgb_from_value(raw[i], default[i]) for i in range(3)]

def _rgb_to_hsv(rgb):
    r, g, b = (c / 255.0 for c in rgb)
    mx, mn = max(r, g, b), min(r, g, b)
    d = mx - mn
    h = 0.0
    if d:
        if mx == r:
            h = 60 * (((g - b) / d) % 6)
        elif mx == g:
            h = 60 * ((b - r) / d + 2)
        else:
            h = 60 * ((r - g) / d + 4)
    s = 0.0 if mx == 0 else d / mx
    return h % 360, s, mx

def _hsv_to_rgb(h, s, v):
    h = h % 360
    c = v * s
    x = c * (1 - abs(((h / 60) % 2) - 1))
    m = v - c
    if h < 60:
        r, g, b = c, x, 0
    elif h < 120:
        r, g, b = x, c, 0
    elif h < 180:
        r, g, b = 0, c, x
    elif h < 240:
        r, g, b = 0, x, c
    elif h < 300:
        r, g, b = x, 0, c
    else:
        r, g, b = c, 0, x
    return (int(round((r + m) * 255)),
            int(round((g + m) * 255)),
            int(round((b + m) * 255)))

def blend_colours(c1, c2, t):
    """
    Blend two colours through HSV rather than RGB.

    Blue -> yellow reaches green halfway, which is what people expect when
    mixing paints. A plain RGB blend would land on grey instead.
    """
    t = clamp01(t)
    if t <= 0:
        return tuple(c1)
    if t >= 1:
        return tuple(c2)

    h1, s1, v1 = _rgb_to_hsv(c1)
    h2, s2, v2 = _rgb_to_hsv(c2)

    # Greys have no hue; borrow the other colour's so the blend stays natural.
    if s1 < 0.01:
        h1 = h2
    if s2 < 0.01:
        h2 = h1

    dh = h2 - h1
    if dh > 180:
        dh -= 360
    elif dh < -180:
        dh += 360

    return _hsv_to_rgb(h1 + dh * t,
                       s1 + (s2 - s1) * t,
                       v1 + (v2 - v1) * t)

def ramp_colour(colours, value):
    """0-50 % blends stop 1 -> stop 2, 50-100 % blends stop 2 -> stop 3."""
    pct = clamp01(value / 100.0) * 100.0
    if pct <= RAMP_LOW_STOP:
        return tuple(colours[0])
    if pct <= 50:
        return blend_colours(colours[0], colours[1],
                             (pct - RAMP_LOW_STOP) / (50.0 - RAMP_LOW_STOP))
    return blend_colours(colours[1], colours[2], (pct - 50.0) / 50.0)

def cpu_gradient(value: float):
    """CPU: user ramp, default green -> yellow -> red."""
    return ramp_colour(configured_ramp("perf_cpu_colors"), value)

def ram_colour(value: float):
    """RAM: user ramp, default dark blue -> blue -> bright blue."""
    return ramp_colour(configured_ramp("perf_ram_colors"), value)

def gpu_colour(value: float):
    """GPU: user ramp, default dark purple -> purple -> light purple."""
    return ramp_colour(configured_ramp("perf_gpu_colors"), value)

def scale_brightness(rgb, level: float):
    """Scale a colour into the configured brightness_min..brightness_max band."""
    lo = float(config.get("brightness_min", 20) or 0)
    hi = float(config.get("brightness_max", 255) or 255)
    hi = max(hi, lo)
    bri = lo + (hi - lo) * clamp01(level)
    factor = bri / 255.0
    return tuple(int(max(0, min(255, c * factor))) for c in rgb)


# ============================================================================
# TRANSITIONS
# ============================================================================
# Every visual change passes through a short crossfade instead of a hard cut.
# That is what stops mode switches and power toggles from looking like blinks.

_fade = {"active": False, "from": [], "start": 0.0, "duration": 0.45}


def lerp_rgb(c1, c2, t):
    t = clamp01(t)
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def smoothstep(t: float) -> float:
    t = clamp01(t)
    return t * t * (3.0 - 2.0 * t)


def begin_fade(duration: float = 0.45):
    """Crossfade from whatever is currently on the strip."""
    _fade["from"] = list(last_colors)
    _fade["start"] = time.time()
    _fade["duration"] = max(0.05, float(duration))
    _fade["active"] = bool(_fade["from"])


def apply_fade(colors, now: float = None):
    """Blend a freshly computed frame out of the pre-switch frame."""
    if not _fade["active"]:
        return colors

    now = now or time.time()
    t = (now - _fade["start"]) / _fade["duration"]
    if t >= 1.0:
        _fade["active"] = False
        return colors

    k = smoothstep(t)
    src = _fade["from"]
    out = []
    for i, c in enumerate(colors):
        f = src[i] if i < len(src) else (0, 0, 0)
        out.append(lerp_rgb(f, c, k))
    return out


def send_fade_to(target, seconds: float = 0.45, led_count: int = 8):
    """
    Drive a timed crossfade straight over DDP.

    Used for the music-mode confirmation and for power off, where the control
    loop is paused and we own the strip for the duration.
    """
    if ddp is None:
        return
    start = list(last_colors[:led_count])
    while len(start) < led_count:
        start.append((0, 0, 0))
    if isinstance(target, tuple):
        target = [target] * led_count
    target = list(target[:led_count])
    while len(target) < led_count:
        target.append((0, 0, 0))

    steps = max(6, int(seconds * 30))
    pause = seconds / steps
    for step in range(1, steps + 1):
        k = smoothstep(step / steps)
        frame = [lerp_rgb(start[i], target[i], k) for i in range(led_count)]
        ddp.send_pixels(frame)
        time.sleep(pause)
    last_colors[:] = target


# ============================================================================
# CONTROL LOOP
# ============================================================================

def send_mode_indicator(mode: str):
    """
    Smooth confirmation when entering a realtime mode.

    Music gets the blue/red signature the user asked for; the other modes
    simply crossfade into their first live frame, so switching never looks
    like a blink.
    """
    if ddp is None:
        return
    try:
        if mode == "music":
            send_fade_to((0, 70, 255), 0.30)
            send_fade_to((255, 25, 25), 0.30)
            send_fade_to((0, 70, 255), 0.30)
            send_fade_to((255, 25, 25), 0.30)
            send_fade_to((0, 0, 0), 0.35)
    except Exception as e:
        logging.warning(f"Mode indicator failed: {e}")


def stop_workers(keep_mode: str = None):
    """Shut down capture workers the incoming mode does not need."""
    global audio_capture, audio_analyzer, screen_capture, music_renderer

    if keep_mode != "music":
        if audio_capture is not None:
            try:
                audio_capture.stop()
            except Exception:
                pass
            audio_capture = None
        audio_analyzer = None
        music_renderer = None

    if keep_mode != "screen":
        if screen_capture is not None:
            try:
                screen_capture.stop()
            except Exception:
                pass
            screen_capture = None


def follow_managed_ledfx_audio():
    with ledfx_bridge.lock:
        ledfx_bridge.follow_windows_audio(
            windows_audio.default_output_name, config.get("ledfx_follow_windows_audio", True))


def control_loop():
    """One thread, one active mode, one output path. Never crashes."""
    global last_error, ddp, off_volume_sender, stats_cache, last_analysis, frame_stats
    global perf_test_state, last_colors, _last_custom_payload, _last_power_sync
    global audio_capture, audio_analyzer, music_renderer, screen_capture
    global loop_state, _custom_transition, _custom_verify_at

    logging.info("Control loop started")
    frame_count = 0
    fps_t0 = time.time()
    last_mode = None
    volume_light_was_active = False
    volume_light_base = []

    while not stop_event.is_set():
        try:
            mode = config.get("mode", "off")
            power_on = bool(config.get("power_on", True))
            active = power_on and mode != "off"
            led_count = int(config.get("led_count", 8) or 8)
            if active and off_volume_sender is not None:
                off_volume_sender.release()
                off_volume_sender.close()
                off_volume_sender = None
                _last_power_sync = None

            use_ledfx = active and mode == "music" and config.get("ledfx_enabled", False)
            panel_host = config.get("ledfx_panel_host") if use_ledfx else None
            volume_host = (local_host(panel_host) if panel_host else ledfx_bridge.url) if use_ledfx else None
            if ledfx_volume_handoff.host and ledfx_volume_handoff.host != volume_host:
                ledfx_volume_handoff.restore()
            if ledfx_panel.host and ledfx_panel.host != panel_host:
                stop_panel_owner()
                last_mode = None
            if panel_host:
                if ledfx_panel.host != panel_host:
                    stop_workers()
                    if ledfx_bridge.active and ledfx_bridge.url != panel_host:
                        ledfx_bridge.disable()
                    if ddp is not None:
                        ddp.release()
                    ledfx_panel.host = panel_host
                    ledfx_panel.ip = DDPController._clean_ip(config.get("esp32_ip"))
                try:
                    if config.get("ledfx_panel_managed") and not ledfx_bridge.active:
                        ledfx_bridge.start()
                        ledfx_bridge.active = True
                    ledfx_panel.check(panel_host)
                    if panel_host == ledfx_bridge.url and ledfx_bridge.active:
                        follow_managed_ledfx_audio()
                except Exception as exc:
                    ledfx_panel.error = str(exc)
                showing_volume = render_ledfx_volume(panel_host, config.get("esp32_ip"), led_count)
                loop_state.update(mode="music",last_tick=time.time(),owner="ledfx",
                                  ledfx_host=panel_host,volume_light=showing_volume)
                frame_stats["fps"] = 0
                if audio_router.running:
                    last_analysis = router_analysis_status()
                last_mode = None
                stop_event.wait(VOLUME_LIGHT_FRAME_INTERVAL if showing_volume else 0.1)
                continue
            if use_ledfx:
                try:
                    target = (DDPController._clean_ip(config.get("esp32_ip")), led_count)
                    if ledfx_bridge.active and ledfx_bridge.target != target:
                        ledfx_bridge.disable()
                    if not ledfx_bridge.active:
                        stop_workers()
                        if ddp is not None:
                            ddp.release()
                        follow_windows = config.get("ledfx_follow_windows_audio", True)
                        output_name = windows_audio.default_output_name() if follow_windows else None
                        ledfx_bridge.enable(*target, output_name=output_name, follow_windows=follow_windows)
                        wled_power(True)
                    ledfx_bridge.check()
                    follow_managed_ledfx_audio()
                    showing_volume = render_ledfx_volume(ledfx_bridge.url, config.get("esp32_ip"), led_count)
                    if audio_router.running:
                        last_analysis = router_analysis_status()
                    frame_stats["fps"] = 0
                    loop_state.update(mode="music", last_tick=time.time(), owner="ledfx",
                                      volume_light=showing_volume)
                    last_mode = None
                    stop_event.wait(VOLUME_LIGHT_FRAME_INTERVAL if showing_volume else 0.1)
                    continue
                except Exception as exc:
                    ledfx_volume_handoff.restore()
                    ledfx_bridge.disable()
                    ledfx_bridge.error = str(exc)
                    config["ledfx_enabled"] = False
                    save_config()
                    last_error = f"LedFx stopped: {exc}. Controller music effects restored."
                    logging.exception(last_error)
            elif ledfx_bridge.active:
                ledfx_bridge.disable()
                last_mode = None
            loop_state["owner"] = "controller"

            loop_state["mode"] = mode
            loop_state["ticks"] = loop_state.get("ticks", 0) + 1
            loop_state["last_tick"] = time.time()

            # ---------------------------------------------------- power off
            if not active:
                pulse = volume_light_state()
                if pulse is not None:
                    if off_volume_sender is None:
                        off_volume_sender = DDPController(config.get("esp32_ip"), led_count=led_count)
                        off_volume_sender.send_pixels([(0, 0, 0)] * led_count)
                        wled_power(True)
                    fill, blend = pulse
                    frame = volume_light_frame([(0, 0, 0)] * led_count, fill, blend)
                    ok, error = off_volume_sender.send_pixels(frame)
                    if not ok:
                        last_error = error
                        loop_state["volume_light_error"] = error or "WLED did not accept the volume display"
                    else:
                        last_colors[:] = frame
                        loop_state.pop("volume_light_error", None)
                    loop_state["volume_light"] = True
                    stop_event.wait(VOLUME_LIGHT_FRAME_INTERVAL)
                    continue
                if off_volume_sender is not None:
                    off_volume_sender.release()
                    off_volume_sender.close()
                    off_volume_sender = None
                    _last_power_sync = None
                    loop_state["volume_light"] = False
                if _last_power_sync is not False:
                    if ddp is not None:
                        try:
                            ddp.send_solid(0, 0, 0)
                        except Exception:
                            pass
                    ok, err = wled_power(False, transition=2)
                    _last_power_sync = False
                    if not ok:
                        last_error = err
                    last_colors[:] = [(0, 0, 0)] * led_count
                    logging.info("Output off")
                last_mode = None
                stop_workers()
                time.sleep(0.4)
                continue

            # ----------------------------------------------------- power on
            if _last_power_sync is not True:
                ok, err = wled_power(True)
                _last_power_sync = True
                if not ok:
                    last_error = err
                else:
                    last_error = None

            # A connection test owns the strip for a moment
            if time.time() < _realtime_pause_until:
                time.sleep(0.02)
                continue

            # ------------------------------------------------- ddp controller
            ip = config.get("esp32_ip")
            if (ddp is None
                    or ddp.ip_address != DDPController._clean_ip(ip)
                    or ddp.led_count != led_count):
                if ddp is not None:
                    try:
                        ddp.close()
                    except Exception:
                        pass
                ddp = DDPController(ip, led_count=led_count)

            # --------------------------------------------- mode change
            if mode != last_mode:
                # Tear workers down here, on the loop's own thread. Doing it
                # from a Flask request thread used to race with the renderer
                # and crash a frame with "NoneType has no attribute render".
                stop_workers(keep_mode=mode)

                # Coming out of Custom, WLED is rendering its own effect. Let
                # WLED fade that effect to black first, then take over with a
                # black DDP frame, so there is no hard cut.
                if last_mode == "custom" and mode != "custom":
                    try:
                        wled_post({"bri": 0, "transition": 5})
                        time.sleep(0.55)
                        if ddp is not None:
                            ddp.send_solid(0, 0, 0)
                        wled_post({"bri": 255, "transition": 0})
                        last_colors[:] = [(0, 0, 0)] * led_count
                    except Exception:
                        pass

                if mode == "custom":
                    # Hand the strip back to WLED's own effect engine.
                    # A longer transition lets WLED fade into the new effect.
                    _custom_transition = 12
                    try:
                        ddp.release()
                    except Exception:
                        pass
                    _last_custom_payload = None
                else:
                    send_mode_indicator(mode)
                    begin_fade(1.0)

                if mode == "performance":
                    perf_test_state["current"] = "cpu"
                    perf_test_state["last_switch"] = time.time()
                if mode == "music":
                    music_renderer = None
                last_mode = mode
                logging.info(f"Mode -> {mode}")

            # Keep light writes on this thread. The Windows volume callback
            # only queues a pulse, so it cannot race WLED or the DDP renderer.
            pulse = volume_light_state()
            if pulse is not None:
                fill, blend = pulse
                loop_state["volume_light"] = True
                if mode == "music":
                    # Keep the lighting capture current while the brief white
                    # response is shown; physical audio playback is untouched.
                    if audio_router.running:
                        audio_router.read(2048)
                    elif audio_capture is not None:
                        audio_capture.read(2048)
                if not volume_light_was_active:
                    volume_light_base = list(last_colors[:led_count])
                    volume_light_base += [(0, 0, 0)] * (led_count - len(volume_light_base))
                volume_light_was_active = True
                colors = volume_light_frame(volume_light_base, fill, blend)
                ok, error = ddp.send_pixels(colors)
                if ok:
                    last_colors[:] = colors
                    loop_state.pop("volume_light_error", None)
                else:
                    loop_state["volume_light_error"] = error or "WLED did not accept the volume display"
                stop_event.wait(VOLUME_LIGHT_FRAME_INTERVAL)
                continue
            if volume_light_was_active:
                volume_light_was_active = False
                loop_state["volume_light"] = False
                if mode == "custom":
                    ddp.release()
                    _last_custom_payload = None
                    _custom_transition = 4
                else:
                    # A paused music source or missing screen frame may not
                    # render again soon. Restore the saved frame ourselves.
                    ddp.send_pixels(volume_light_base)
                    last_colors[:] = volume_light_base
                    begin_fade(0.35)

            # ============================================ PERFORMANCE
            if mode == "performance":
                stats = stats_cache or get_all_stats()

                now = time.time()
                cycle = float(config.get("perf_test_cycle_time", 5.0) or 5.0)
                if now - perf_test_state["last_switch"] >= cycle:
                    order = ["cpu", "ram"]
                    if stats.get("gpu_available"):
                        order.append("gpu")
                    current = perf_test_state.get("current", "cpu")
                    idx = order.index(current) if current in order else 0
                    perf_test_state["current"] = order[(idx + 1) % len(order)]
                    perf_test_state["last_switch"] = now

                metric = perf_test_state.get("current", "cpu")
                value = float(stats.get(metric, 0) or 0)
                threshold = float(config.get("high_usage_threshold", 90) or 90)

                if value >= threshold:
                    # Solid red warning. Deliberately no strobe: strobing was
                    # what made the strip feel like it was blinking.
                    target = (255, 20, 10)
                elif metric == "cpu":
                    target = cpu_gradient(value)
                elif metric == "ram":
                    target = ram_colour(value)
                else:
                    target = gpu_colour(value)

                if value < threshold and config.get("perf_dim_with_load", False):
                    target = scale_brightness(target, value / 100.0)

                # Glide between the per-metric colours instead of cutting every
                # cycle. Hard switches every couple of seconds read as flicker.
                previous = perf_test_state.get("rgb")
                if previous is None:
                    rgb = target
                else:
                    rgb = tuple(
                        int(round(previous[i] + (target[i] - previous[i]) * 0.18))
                        for i in range(3)
                    )
                perf_test_state["rgb"] = list(rgb)

                colors = apply_fade([rgb] * led_count)
                ddp.send_pixels(colors)
                last_colors[:] = colors
                frame_count += 1
                time.sleep(0.05)

            # ==================================================== MUSIC
            elif mode == "music":
                direct_audio = (config.get("audio_routing_mode") != "legacy"
                                and audio_router.status().get("running"))
                if not direct_audio and (audio_capture is None or not audio_capture.is_running):
                    audio_capture = AudioCapture(
                        source=config.get("music_source", "system"),
                        device_id=config.get("music_device_id"),
                    )
                    if not audio_capture.start():
                        last_error = audio_capture.last_error
                        time.sleep(1.0)
                        continue
                elif direct_audio and audio_capture is not None:
                    audio_capture.stop()
                    audio_capture = None

                if audio_analyzer is None or getattr(audio_analyzer, "sample_rate", None) != (48000 if direct_audio else 44100):
                    audio_analyzer = AudioAnalyzer(sample_rate=48000 if direct_audio else 44100, num_bands=8)
                try:
                    audio_analyzer.beat_threshold = float(
                        config.get("music_sensitivity", 1.6) or 1.6)
                    reaction = max(0.05, min(1.0, float(
                        config.get("music_reaction_speed", 0.55) or 0.55)))
                    audio_analyzer.attack = reaction
                    audio_analyzer.release = max(0.04, reaction * 0.5)
                except Exception:
                    pass

                renderer_name = config.get("music_renderer", "spectrum")
                palette = config.get("music_color_palette", "default")
                color_from = tuple(config.get("music_color_from", [0, 120, 255]))
                color_to = tuple(config.get("music_color_to", [255, 40, 80]))

                # A WLED palette (e.g. "wled:12") is resolved to real colour
                # stops pulled from the device itself.
                wled_stops = None
                wled_tokens = None
                if str(palette).startswith("wled:"):
                    entry = wled_palettes.find_palette(config.get("esp32_ip"), palette)
                    if entry:
                        wled_stops = entry.get("stops")
                        wled_tokens = entry.get("tokens")

                palette_key = (palette, bool(wled_stops), bool(wled_tokens))
                renderer = music_renderer
                if (renderer is None
                        or getattr(renderer, "_name", None) != renderer_name
                        or getattr(renderer, "_palette_key", None) != palette_key
                        or getattr(renderer, "color_from", None) != color_from
                        or getattr(renderer, "color_to", None) != color_to
                        or getattr(renderer, "led_count", None) != led_count):
                    renderer = create_renderer(
                        renderer_name, led_count, palette, color_from, color_to,
                        wled_stops=wled_stops, wled_tokens=wled_tokens)
                    renderer._name = renderer_name
                    renderer._palette_key = palette_key
                    music_renderer = renderer

                capture = audio_capture
                samples = audio_router.read(2048) if direct_audio else (
                    capture.read(2048) if capture is not None else None)
                if samples is not None:
                    analysis = audio_analyzer.analyze(samples)
                    # Lighting-only sensitivities: these shape WLED response
                    # without touching or reprocessing the Windows audio path.
                    bass_gain = max(0.0, min(3.0, float(
                        config.get("music_bass_sensitivity", 1.0))))
                    mid_gain = max(0.0, min(3.0, float(
                        config.get("music_mid_sensitivity", 1.0))))
                    treble_gain = max(0.0, min(3.0, float(
                        config.get("music_treble_sensitivity", 1.0))))
                    analysis["bass"] = min(1.0, analysis["bass"] * bass_gain)
                    analysis["mid"] = min(1.0, analysis["mid"] * mid_gain)
                    analysis["treble"] = min(1.0, analysis["treble"] * treble_gain)
                    bands = list(analysis.get("bands") or [])
                    for i in range(len(bands)):
                        gain = bass_gain if i < 2 else (mid_gain if i < 5 else treble_gain)
                        bands[i] = min(1.0, bands[i] * gain)
                    analysis["bands"] = bands
                    last_analysis = {
                        "bands": [round(float(x), 3) for x in bands],
                        "bass": round(float(analysis["bass"]), 3),
                        "mid": round(float(analysis["mid"]), 3),
                        "treble": round(float(analysis["treble"]), 3),
                        "vu_level": round(float(analysis["vu_level"]), 3),
                        "beat": bool(analysis["beat_detected"]),
                        "beat_strength": round(float(analysis.get("beat_strength", 0.0)), 3),
                    }
                    colors = apply_fade(renderer.render(analysis))
                    ddp.send_pixels(colors)
                    last_colors[:] = colors
                    frame_count += 1

                fps = int(config.get("music_fps", 60) or 60)
                time.sleep(1.0 / max(15, min(fps, 60)))

            # ===================================================== SCREEN
            elif mode == "screen":
                if screen_capture is None or not screen_capture.is_running:
                    screen_capture = ScreenCapture(
                        led_count=led_count,
                        mode=config.get("screen_mode", "dominant"),
                        monitor=int(config.get("screen_monitor", 1) or 1),
                        fps=int(config.get("screen_fps", 30) or 30),
                    )
                    if not screen_capture.start():
                        last_error = screen_capture.last_error
                        time.sleep(1.0)
                        continue

                capture = screen_capture
                colors = capture.get_colors() if capture is not None else None
                if colors:
                    colors = apply_fade(colors)
                    ddp.send_pixels(colors)
                    last_colors[:] = colors
                frame_count += 1
                time.sleep(1.0 / max(10, min(int(config.get("screen_fps", 30) or 30), 60)))

            # ===================================================== CUSTOM
            elif mode == "custom":
                color = config.get("custom_color", [255, 0, 0])
                brightness = int(config.get("custom_brightness", 200) or 0)
                effect = int(config.get("custom_effect", 0) or 0)
                speed = int(config.get("custom_effect_speed", 128) or 0)
                intensity = int(config.get("custom_effect_intensity", 128) or 0)
                palette = int(config.get("custom_palette", 0) or 0)
                c1 = int(config.get("custom_c1", 128) or 0)
                c2 = int(config.get("custom_c2", 128) or 0)
                c3 = int(config.get("custom_c3", 16) or 0)

                payload_key = (tuple(color), brightness, effect, speed,
                               intensity, palette, c1, c2, c3)

                body = {
                    "on": True,
                    "bri": brightness,
                    # WLED fades between settings (units of 100 ms).
                    # Entering the mode uses a slower one; knob turns stay
                    # responsive so dragging still feels instant.
                    "transition": _custom_transition,
                    "seg": [{
                        "col": [
                            [int(color[0]), int(color[1]), int(color[2])],
                            [0, 0, 0],
                            [0, 0, 0],
                        ],
                        "fx": effect,
                        "sx": speed,
                        "ix": intensity,
                        "pal": palette,
                        "c1": c1,
                        "c2": c2,
                        "c3": c3,
                    }],
                }

                if payload_key != _last_custom_payload:
                    ok, err = wled_post(body)
                    if ok:
                        _last_custom_payload = payload_key
                        _custom_transition = 4
                        scale = brightness / 255.0

                        # Preview: a palette effect shows the palette gradient,
                        # a solid effect shows the picked colour. This keeps the
                        # dots from always looking like a flat colour.
                        preview = None
                        if effect != 0:
                            entry = wled_palettes.get_palette(
                                config.get("esp32_ip"), palette)
                            if entry and (entry.get("stops") or entry.get("tokens")):
                                preview = []
                                for i in range(led_count):
                                    t = i / max(1, led_count - 1)
                                    rgb = wled_palettes.sample(
                                        entry, t,
                                        color_from=tuple(config.get(
                                            "music_color_from", [0, 120, 255])),
                                        color_to=tuple(config.get(
                                            "music_color_to", [255, 40, 80])),
                                    )
                                    preview.append(rgb or tuple(color))
                        if preview is None:
                            preview = [tuple(color)] * led_count

                        last_colors[:] = [
                            (int(px[0] * scale), int(px[1] * scale),
                             int(px[2] * scale))
                            for px in preview
                        ]
                        last_error = None
                    else:
                        last_error = err
                        time.sleep(0.5)
                else:
                    # Self-heal: WLED can be reset by its own UI, a preset, or
                    # another realtime sender. If the strip no longer matches
                    # the dashboard, push the state again.
                    now_check = time.time()
                    if now_check - _custom_verify_at >= 10.0:
                        _custom_verify_at = now_check
                        if not wled_state_matches(body):
                            logging.info("WLED state drifted; re-applying custom settings")
                            _last_custom_payload = None
                    time.sleep(0.12)

            # --------------------------------------------------------- fps
            now = time.time()
            if now - fps_t0 >= 1.0:
                frame_stats["fps"] = frame_count / (now - fps_t0)
                frame_stats["frames"] = frame_count
                frame_count = 0
                fps_t0 = now

        except Exception as e:
            logging.exception(f"Control loop error: {e}")
            last_error = str(e)
            loop_state["last_exc"] = str(e)
            time.sleep(1.0)


def stats_sampler():
    """Keeps CPU/RAM/GPU fresh for the dashboard and the performance mode."""
    global stats_cache

    # Prime psutil so the first non-blocking reading is meaningful
    try:
        get_all_stats()
    except Exception:
        pass

    while not stop_event.is_set():
        try:
            stats_cache = get_all_stats()
        except Exception as e:
            logging.warning(f"Stats sampling failed: {e}")
        stop_event.wait(1.0)


def device_watchdog():
    """
    Keeps the controller pointed at the right device.

    A power cycle can hand the ESP32 a new DHCP address, so when the configured
    address stops answering we look around the subnet and adopt what we find.
    """
    global device_online, device_error, device_info, ddp
    global _last_power_sync, _last_custom_payload

    last_scan = 0.0

    while not stop_event.is_set():
        try:
            ip = config.get("esp32_ip")
            ok, info, err = fetch_device_info(ip, timeout=1.5)
            was_online = device_online

            if ok:
                device_online = True
                device_error = None
                device_info = {
                    "name": info.get("name"),
                    "version": info.get("ver"),
                    "leds": (info.get("leds") or {}).get("count"),
                    "wifi_signal": (info.get("wifi") or {}).get("signal"),
                    "ip": ip,
                    "mac": info.get("mac"),
                    "uptime": info.get("uptime"),
                }
                if was_online is False:
                    logging.info(f"WLED back online at {ip}")
                    # Re-assert power and effect state after a power cycle
                    _last_power_sync = None
                    _last_custom_payload = None
                    if ddp is not None:
                        ddp.ip_address = DDPController._clean_ip(ip)
            else:
                device_online = False
                device_error = f"Device unreachable at {ip}"
                device_info = {}

                now = time.time()
                if now - last_scan > 20:
                    last_scan = now
                    found = scan_for_wled()
                    if found:
                        logging.info(f"WLED found at {found} (was {ip})")
                        config["esp32_ip"] = found
                        save_config()
                        device_online = True
                        device_error = None
                        _last_power_sync = None
                        _last_custom_payload = None
                        if ddp is not None:
                            ddp.ip_address = DDPController._clean_ip(found)

        except Exception as e:
            logging.warning(f"Watchdog error: {e}")

        stop_event.wait(3.0)


def start_control_thread():
    global control_thread
    if control_thread is None or not control_thread.is_alive():
        stop_event.clear()
        control_thread = threading.Thread(target=control_loop, daemon=True)
        control_thread.start()


# ============================================================================
# FLASK ROUTES
# ============================================================================

@app.route("/")
def index():
    return render_template("home.html", active="home")


@app.route("/custom")
def custom_page():
    return render_template("custom.html", active="custom")


@app.route("/sound")
def sound_page():
    return render_template("sound.html", active="sound")

@app.route("/settings")
def settings_page():
    return render_template("settings.html", active="settings")


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    global config, _last_custom_payload, _last_power_sync
    global music_renderer, screen_capture, audio_capture

    if request.method == "POST":
        data = request.json or {}
        old_mode = config.get("mode")
        old_power = config.get("power_on")

        # Drop caches that depend on changed settings
        if any(k in data for k in ("custom_color", "custom_effect", "custom_brightness",
                                   "custom_effect_speed", "custom_effect_intensity",
                                   "custom_palette", "custom_c1", "custom_c2",
                                   "custom_c3")):
            _last_custom_payload = None
        if any(k in data for k in ("music_renderer", "music_color_palette",
                                   "music_color_from", "music_color_to",
                                   "led_count")):
            music_renderer = None
        if any(k in data for k in ("screen_mode", "screen_monitor", "screen_fps", "led_count")):
            if screen_capture is not None:
                try:
                    screen_capture.stop()
                except Exception:
                    pass
                screen_capture = None
        if "esp32_ip" in data and data["esp32_ip"] != config.get("esp32_ip"):
            _last_power_sync = None
            _last_custom_payload = None
        if "music_device_id" in data and data["music_device_id"] != config.get("music_device_id"):
            if audio_capture is not None:
                try:
                    audio_capture.stop()
                except Exception:
                    pass
                audio_capture = None

        config.update(data)

        if "power_on" in data and data["power_on"] != old_power:
            _last_power_sync = None
        if data.get("mode") and data.get("mode") != old_mode:
            # Worker teardown happens on the control thread itself, which
            # avoids racing a half-rendered frame.
            _last_custom_payload = None

        save_config()
        return jsonify({"success": True, "config": config})

    return jsonify(config)


@app.route("/api/ledfx", methods=["GET", "POST"])
def api_ledfx():
    if request.method == "POST":
        value = (request.json or {}).get("enabled")
        if not isinstance(value, bool):
            return jsonify(success=False, error="Choose On or Off."), 400
        if value and not ledfx_bridge.status()["installed"]:
            return jsonify(success=False, error="LedFx needs setup. See docs/LEDFX.md."), 409
        config["ledfx_enabled"] = value
        config["ledfx_panel_host"] = ""
        if value:
            config["mode"] = "music"
            config["power_on"] = True
        save_config()
    return jsonify(success=True, enabled=bool(config.get("ledfx_enabled")), **ledfx_lighting_status())


def stop_panel_owner():
    if ledfx_panel.host == ledfx_bridge.url and (ledfx_bridge.active or config.get("ledfx_panel_managed")):
        ledfx_bridge.disable()
        ledfx_panel.forget()
    else:
        ledfx_panel.release()


def ledfx_lighting_status():
    if ledfx_panel.host:
        external = ledfx_panel.host != ledfx_bridge.url
        audio_error = None if external else ledfx_bridge.audio_error
        return dict(ledfx_bridge.status(), active=True, url=ledfx_panel.host,
                    error=ledfx_panel.error or audio_error, external=external)
    return ledfx_bridge.status()


@app.route("/ledfx")
def ledfx_page():
    return render_template("ledfx.html", active="ledfx")


@app.route("/api/ledfx-panel/proxy", methods=["POST"])
def api_ledfx_panel_proxy():
    data = request.get_json(silent=True) or {}
    origin = request.headers.get("Origin")
    if origin and urlsplit(origin).netloc != request.host:
        return jsonify(error="Open this panel from the local controller website."), 403
    try:
        host = local_host(data.get("host"))
        method, path = str(data.get("method", "GET")).upper(), str(data.get("path", ""))
        body = data.get("data")
        lighting_write = method != "GET" and (path.startswith("/api/virtuals") or
            (path == "/api/config" and isinstance(body,dict) and "global_brightness" in body) or
            (path == "/api/scenes" and method == "PUT" and (body or {}).get("action") in ("activate","deactivate")))
        if lighting_write and (ledfx_panel.host != host or loop_state.get("owner") != "ledfx"):
            raise PanelError("Choose Take control of lights before changing LedFx lighting.",409)
        if lighting_write and ledfx_volume_handoff.host == host:
            raise PanelError("The volume lights are finishing. Try that LedFx change again in a moment.",409)
        if method == "DELETE" and path == "/api/scenes":
            ledfx_panel.backup_scene(host, (body or {}).get("id"))
        if host == ledfx_bridge.url and ledfx_bridge.active and path == "/api/audio/devices":
            with ledfx_bridge.lock:
                if method == "PUT":
                    follow_windows = (body or {}).get("audio_device") == "windows-default"
                    if follow_windows:
                        ledfx_bridge.select_windows_audio(windows_audio.default_output_name())
                        result = {"status": "success"}
                    else:
                        result = ledfx_panel.call(host, method, path, body)
                    config["ledfx_follow_windows_audio"] = follow_windows
                    ledfx_bridge.audio_error = None
                    save_config()
                    return jsonify(result)
                if method == "GET":
                    result = ledfx_panel.call(host, method, path)
                    result["controller_follow_windows"] = config.get("ledfx_follow_windows_audio", True)
                    result["controller_audio_error"] = ledfx_bridge.audio_error
                    return jsonify(result)
        result = ledfx_panel.call(host, method, path, body)
        return jsonify(result)
    except PanelError as exc:
        return jsonify(error=str(exc)), exc.status
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    except (RuntimeError, requests.RequestException) as exc:
        return jsonify(error=str(exc)), 502


@app.route("/api/ledfx-panel/claim", methods=["POST"])
def api_ledfx_panel_claim():
    origin = request.headers.get("Origin")
    if origin and urlsplit(origin).netloc != request.host:
        return jsonify(error="Open the local controller website first."), 403
    try:
        host = local_host((request.get_json(silent=True) or {}).get("host"))
        ledfx_panel.call(host,"GET","/api/info")
        managed=host==ledfx_bridge.url and ledfx_bridge.active
        config.update(ledfx_enabled=True,ledfx_panel_host=host,ledfx_panel_managed=managed,mode="music",power_on=True)
        save_config()
        deadline = time.monotonic()+8
        while time.monotonic() < deadline:
            if ledfx_panel.host == host and loop_state.get("ledfx_host") == host and loop_state.get("owner") == "ledfx":
                return jsonify(success=True,host=host)
            time.sleep(.04)
        raise PanelError("Lighting handoff is still pending. Try the control again.",409)
    except PanelError as exc:
        return jsonify(error=str(exc)),exc.status


@app.route("/api/power", methods=["POST"])
def api_power():
    """
    Master power with a real fade.

    Off: crossfade the strip to black over half a second, then tell WLED to
    switch off so it cannot fall back to its own effect. On: pre-arm the
    realtime path with black frames so the stored WLED effect never flashes up.
    """
    global _last_power_sync, _last_custom_payload, last_colors
    global _realtime_pause_until, ddp, _custom_transition

    data = request.json or {}
    on = bool(data.get("power_on", True))
    led_count = int(config.get("led_count", 8) or 8)
    previous_mode = config.get("mode", "off")
    config["power_on"] = on

    if not on:
        stop_panel_owner()
        ledfx_bridge.disable()

    if not on:
        config["last_mode"] = previous_mode
        config["mode"] = "off"

        if previous_mode == "custom":
            # WLED's own engine owns the strip: let WLED fade it out itself.
            # transition=15 means 1.5 s, so it visibly dims instead of cutting.
            _realtime_pause_until = time.time() + 1.9
            wled_post({"on": False, "transition": 15})
        else:
            # Realtime modes: paint the fade over DDP, then switch off.
            _realtime_pause_until = time.time() + 2.2
            if _last_power_sync is not False:
                try:
                    if ddp is not None:
                        send_fade_to((0, 0, 0), 1.5, led_count)
                except Exception:
                    pass
            wled_power(False, transition=0)

        _last_power_sync = False
        last_colors[:] = [(0, 0, 0)] * led_count
    else:
        restore = config.get("last_mode") or "performance"
        if restore == "off":
            restore = "performance"
        config["mode"] = restore

        _realtime_pause_until = time.time() + 0.4
        try:
            if ddp is None:
                ddp = DDPController(config.get("esp32_ip"), led_count=led_count)
            # Put WLED into realtime mode *before* switching it on, so the
            # stored effect is never visible for a frame.
            for _ in range(3):
                ddp.send_solid(0, 0, 0)
                time.sleep(0.02)
        except Exception:
            pass
        wled_power(True, transition=0)
        _last_power_sync = True
        _last_custom_payload = None
        _custom_transition = 12
        last_colors[:] = [(0, 0, 0)] * led_count

    save_config()
    return jsonify({
        "success": True,
        "power_on": config["power_on"],
        "mode": config["mode"],
    })


@app.route("/api/stats")
def api_stats():
    """Everything the dashboard needs, in one cheap call."""
    return jsonify({
        "config": config,
        "stats": stats_cache,
        "frame_stats": frame_stats,
        "perf_test_state": perf_test_state,
        "device_online": device_online,
        "device_error": device_error,
        "device_info": device_info,
        "last_error": last_error,
        "preview_colors": last_colors,
        "audio_analysis": last_analysis,
        "loop": loop_state,
        "audio": audio_capture.status() if audio_capture is not None else None,
        "screen": screen_capture.status() if screen_capture is not None else None,
        "ddp": ddp.stats() if ddp is not None else None,
        "ledfx": ledfx_lighting_status(),
    })


@app.route("/api/sound/status")
def api_sound_status():
    """Live Core Audio endpoints, router, DSP and capture choices."""
    capture_id = request.args.get("capture_id") or None
    router_status = audio_router.status()
    if router_status.get("running"):
        analysis = {"running": True, "device_name": "VB-Cable router input",
                    "device_id": router_status.get("input"),
                    "analysis": router_analysis_status(), "error": router_status.get("error")}
    elif config.get("audio_routing_mode", "legacy") == "legacy":
        sound_monitor.touch(capture_id)
        analysis = sound_monitor.status()
    else:
        analysis = {"running": False, "analysis": SoundMonitor._empty(),
                    "error": router_status.get("error") or "Router is waiting for its saved endpoints"}
    outputs = windows_audio.list_outputs()
    detected = windows_audio.detect_roles(config.get("audio_output_roles"))
    routing_mode = config.get("audio_routing_mode", "legacy")
    source_warning = None
    default_warning = None
    vb_cable = router_status.get("vb_cable") or {}
    cable_id = (vb_cable.get("cable_render") or {}).get("id")
    default_id = outputs.get("default_id")
    default_dev = next((d for d in outputs.get("devices", []) if d["id"] == default_id), {})
    default_is_cable = bool(cable_id and default_id == cable_id)
    master_volume = config.get("audio_master_volume", 50)
    master_mute = bool(config.get("audio_master_mute", False))
    if routing_mode != "legacy":
        if cable_id and not default_is_cable and router_status.get("running"):
            default_warning = (
                f"Windows default output is '{default_dev.get('name', 'another device')}', not CABLE Input. "
                "Taskbar and keyboard volume keys control the Windows default device; switch Windows default to CABLE Input."
            )
            source_warning = default_warning
        cable = next((d for d in outputs.get("devices", []) if d["id"] == cable_id), None)
        if not router_status.get("running") and default_dev.get("volume") is not None:
            master_volume = default_dev["volume"]
            master_mute = bool(default_dev.get("mute", False))
        elif cable and cable.get("volume") is not None:
            master_volume = cable["volume"]
            master_mute = bool(cable.get("mute", False))
        elif router_status.get("running"):
            master_volume = router_status.get("master_volume", master_volume)
            master_mute = bool(router_status.get("master_mute", master_mute))
        for role, endpoint_id in config.get("audio_output_roles", {}).items():
            physical = next((d for d in outputs.get("devices", []) if d["id"] == endpoint_id), {})
            if router_status.get("outputs", {}).get(role, {}).get("running") and (
                    (physical.get("mute") and endpoint_id not in idle_output_mute.status()["muted_outputs"]) or physical.get("volume") != 100 or abs(physical.get("balance", 0)) > .1):
                source_warning = f"Windows changed the {role} endpoint level, mute or balance. Apply routing again to reserve 100% and use the app faders."
    dsp_status = ({
        "installed": True, "active": router_status.get("running", False),
        "writable": True, "setup_required": not vb_cable.get("vb_cable_installed", False),
        "backend": "In-app 48 kHz DSP", "generated_file": None,
        "supported": {"equalizer": True, "per_output_profiles": True,
                      "preamp": True, "bass_treble": True, "delay": True,
                      "mono": True, "clipping_protection": True,
                      "loudness_normalization": False, "loudness_contour": True,
                      "soft_limiter": True, "brickwall_limiter": False,
                      "movement": True, "quiet_pauses": True},
        "limitations": [], "last_error": router_status.get("error"),
    } if routing_mode != "legacy" else dict(equalizer_apo.status(), backend="Equalizer APO (legacy routing)"))
    return jsonify({
        "outputs": outputs,
        "roles": detected,
        "master_volume": master_volume,
        "master_mute": master_mute,
        "master_gain": router_status.get("master_gain", 1.0),
        "default_is_cable": default_is_cable,
        "default_device_name": default_dev.get("name"),
        "default_warning": default_warning,
        "capture_devices": list_audio_devices(),
        "dsp": dsp_status,
        "dsp_metadata": equalizer_apo.metadata(),
        "profiles": config.get("audio_dsp_profiles", {}),
        "route_controls": config.get("audio_route_controls", {}),
        "routing_mode": routing_mode,
        "router": router_status,
        "routing_warning": routing_warning or source_warning,
        "apo": equalizer_apo.status(),
        "verification": _audio_verification_status(),
        "analysis": analysis,
        "music_analysis": last_analysis,
        "capture": audio_capture.status() if audio_capture is not None else None,
        "stereo_mix_listen": windows_audio.stereo_mix_listen(),
        "pause_mute": idle_output_mute.status(),
    })


@app.route("/api/sound/routing", methods=["POST"])
def api_sound_routing():
    mode = str((request.json or {}).get("mode") or "legacy").lower()
    try:
        result = apply_audio_routing(mode)
        return jsonify({"success": True, "mode": config.get("audio_routing_mode"),
                        "router": result,
                        "stereo_mix_listen": windows_audio.stereo_mix_listen()})
    except (ValueError, AudioControlError) as exc:
        return jsonify({"success": False, "error": str(exc),
                        "mode": config.get("audio_routing_mode", "legacy"),
                        "router": audio_router.status()}), 409
    except Exception as exc:
        logging.exception("Could not change audio routing")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/sound/dual-sound", methods=["POST"])
def api_sound_dual_sound():
    """One-click, reversible Windows default switch plus router transaction."""
    global routing_warning
    enabled = bool((request.json or {}).get("enabled"))
    try:
        if not enabled:
            result = apply_audio_routing("legacy")
            previous = config.get("audio_dual_previous_defaults")
            if previous:
                active = {d["id"]: d for d in windows_audio.list_outputs().get("devices", []) if d.get("active")}
                if all(endpoint_id in active and "cable" not in active[endpoint_id]["name"].lower()
                       for endpoint_id in previous.values()):
                    windows_audio.restore_defaults(previous)
                config.pop("audio_dual_previous_defaults", None)
                save_config()
            return jsonify({"success": True, "enabled": False, "router": result})

        inventory = audio_router.devices(refresh=not audio_router.running)
        cable_id = (inventory.get("cable_render") or {}).get("id")
        if not inventory.get("vb_cable_installed") or not cable_id:
            raise AudioControlError("CABLE Input is unavailable. Connect VB-Cable, then try again.")
        roles = windows_audio.detect_roles(config.get("audio_output_roles"))
        active_ids = {d["id"] for d in windows_audio.list_outputs().get("devices", []) if d.get("active")}
        missing = [role for role in ("speaker", "amplifier") if roles.get(role) not in active_ids]
        if missing:
            ensure_playable_default()
            labels = {"speaker": "Speakers (back port)", "amplifier": "Amplifier (front port)"}
            raise AudioControlError(f"{', '.join(labels[role] for role in missing)} is not available in Windows. Reconnect or enable it, then click Turn on dual sound.")
        before = windows_audio.default_roles()
        changed = any(device_id != cable_id for device_id in before.values())
        if changed:
            config["audio_dual_pending_defaults"] = {"roles": before, "mode": config.get("audio_routing_mode", "legacy")}
            save_config()
        try:
            if changed:
                windows_audio.set_default(cable_id)
            result = apply_audio_routing("dual")
        except Exception as exc:
            if changed:
                try:
                    windows_audio.restore_defaults(before)
                except Exception as restore_exc:
                    raise AudioControlError(f"{exc} Windows default restore also failed: {restore_exc}") from exc
                config.pop("audio_safety_default_restore", None)
                config.pop("audio_dual_pending_defaults", None)
                save_config()
            raise
        if changed:
            config["audio_dual_previous_defaults"] = before
            config.pop("audio_dual_pending_defaults", None)
            save_config()
        return jsonify({"success": True, "enabled": True, "router": result})
    except Exception as exc:
        logging.exception("One-click dual sound failed")
        try:
            ensure_playable_default()
        except Exception:
            logging.exception("Could not select a playable safety output after dual sound failed")
        return jsonify({"success": False, "error": str(exc)}), 409

@app.route("/api/sound/roles", methods=["POST"])
def api_sound_roles():
    data = request.json or {}
    prior = dict(config.get("audio_output_roles", {}))
    roles = dict(prior)
    valid_ids = {d["id"] for d in windows_audio.list_outputs().get("devices", []) if d.get("active")}
    for role in ("speaker", "amplifier"):
        if role in data:
            value = data.get(role)
            if value is not None and value not in valid_ids:
                return jsonify({"success": False, "error": f"Unknown {role} output"}), 400
            roles[role] = value
    if roles.get("speaker") == roles.get("amplifier") and roles.get("speaker"):
        return jsonify({"success": False, "error": "Select two distinct physical outputs"}), 400
    config["audio_output_roles"] = roles
    if config.get("audio_routing_mode") != "legacy" and audio_router.status().get("running"):
        try:
            apply_audio_routing(config["audio_routing_mode"])
        except Exception as exc:
            config["audio_output_roles"] = prior
            return jsonify({"success": False, "error": str(exc)}), 409
    save_config()
    return jsonify({"success": True, "roles": roles})


@app.route("/api/sound/device", methods=["POST"])
def api_sound_device():
    """Apply a physical endpoint operation or a router-domain control."""
    data = request.json or {}
    device_id = data.get("device_id")
    action = data.get("action")
    routing_mode = config.get("audio_routing_mode", "legacy")
    try:
        valid_ids = {d["id"] for d in windows_audio.list_outputs().get("devices", [])}
        if routing_mode != "legacy":
            valid_ids.update(v for v in config.get("audio_output_roles", {}).values() if v)
        if action not in ("volume", "mute", "gain_trim", "balance", "default"):
            return jsonify({"success": False, "error": "Unknown audio action"}), 400
        if device_id not in valid_ids:
            return jsonify({"success": False, "error": "Unknown output endpoint ID"}), 400
        if routing_mode != "legacy" and action in ("volume", "mute", "gain_trim", "balance"):
            controls = config.setdefault("audio_route_controls", {})
            control = dict(default_route_control())
            control.update(controls.get(device_id, {}))
            if action == "volume":
                control["volume"] = max(0.0, min(100.0, float(data.get("value", 100))))
            elif action == "mute":
                control["mute"] = bool(data.get("value"))
            elif action == "balance":
                control["balance"] = max(-100.0, min(100.0, float(data.get("value", 0))))
            else:
                control["gain_trim_db"] = max(-18.0, min(18.0, float(data.get("value", 0))))
            controls[device_id] = control
            audio_router.update(config.get("audio_dsp_profiles", {}), controls,
                                config.get("audio_output_roles", {}))
            save_config()
            return jsonify({"success": True, "control": control, "router": audio_router.status()})
        if action == "volume":
            result = windows_audio.set_volume(device_id, data.get("value"))
        elif action == "mute":
            result = windows_audio.set_mute(device_id, data.get("value"))
        elif action == "balance":
            result = windows_audio.set_balance(device_id, data.get("value"))
        elif action == "default":
            result = windows_audio.set_default(device_id)
            config.pop("audio_safety_default_restore", None)
            global audio_capture
            if audio_capture is not None:
                try:
                    audio_capture.stop()
                except Exception:
                    pass
                audio_capture = None
        else:
            return jsonify({"success": False, "error": "Unknown audio action"}), 400
        # Legacy endpoint controls are persisted too; direct mode uses its
        # separate digital controls and does not overwrite these snapshots.
        if action != "default":
            config.setdefault("audio_legacy_controls", {})[device_id] = {
                "id": device_id, "volume": result.get("volume"), "mute": result.get("mute"),
                "balance": result.get("balance", 0)}
        save_config()
        return jsonify({"success": True, "device": result})
    except AudioControlError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    except Exception as exc:
        logging.exception("Core Audio operation failed")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/sound/master", methods=["POST"])
def api_sound_master():
    data = request.json or {}
    has_value = "value" in data and data.get("value") is not None
    has_mute = "mute" in data and data.get("mute") is not None
    value = max(0.0, min(100.0, float(data.get("value", config.get("audio_master_volume", 50)))))
    muted = bool(data.get("mute")) if has_mute else bool(config.get("audio_master_mute", False))
    try:
        if config.get("audio_routing_mode") != "legacy" and audio_router.status().get("running"):
            cable_id = ((audio_router.devices().get("cable_render") or {}).get("id"))
            gain = None
            if cable_id:
                if has_mute:
                    windows_audio.set_mute(cable_id, muted, event_context=APP_VOLUME_CONTEXT)
                if has_value:
                    windows_audio.set_volume(cable_id, value, event_context=APP_VOLUME_CONTEXT)
                try:
                    gain_state = windows_audio.endpoint_gain_state(cable_id)
                    if isinstance(gain_state, dict) and "gain" in gain_state:
                        value = gain_state["volume"]
                        muted = gain_state["mute"]
                        gain = gain_state["gain"]
                except Exception:
                    pass
            audio_router.set_master(value, muted, gain=gain)
            config["audio_master_volume"] = value
            config["audio_master_mute"] = muted
            save_config()
            if has_value or has_mute:
                show_volume_light(value, muted)
            return jsonify({"success": True, "volume": value, "mute": muted,
                            "gain": audio_router.master_gain, "router": audio_router.status()})
        else:
            # When Dual is waiting for a missing output, the playable Windows
            # default is the master. Never write the missing endpoint or the
            # disconnected router's CABLE Input as if they were audible.
            output_state = windows_audio.list_outputs()
            default_id = output_state.get("default_id")
            if not default_id:
                raise AudioControlError("No Windows output is available. Reconnect a speaker and retry.")
            default_device = next((d for d in output_state.get("devices", []) if d["id"] == default_id), {})
            if "cable" in default_device.get("name", "").lower():
                raise AudioControlError("Dual sound is waiting for its output. Select a physical speaker as the Windows default until it reconnects.")
            if has_value:
                windows_audio.set_volume(default_id, value)
            if has_mute:
                windows_audio.set_mute(default_id, muted)
            current_master = windows_audio.get_device(default_id)
            value = current_master["volume"]
            muted = bool(current_master["mute"])
        config["audio_master_volume"] = value
        config["audio_master_mute"] = muted
        save_config()
        if has_value or has_mute:
            show_volume_light(value, muted)
        return jsonify({"success": True, "volume": value, "mute": muted,
                        "device": current_master})
    except AudioControlError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/sound/coupling-test", methods=["POST"])
def api_sound_coupling_test():
    """Move primary by 1% briefly, measure secondary, then restore."""
    roles = config.get("audio_output_roles", {})
    if not roles.get("speaker") or not roles.get("amplifier"):
        return jsonify({"success": False, "error": "Select both outputs first"}), 400
    try:
        return jsonify(windows_audio.test_volume_coupling(
            roles["speaker"], roles["amplifier"]))
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/api/sound/dsp", methods=["POST"])
def api_sound_dsp():
    """Persist a per-endpoint profile and apply it through Equalizer APO."""
    data = request.json or {}
    device_id = str(data.get("device_id") or "")
    known_ids = set(_output_names())
    if config.get("audio_routing_mode") != "legacy":
        known_ids.update(v for v in config.get("audio_output_roles", {}).values() if v)
    if not device_id or device_id not in known_ids:
        return jsonify({"success": False, "error": "No output selected"}), 400
    profiles = config.setdefault("audio_dsp_profiles", {})
    try:
        profile = clean_profile(data.get("profile"))
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    profiles[device_id] = profile
    save_config()
    routing_mode = config.get("audio_routing_mode", "legacy")
    if routing_mode != "legacy":
        audio_router.update(profiles, config.get("audio_route_controls", {}),
                            config.get("audio_output_roles", {}))
        current_router = audio_router.status()
        roles = config.get("audio_output_roles", {})
        active = bool(current_router.get("running") and any(
            endpoint == device_id and current_router.get("outputs", {}).get(role, {}).get("running")
            for role, endpoint in roles.items()))
        applied = {"installed": True, "active": active,
                   "backend": "In-app 48 kHz DSP", "applied": active,
                   "last_error": audio_router.status().get("error")}
    else:
        status = windows_audio.list_outputs()
        names = {d["id"]: d["name"] for d in status.get("devices", [])}
        applied = equalizer_apo.apply(profiles, names)
    return jsonify({
        "success": True,
        "saved": True,
        "applied": bool(applied.get("applied")),
        "profile": profile,
        "dsp": applied,
    })


@app.route("/api/sound/reset", methods=["POST"])
def api_sound_reset():
    data = request.json or {}
    device_id = str(data.get("device_id") or "")
    if not device_id:
        return jsonify({"success": False, "error": "No output selected"}), 400
    profile = equalizer_apo.reset_profile()
    config.setdefault("audio_dsp_profiles", {})[device_id] = profile
    config.setdefault("audio_route_controls", {})[device_id] = default_route_control()
    save_config()
    if config.get("audio_routing_mode") != "legacy":
        audio_router.update(config["audio_dsp_profiles"], config.get("audio_route_controls", {}),
                            config.get("audio_output_roles", {}))
        applied = {"installed": True, "active": audio_router.status().get("running", False),
                   "backend": "In-app 48 kHz DSP", "applied": audio_router.status().get("running", False)}
    else:
        names = {d["id"]: d["name"] for d in windows_audio.list_outputs().get("devices", [])}
        applied = equalizer_apo.apply(config["audio_dsp_profiles"], names)
    return jsonify({"success": True, "profile": profile, "dsp": applied})


def _audio_verification_status():
    path = BASE_DIR / "audio_verification.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"physical_measurement": "Not yet measured", "acoustic_noise": "Unverified"}


@app.route("/api/sound/apo-restore", methods=["POST"])
def api_sound_apo_restore():
    if config.get("audio_routing_mode", "legacy") != "legacy":
        return jsonify({"success": False, "error": "Select Legacy before restoring APO files to avoid double processing."}), 409
    try:
        return jsonify(equalizer_apo.restore(str((request.json or {}).get("backup", ""))))
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route("/api/sound/cable-default", methods=["POST"])
def api_sound_cable_default():
    try:
        entry = audio_router.devices().get("cable_render")
        if not entry:
            raise AudioControlError("CABLE Input was not found")
        previous = windows_audio.list_outputs().get("default_id")
        previous_roles = windows_audio.default_roles()
        result = windows_audio.set_default(entry["id"])
        if previous != entry["id"]:
            config["audio_previous_default"] = previous
            config["audio_previous_default_roles"] = previous_roles
        config.pop("audio_safety_default_restore", None)
        save_config()
        return jsonify({"success": True, "device": result, "previous_default": previous})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 409


@app.route("/api/sound/restore-default", methods=["POST"])
def api_sound_restore_default():
    previous = config.get("audio_previous_default")
    if not previous:
        return jsonify({"success": False, "error": "No previous default was saved by this controller"}), 400
    try:
        if config.get("audio_previous_default_roles"):
            windows_audio.restore_defaults(config["audio_previous_default_roles"])
        else:
            windows_audio.set_default(previous)
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 409


@app.route("/api/sound/startup", methods=["GET", "POST"])
def api_sound_startup():
    try:
        if request.method == "POST":
            result = set_startup(bool((request.json or {}).get("enabled")))
            return jsonify(dict(result, success=True))
        return jsonify(startup_status())
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 409


@app.route("/api/device")
def api_device():
    """Device details for the settings page (browser CORS would block this)."""
    return jsonify({
        "online": device_online,
        "error": device_error,
        "info": device_info,
    })


@app.route("/api/effects")
def api_effects():
    """
    WLED's effect list plus each effect's own default settings.

    The defaults matter: many WLED effects look broken (a single dot or a flat
    colour) unless their palette and custom sliders are set. The dashboard
    applies them when you pick an effect, then lets you adjust them.
    """
    ip = config.get("esp32_ip")
    names, defaults = fetch_effect_data(ip)

    if not names:
        names = ["Solid", "Blink", "Breathe", "Wipe", "Colorloop", "Rainbow",
                 "Scan", "Chase", "Fade", "Sparkle"]

    defaults = with_recommendations(names, defaults)

    return jsonify({
        "effects": names,
        "defaults": {str(k): v for k, v in defaults.items()},
        "current_effect": config.get("custom_effect", 0),
        "palette": config.get("custom_palette", 0),
        "speed": config.get("custom_effect_speed", 128),
        "intensity": config.get("custom_effect_intensity", 128),
        "c1": config.get("custom_c1", 128),
        "c2": config.get("custom_c2", 128),
        "c3": config.get("custom_c3", 16),
    })


@app.route("/api/palettes")
def api_palettes():
    """
    Every WLED palette the device knows, with a ready-to-use CSS gradient so
    the dashboard can show the same colour bars the WLED UI does.
    """
    host = config.get("esp32_ip")
    color_from = config.get("music_color_from", [0, 120, 255])
    color_to = config.get("music_color_to", [255, 40, 80])

    entries = wled_palettes.fetch_palettes(host)
    items = []
    for entry in entries:
        items.append({
            "index": entry["index"],
            "name": entry["name"],
            "gradient": wled_palettes.css_gradient(entry, color_from, color_to),
            "dynamic": not bool(entry.get("stops")),
            "value": f"wled:{entry['index']}",
        })

    names = [entry["name"] for entry in entries]
    return jsonify({
        "palettes": names or ["Default"],
        "items": items,
    })


@app.route("/api/autodetect")
def api_autodetect():
    """Find the device on the network and store its address."""
    host, error = resolve_wled_host()
    if host:
        config["esp32_ip"] = host
        save_config()
        return jsonify({"success": True, "ip": host})
    return jsonify({"success": False, "message": error})


@app.route("/api/preview")
def api_preview():
    return jsonify({"colors": last_colors})


@app.route("/api/ready")
def api_ready():
    """
    Used by the desktop launcher: has the control loop pushed its first frame?
    `output_on` means the strip is actually being driven right now.
    """
    return jsonify({
        "ready": bool(loop_state.get("ticks")),
        "mode": loop_state.get("mode"),
        "output_on": (config.get("power_on", True)
                      and config.get("mode", "off") != "off"),
        "device_online": device_online,
    })


@app.route("/api/last-page", methods=["GET", "POST"])
def api_last_page():
    """Remember which page the dashboard was on, so the URL can be restored."""
    if request.method == "POST":
        page = (request.json or {}).get("page")
        if page in ("home", "custom", "sound", "settings"):
            config["last_page"] = page
            save_config()
    return jsonify({"page": config.get("last_page", "home")})


@app.route("/api/test")
def api_test():
    """
    Connection test: flashes the strip red three times and reports the firmware.

    The control loop is paused while this runs, otherwise its next frame would
    overwrite the flash within milliseconds (this is why the old test button
    looked broken in realtime modes).
    """
    global _realtime_pause_until, _last_power_sync, _last_custom_payload, last_error

    ip = config.get("esp32_ip")
    ok, info, err = fetch_device_info(ip, timeout=2.0)
    if not ok:
        return jsonify({"success": False, "message": f"Device unreachable: {err}"})

    was_on = bool(config.get("power_on", True)) and config.get("mode", "off") != "off"
    _realtime_pause_until = time.time() + 5.0

    try:
        for _ in range(3):
            wled_post({"on": True, "bri": 255, "transition": 0,
                       "seg": [{"col": [[255, 0, 0], [0, 0, 0], [0, 0, 0]],
                                "fx": 0, "sx": 128}]})
            time.sleep(0.30)
            # Black, but keep bri high: DDP frames ignore colour but not brightness
            wled_post({"on": True, "bri": 255, "transition": 0,
                       "seg": [{"col": [[0, 0, 0], [0, 0, 0], [0, 0, 0]],
                                "fx": 0, "sx": 128}]})
            time.sleep(0.22)
    except Exception as e:
        last_error = str(e)
    finally:
        _realtime_pause_until = 0.0
        _last_power_sync = None
        _last_custom_payload = None
        if was_on:
            wled_post({"on": True, "bri": 255, "transition": 0})
        else:
            wled_power(False)

    name = info.get("name") or "WLED"
    ver = info.get("ver") or "?"
    leds = (info.get("leds") or {}).get("count")
    return jsonify({
        "success": True,
        "message": f"Connected to {name} · firmware {ver} · {leds} LEDs",
        "info": {"name": name, "version": ver, "leds": leds},
    })


# ============================================================================
# STARTUP
# ============================================================================

def apply_launch_options():
    """
    The desktop shortcut sets LED_AUTOSTART=1, which means "I clicked the icon
    and I want light now": start in the last used mode instead of waiting for
    a button press. Starting the app by hand leaves the previous state alone.
    """
    if os.environ.get("LED_AUTOSTART") != "1":
        return

    if config.get("power_on") and config.get("mode") not in (None, "", "off"):
        return  # already running a mode

    mode = config.get("last_mode") or "performance"
    if mode == "off":
        mode = "performance"
    config["mode"] = mode
    config["power_on"] = True
    save_config()
    logging.info(f"Autostart: lighting the strip in '{mode}' mode")


def _shutdown():
    """Hand the strip back to WLED when the controller exits."""
    try:
        stop_event.set()
        if off_volume_sender is not None:
            off_volume_sender.release()
            off_volume_sender.close()
            if not config.get("power_on") or config.get("mode") == "off":
                wled_power(False)
        try:
            ledfx_volume_handoff.restore()
            stop_panel_owner()
        except Exception:
            logging.exception("Could not release external LedFx lighting")
        ledfx_bridge.disable()
        idle_output_mute.stop()
        if ddp is not None:
            ddp.release()
        sound_monitor.stop()
        master_volume_monitor.stop()
        audio_router.stop()
        if owns_audio_session:
            errors = routing_recovery.restore()
            if errors:
                logging.error("Audio shutdown recovery: %s", errors)
            state = windows_audio.list_outputs()
            default = next((d for d in state.get("devices", []) if d.get("is_default")), {})
            speaker = config.get("audio_output_roles", {}).get("speaker")
            if speaker and "cable" in default.get("name", "").lower():
                # The direct source becomes silent when this process exits.
                # Record ownership, then leave a playable physical endpoint.
                config["audio_safety_default_restore"] = {"original_id": default["id"], "fallback_id": speaker,
                                                          "default_roles": windows_audio.default_roles()}
                save_config()
                windows_audio.set_default(speaker)
    except Exception:
        pass


atexit.register(_shutdown)


if __name__ == "__main__":
    if not acquire_single_instance():
        logging.error("Another controller is already running — exiting. "
                      "Open http://localhost:5000")
        print("\nESP 32 RGB Controller is already running.")
        print(f"Dashboard: http://localhost:5000\n")
        sys.exit(0)

    if another_controller_answering():
        logging.error("Port 5000 is already served by another controller — exiting.")
        print("\nAnother controller is already serving port 5000.")
        print(f"Dashboard: http://localhost:5000\n")
        sys.exit(0)

    load_config()
    apply_launch_options()
    # Complete a crash-interrupted transaction before creating a new session.
    recovery_errors = routing_recovery.restore()
    pending_defaults = config.get("audio_dual_pending_defaults")
    if pending_defaults:
        try:
            windows_audio.restore_defaults(pending_defaults["roles"])
            config["audio_routing_mode"] = pending_defaults.get("mode", "legacy")
            config.pop("audio_dual_pending_defaults", None)
            save_config()
        except Exception as exc:
            recovery_errors.append(f"Windows default restore: {exc}")
    if recovery_errors:
        routing_warning = "Previous audio recovery needs attention: " + "; ".join(recovery_errors)
        logging.error(routing_warning)
    if config.get("audio_routing_mode") != "legacy":
        try:
            apply_audio_routing(config["audio_routing_mode"])
        except Exception as exc:
            audio_router.error = str(exc)
            logging.warning("Direct audio routing is waiting for setup: %s", exc)
            try:
                recover_audio_safety(str(exc))
            except Exception:
                logging.exception("Could not establish a playable safety output")
    # Windows keeps endpoint levels across launches. Replaying saved Legacy
    # slider values here would lower a volume changed after the app last ran.
    start_control_thread()
    threading.Thread(target=router_watchdog, daemon=True, name="audio-router-watchdog").start()
    threading.Thread(target=stats_sampler, daemon=True).start()
    threading.Thread(target=device_watchdog, daemon=True).start()

    print("\n" + "=" * 70)
    print("  ESP 32 RGB Controller")
    print("=" * 70)
    print(f"\n  Dashboard: http://localhost:5000")
    print(f"  Device:    {config.get('esp32_ip')}")
    print(f"  LEDs:      {config.get('led_count')}")
    print("=" * 70 + "\n")

    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
