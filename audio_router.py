"""VB-Cable based dual-output audio router with in-process DSP.

The router captures CABLE Output at 48 kHz float32 and feeds independent
WASAPI streams for the rear speakers and front amplifier.  It never captures
one of its own physical outputs, which prevents a software feedback loop.
"""

from __future__ import annotations

import logging
import math
import os
import ctypes
import threading
import time
from collections import deque
from typing import Any, Dict, Optional

import numpy as np

from audio_dsp import EQ_FREQUENCIES, clean_profile
from windows_audio import _com_scope, scalar_to_master_gain

try:
    import sounddevice as sd
    from scipy.signal import sosfilt, sosfreqz
    ROUTER_AVAILABLE = True
    ROUTER_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover
    sd = None
    sosfilt = None
    ROUTER_AVAILABLE = False
    ROUTER_IMPORT_ERROR = str(exc)

SAMPLE_RATE = 48000
CHANNELS = 2
BLOCK_SIZE = 480
STREAM_LATENCY = 0.04  # 40 ms WASAPI buffer: keeps startup drain smaller than TARGET_BUFFER_FRAMES
TARGET_BUFFER_FRAMES = 5760  # 120 ms scheduling reserve; avoids observed starvation pops
MAX_BUFFER_FRAMES = 9600


def _clamp(value: Any, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return low


def default_route_control() -> dict:
    return {"volume": 100.0, "mute": False, "gain_trim_db": 0.0, "balance": 0.0}


def stream_error(exc: Exception, stage: str, device: str) -> dict:
    """Keep PortAudio's host tuple (API, HRESULT, message), never mask it."""
    args = list(getattr(exc, "args", ()))
    host = next((a for a in args if isinstance(a, (tuple, list)) and len(a) >= 3), None)
    code = host[1] if host else getattr(exc, "hresult", getattr(exc, "winerror", None))
    hexadecimal = f"0x{int(code) & 0xffffffff:08X}" if isinstance(code, int) else None
    text = str(exc)
    fix = "Retry routing; check the selected endpoint is connected and enabled."
    if "contiguous" in text:
        fix = "The DSP supplied a non-interleaved buffer. Update/restart this controller; Windows settings are not the cause."
    elif hexadecimal == "0x8889000A" or "unavailable" in text.lower():
        fix = "Close exclusive audio apps; in this output's Advanced properties disable exclusive control, then retry."
    elif hexadecimal == "0x88890008" or "sample rate" in text.lower() or "format" in text.lower():
        fix = "Use shared mode with conversion; set CABLE and both outputs to stereo 48000 Hz in Windows Advanced sound properties."
    elif hexadecimal == "0x88890004":
        fix = "Windows invalidated the endpoint. Reconnect it; the router will re-enumerate its saved endpoint ID."
    elif hexadecimal in ("0x800401F0", "0x80010106"):
        fix = "COM apartment initialization failed. Restart the controller and include this code in the report."
    return {"stage": stage, "device": device, "type": type(exc).__name__,
            "message": text, "portaudio_code": args[1] if len(args) > 1 and isinstance(args[1], int) else None,
            "host_error": host, "hresult": hexadecimal, "suggested_fix": fix,
            "retryable": "contiguous" not in text and not isinstance(exc, (ValueError, TypeError))}


def wasapi_endpoint_id(index: int) -> str:
    """Resolve PortAudio's WASAPI index to its actual IMMDevice endpoint ID.

    The IMMDevice pointer is borrowed from PortAudio. Only the GetId string
    is ours to free. Do not Release PortAudio's device reference.
    """
    if os.name != "nt":
        return ""
    dll = ctypes.CDLL(sd._libname)
    get_device = dll.PaWasapi_GetIMMDevice
    get_device.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    get_device.restype = ctypes.c_int
    pointer = ctypes.c_void_p()
    if get_device(index, ctypes.byref(pointer)) < 0 or not pointer.value:
        raise RuntimeError(f"Cannot resolve WASAPI endpoint ID for index {index}")
    vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    get_id = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vtable[5])
    value = ctypes.c_void_p()
    hr = get_id(pointer, ctypes.byref(value))
    if hr < 0:
        raise OSError(hr, "IMMDevice.GetId failed")
    try:
        return ctypes.wstring_at(value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(value)


def bluetooth_profile() -> dict:
    profile = clean_profile({
        "enabled": True,
        "preset": "bluetooth",
        "bands": [3.5, 4.0, 3.0, 1.5, 0.0, -0.5, 0.0, 1.0, 1.5, 1.0],
        "preamp": -1.0,
        "bass_boost": 1.5,
        "treble": 0.5,
        "clipping_protection": True,
        "loudness_normalization": True,
        "limiter": True,
    })
    profile["preset"] = "bluetooth"
    return profile


def _biquad(kind: str, frequency: float, gain_db: float, q: float = 1.0,
            sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Return one RBJ audio-EQ-cookbook biquad as an SOS row."""
    f = min(float(frequency), sample_rate * 0.48)
    a = 10.0 ** (float(gain_db) / 40.0)
    w0 = 2.0 * math.pi * f / sample_rate
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2.0 * max(0.1, q))
    if kind == "peak":
        b0, b1, b2 = 1 + alpha * a, -2 * cw, 1 - alpha * a
        a0, a1, a2 = 1 + alpha / a, -2 * cw, 1 - alpha / a
    else:
        root = math.sqrt(a)
        alpha = sw / math.sqrt(2.0)
        two = 2.0 * root * alpha
        if kind == "low_shelf":
            b0 = a * ((a + 1) - (a - 1) * cw + two)
            b1 = 2 * a * ((a - 1) - (a + 1) * cw)
            b2 = a * ((a + 1) - (a - 1) * cw - two)
            a0 = (a + 1) + (a - 1) * cw + two
            a1 = -2 * ((a - 1) + (a + 1) * cw)
            a2 = (a + 1) + (a - 1) * cw - two
        elif kind == "high_shelf":
            b0 = a * ((a + 1) + (a - 1) * cw + two)
            b1 = -2 * a * ((a - 1) + (a + 1) * cw)
            b2 = a * ((a + 1) + (a - 1) * cw - two)
            a0 = (a + 1) - (a - 1) * cw + two
            a1 = 2 * ((a - 1) - (a + 1) * cw)
            a2 = (a + 1) - (a - 1) * cw - two
        else:
            raise ValueError(f"Unknown biquad type: {kind}")
    return np.asarray([b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0], dtype=np.float64)


class OutputDSP:
    """Stateful per-output EQ, gain, delay, loudness curve and soft limiter."""

    def __init__(self, profile: Optional[dict] = None, control: Optional[dict] = None):
        self.profile: dict = {}
        self.control: dict = {}
        self.sos = np.empty((0, 6), dtype=np.float64)
        self.zi = np.empty((0, CHANNELS, 2), dtype=np.float64)
        self.delay = np.zeros((1, CHANNELS), dtype=np.float32)
        self.delay_pos = 0
        self.current_gains = None
        self.movement_phase = 0.0
        self.update(profile or {}, control or {})

    def update(self, profile: dict, control: dict):
        self.profile = clean_profile(profile)
        # Preserve the direct-router preset label, which clean_profile maps to custom.
        if str(profile.get("preset", "")).lower() == "bluetooth":
            self.profile["preset"] = "bluetooth"
        self.control = default_route_control()
        self.control.update(control or {})
        sections = []
        if self.profile.get("enabled"):
            for frequency, gain in zip(EQ_FREQUENCIES, self.profile["bands"]):
                if abs(float(gain)) >= 0.05:
                    sections.append(_biquad("peak", frequency, gain, q=1.15))
            bass = float(self.profile.get("bass_boost", 0))
            treble = float(self.profile.get("treble", 0))
            if self.profile.get("loudness_normalization"):
                # Static low-volume contour. Dynamic gain remains bounded and
                # deterministic; the soft limiter catches inter-sample peaks.
                bass += 3.0
                treble += 1.5
            if abs(bass) >= 0.05:
                sections.append(_biquad("low_shelf", 120, bass, q=0.707))
            if abs(treble) >= 0.05:
                sections.append(_biquad("high_shelf", 6000, treble, q=0.707))
        self.sos = np.vstack(sections) if sections else np.empty((0, 6), dtype=np.float64)
        self.zi = np.zeros((len(self.sos), CHANNELS, 2), dtype=np.float64)
        delay_frames = int(round(_clamp(self.profile.get("delay_ms", 0), 0, 500) * SAMPLE_RATE / 1000))
        self.delay = np.zeros((max(1, delay_frames), CHANNELS), dtype=np.float32)
        self.delay_pos = 0
        self.headroom_db = 0.0
        self.filter_peak_db = 0.0
        if self.profile["enabled"] and self.profile["clipping_protection"]:
            maximum = 0.0
            if len(self.sos):
                _, response = sosfreqz(self.sos, worN=4096, fs=SAMPLE_RATE)
                maximum = max(0.0, float(20 * np.log10(max(1.0, np.max(np.abs(response))))))
            self.headroom_db = max(0.0, maximum + float(self.profile["preamp"]) + _clamp(self.control.get("gain_trim_db", 0), -18, 18))
            self.filter_peak_db = maximum

    def process(self, block: np.ndarray) -> np.ndarray:
        # scipy's axis=0 SOS result can be Fortran contiguous. PortAudio.write
        # requires C interleaving. Own the input too: gains must never modify
        # the capture block seen by the other output or the lighting analyzer.
        x = np.array(block, dtype=np.float32, copy=True, order="C")
        if x.ndim == 1:
            x = np.column_stack((x, x))
        elif x.shape[1] == 1:
            x = np.repeat(x, 2, axis=1)
        else:
            x = x[:, :2]
        if self.profile.get("enabled") and self.profile.get("mono"):
            mono = x.mean(axis=1, keepdims=True)
            x = np.repeat(mono, 2, axis=1)
        if len(self.sos):
            # scipy expects zi as (sections, 2, channels) for axis 0.
            zi = np.transpose(self.zi, (0, 2, 1))
            x, zf = sosfilt(self.sos, x, axis=0, zi=zi)
            self.zi = np.transpose(zf, (0, 2, 1))
            # Prevent IEEE-754 subnormals during prolonged silence from slowing the audio thread.
            if float(np.max(np.abs(self.zi))) < 1e-20:
                self.zi.fill(0.0)
            x = x.astype(np.float32, copy=False)
        preamp = float(self.profile.get("preamp", 0)) if self.profile.get("enabled") else 0.0
        trim = _clamp(self.control.get("gain_trim_db", 0), -18, 18)
        self.headroom_db = (max(0.0, self.filter_peak_db + preamp + trim)
                            if self.profile["enabled"] and self.profile["clipping_protection"] else 0.0)
        volume = _clamp(self.control.get("volume", 100), 0, 100) / 100.0
        gain = (10.0 ** ((preamp + trim - self.headroom_db) / 20.0)) * volume
        if self.control.get("mute"):
            gain = 0.0
        balance = _clamp(self.control.get("balance", 0), -100, 100) / 100
        target = np.asarray([gain * (1-max(0, balance)), gain * (1-max(0, -balance))], dtype=np.float32)
        if self.current_gains is None:
            self.current_gains = target
        count = min(len(x), 960)
        x[:count] *= np.linspace(self.current_gains, target, count, dtype=np.float32)
        x[count:] *= target
        self.current_gains = target
        if self.profile.get("enabled") and len(self.delay) > 1:
            out = np.empty_like(x)
            for i in range(len(x)):
                out[i] = self.delay[self.delay_pos]
                self.delay[self.delay_pos] = x[i]
                self.delay_pos = (self.delay_pos + 1) % len(self.delay)
            x = out
        if self.profile.get("enabled") and self.profile.get("movement"):
            phase = self.movement_phase + np.arange(len(x)) * (2 * math.pi * self.profile["movement_speed"] / SAMPLE_RATE)
            pan = np.sin(phase) * self.profile["movement_depth"]
            # Preserve stereo content and never boost either channel. At the
            # centre both channels are unity; the opposite side fades away.
            x *= np.column_stack((1-np.maximum(pan, 0), 1+np.minimum(pan, 0)))
            self.movement_phase = float((phase[-1] + 2*math.pi*self.profile["movement_speed"]/SAMPLE_RATE) % (2*math.pi)) if len(x) else self.movement_phase
        if self.profile.get("enabled") and self.profile.get("limiter"):
            # Unity below -0.9 dBFS, smooth bounded knee above it. No hidden
            # low-level gain and no claim of a look-ahead brickwall limiter.
            magnitude = np.abs(x)
            x = np.sign(x) * np.where(magnitude <= .9, magnitude,
                                      .9 + .1 * np.tanh((magnitude - .9) / .1))
        if not np.isfinite(x).all():
            x = np.nan_to_num(x, nan=0.0, posinf=1.0, neginf=-1.0)
            self.zi.fill(0.0)
        return np.ascontiguousarray(np.clip(x, -1.0, 1.0), dtype=np.float32)


class QuietPauseGuard:
    """Fade residual below -90 dBFS to digital zero after a 750 ms hold.

    Runs after both DSP paths and the delay/transition so queued samples and
    filter tails can finish. It cannot remove analogue hiss after the DAC.
    """
    def __init__(self):
        self.quiet_frames = 0
        self.gain = 1.0
        self.closed_blocks = 0

    def process(self, block, enabled=True):
        quiet = float(np.max(np.abs(block))) < 10**(-90/20)
        self.quiet_frames = self.quiet_frames + len(block) if quiet else 0
        target = 0.0 if enabled and self.quiet_frames >= int(.75*SAMPLE_RATE) else 1.0
        count = min(len(block), int((.02 if target == 0 else .002)*SAMPLE_RATE))
        gains = np.full(len(block), target, dtype=np.float32)
        gains[:count] = np.linspace(self.gain, target, count, dtype=np.float32)
        self.gain = target
        if target == 0:
            self.closed_blocks += 1
        return np.ascontiguousarray(block * gains[:, None], dtype=np.float32)


class AudioRing:
    def __init__(self):
        self._chunks = deque()
        self.frames = 0
        self.lock = threading.Lock()
        self.primed = False
        self.underruns = 0
        self.overruns = 0
        self._frac = 0.0
        self._fade_in_left = 0
        self._last_output = np.zeros(CHANNELS, dtype=np.float32)

    def reset(self):
        with self.lock:
            self._chunks.clear()
            self.frames = 0
            self.primed = False
            self._frac = 0.0
            self._fade_in_left = 120
            self._last_output.fill(0.0)

    def push(self, block: np.ndarray):
        data = np.asarray(block, dtype=np.float32).copy()
        with self.lock:
            self._chunks.append(data)
            self.frames += len(data)
            while self.frames > MAX_BUFFER_FRAMES and self._chunks:
                self.overruns += 1
                old = self._chunks.popleft()
                self.frames -= len(old)

    def _consume_and_peek(self, advance: int, need_total: int) -> np.ndarray:
        """Consume `advance` frames and peek any extra lookahead without popping."""
        pieces = []
        left = advance
        while left and self._chunks:
            chunk = self._chunks[0]
            take = min(left, len(chunk))
            pieces.append(chunk[:take])
            if take == len(chunk):
                self._chunks.popleft()
            else:
                self._chunks[0] = chunk[take:]
            self.frames -= take
            left -= take
        peek_left = need_total - advance
        if peek_left > 0:
            for chunk in self._chunks:
                take = min(peek_left, len(chunk))
                pieces.append(chunk[:take])
                peek_left -= take
                if peek_left <= 0:
                    break
        return np.concatenate(pieces, axis=0)

    def read_resampled(self, output_frames: int) -> np.ndarray:
        with self.lock:
            if not self.primed:
                if self.frames < TARGET_BUFFER_FRAMES:
                    self._fade_in_left = 120
                    return np.zeros((output_frames, CHANNELS), dtype=np.float32)
                self.primed = True
            # Smooth proportional clock-drift correction with continuous phase
            # tracking and 1-sample lookahead so block boundaries never click.
            error = self.frames - TARGET_BUFFER_FRAMES
            if abs(error) <= 48 and self._frac < 1e-7:
                step = 1.0
                self._frac = 0.0
            else:
                step = 1.0 + max(-0.002, min(0.002, error / 24000.0))
            pos = self._frac + np.arange(output_frames, dtype=np.float64) * step
            next_pos = self._frac + output_frames * step
            advance = int(math.floor(next_pos))
            need_total = output_frames if (step == 1.0 and self._frac == 0.0) else max(advance, int(math.floor(pos[-1])) + 2)
            if self.frames < need_total:
                self.underruns += 1
                self.primed = False
                self._frac = 0.0
                self._fade_in_left = 120
                out = np.zeros((output_frames, CHANNELS), dtype=np.float32)
                if np.any(self._last_output):
                    n = min(64, output_frames)
                    out[:n] = self._last_output * np.linspace(1.0, 0.0, n, endpoint=False, dtype=np.float32)[:, None]
                    self._last_output.fill(0.0)
                return out
            source = self._consume_and_peek(advance, need_total)
            self._frac = 0.0 if (step == 1.0 and self._frac == 0.0) else (next_pos - advance)
            if self._frac < 1e-9:
                self._frac = 0.0
        if step == 1.0 and self._frac == 0.0 and len(source) >= output_frames and advance == output_frames:
            out = source[:output_frames]
        else:
            idx0 = np.floor(pos).astype(np.intp)
            frac = (pos - idx0)[:, None].astype(np.float32)
            out = (source[idx0] * (1.0 - frac) + source[idx0 + 1] * frac).astype(np.float32)
        if self._fade_in_left > 0:
            n = min(output_frames, self._fade_in_left)
            start_gain = 1.0 - self._fade_in_left / 120.0
            end_gain = 1.0 - (self._fade_in_left - n) / 120.0
            out[:n] *= np.linspace(start_gain, end_gain, n, endpoint=False, dtype=np.float32)[:, None]
            self._fade_in_left -= n
        if len(out):
            self._last_output = out[-1].copy()
        return out


class OutputWorker:
    def __init__(self, role: str, device_index: int, device_name: str,
                 profile: dict, control: dict, stop: threading.Event):
        self.role, self.device_index, self.device_name = role, device_index, device_name
        self.stop_event = stop
        self.ring = AudioRing()
        self.dsp = OutputDSP(profile, control)
        self.thread: Optional[threading.Thread] = None
        self.running = False
        self.error: Optional[str] = None
        self.underflows = 0
        self.frames_played = 0
        self.error_detail = None
        self.stream = None
        self.pending = None
        self.peak = self.rms = 0.0
        self.last_progress = 0.0
        self.previous_dsp = None
        self.transition_frames = 0
        self.recovering = False
        self.reopen_attempts = 0
        self.recoveries = 0
        self.pause_guard = QuietPauseGuard()

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"audio-out-{self.role}")
        self.thread.start()

    def update(self, profile: dict, control: dict):
        # Build a complete replacement off the audio thread, then swap one
        # reference. This avoids resetting filter/delay state while process()
        # is using it.
        self.pending = (clean_profile(profile), dict(control))

    def _run(self):
        try:
            with _com_scope():
                while not self.stop_event.is_set():
                    try:
                        with sd.OutputStream(device=self.device_index, samplerate=SAMPLE_RATE,
                                             channels=CHANNELS, dtype="float32", blocksize=BLOCK_SIZE,
                                             latency=STREAM_LATENCY, extra_settings=sd.WasapiSettings(exclusive=False, auto_convert=True)) as stream:
                            self.stream = stream
                            self.recovering = False
                            self.reopen_attempts = 0
                            self.error = None
                            self.error_detail = None
                            while not self.stop_event.is_set():
                                if self.pending is not None:
                                    profile, control = self.pending
                                    self.pending = None
                                    if profile == self.dsp.profile:
                                        self.dsp.control = control
                                    else:
                                        replacement = OutputDSP(profile, control)
                                        replacement.current_gains = self.dsp.current_gains
                                        replacement.movement_phase = self.dsp.movement_phase
                                        self.previous_dsp = self.dsp
                                        self.transition_frames = 960
                                        self.dsp = replacement
                                raw = self.ring.read_resampled(BLOCK_SIZE)
                                processed = self.dsp.process(raw)
                                if self.previous_dsp is not None:
                                    old = self.previous_dsp.process(raw)
                                    fade = np.clip((960 - self.transition_frames + np.arange(len(raw))) / 960, 0, 1)[:, None]
                                    processed = old * (1-fade) + processed * fade
                                    self.transition_frames -= len(raw)
                                    if self.transition_frames <= 0:
                                        self.previous_dsp = None
                                processed = self.pause_guard.process(processed, self.dsp.profile.get("quiet_pauses", True))
                                if stream.write(np.ascontiguousarray(processed, dtype=np.float32)):
                                    self.underflows += 1
                                self.frames_played += BLOCK_SIZE
                                self.last_progress = time.monotonic()
                                self.peak = float(np.max(np.abs(processed)))
                                self.rms = float(np.sqrt(np.mean(processed ** 2)))
                                self.running = True
                    except Exception as exc:
                        self.running = False
                        self.stream = None
                        if self.stop_event.is_set():
                            break
                        detail = stream_error(exc, f"{self.role} output", self.device_name)
                        if self.frames_played > 0 and detail.get("retryable") and self.reopen_attempts < 3:
                            self.reopen_attempts += 1
                            self.recoveries += 1
                            self.recovering = True
                            logging.warning("Recovering %s output stream after %s (attempt %d/3)",
                                            self.role, detail.get("hresult") or detail.get("message"), self.reopen_attempts)
                            self.ring.reset()
                            self.stop_event.wait(0.15)
                            continue
                        self.recovering = False
                        self.error_detail = detail
                        self.error = f"{self.role} ({self.device_name}): {exc}"
                        logging.exception("Output stream failed: %s", self.error_detail)
                        break
        finally:
            self.running = False
            self.recovering = False
            self.stream = None

    def status(self) -> dict:
        return {"role": self.role, "device": self.device_name, "running": self.running,
                "recovering": self.recovering, "recoveries": self.recoveries,
                "error": self.error, "underflows": self.underflows,
                "error_detail": self.error_detail, "ring_underruns": self.ring.underruns,
                "ring_overruns": self.ring.overruns, "peak": self.peak, "rms": self.rms,
                "frames_played": self.frames_played, "buffer_frames": self.ring.frames,
                "headroom_db": round(self.dsp.headroom_db, 2),
                "filter_peak_db": round(self.dsp.filter_peak_db, 2),
                "trim_percent": self.dsp.control.get("volume", 100),
                "gain_trim_db": self.dsp.control.get("gain_trim_db", 0),
                "quiet_pause_active": self.pause_guard.gain == 0,
                "quiet_pause_blocks": self.pause_guard.closed_blocks}


class DualOutputRouter:
    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.workers: Dict[str, OutputWorker] = {}
        self.running = False
        self.error: Optional[str] = None
        self.mode = "legacy"
        self.input_name: Optional[str] = None
        self.frames_captured = 0
        self.restarts = 0
        self.input_overflows = 0
        self.last_audio = np.zeros((SAMPLE_RATE, CHANNELS), dtype=np.float32)
        self.last_audio_pos = 0
        self._profiles: Dict[str, dict] = {}
        self._controls: Dict[str, dict] = {}
        self._roles: Dict[str, Optional[str]] = {}
        self.error_detail = None
        self.last_outputs = {}
        self.capture_stream = None
        self.starting = False
        self.inventory = None
        self.last_capture = 0.0
        self.master_volume = 100.0
        self.master_mute = False
        self.master_gain = 1.0
        self._current_master_gain = 1.0
        self.last_audible = time.monotonic()

    def set_master(self, volume_percent: float, mute: bool, gain: Optional[float] = None):
        volume = _clamp(volume_percent, 0.0, 100.0)
        muted = bool(mute)
        if gain is None:
            resolved = scalar_to_master_gain(volume / 100.0, muted)
        else:
            resolved = 0.0 if muted else _clamp(gain, 0.0, 1.0)
        self.master_volume = volume
        self.master_mute = muted
        self.master_gain = resolved

    @staticmethod
    def devices(refresh: bool = False) -> dict:
        result = {"available": ROUTER_AVAILABLE, "vb_cable_installed": False,
                  "capture": None, "cable_render": None, "wasapi_outputs": [],
                  "error": ROUTER_IMPORT_ERROR}
        if not ROUTER_AVAILABLE:
            return result
        try:
            # WASAPI's list is otherwise frozen at module import. Refresh only
            # with all router streams closed; do not terminate other APIs.
            if refresh and os.name == "nt":
                # The bundled PortAudio exports UpdateDeviceList but returns
                # paInternalError (-9986) on this build. Reinitialization is
                # supported and safe here because start() closed all streams.
                with _com_scope():
                    sd._terminate()
                    sd._initialize()
            devices = sd.query_devices()
            apis = sd.query_hostapis()
            for index, item in enumerate(devices):
                api = apis[item["hostapi"]]["name"]
                if "WASAPI" not in api:
                    continue
                entry = {"index": index, "name": item["name"],
                         "id": wasapi_endpoint_id(index),
                         "default_sample_rate": item["default_samplerate"],
                         "inputs": item["max_input_channels"],
                         "outputs": item["max_output_channels"]}
                name = item["name"].lower()
                if entry["inputs"] and "cable output" in name:
                    result["capture"] = entry
                if entry["outputs"] and "cable input" in name:
                    result["cable_render"] = entry
                if entry["outputs"]:
                    result["wasapi_outputs"].append(entry)
            result["vb_cable_installed"] = bool(result["capture"] and result["cable_render"])
            result["error"] = None
        except Exception as exc:
            result["available"] = False
            result["error"] = str(exc)
        return result

    @staticmethod
    def _output_index(endpoint_id: str, inventory: dict) -> Optional[int]:
        return next((x["index"] for x in inventory["wasapi_outputs"]
                     if x.get("id", "").lower() == str(endpoint_id or "").lower()), None)

    def start(self, mode: str, roles: dict, output_names: dict,
              profiles: dict, controls: dict) -> dict:
        self.stop()
        inventory = self.devices(refresh=True)
        self.inventory = inventory
        if mode not in ("dual", "amplifier"):
            self.mode = "legacy"
            self.error = None
            return self.status()
        # Keep the requested mode visible when startup is blocked so the UI can
        # explain exactly which prerequisite is missing.
        self.mode = mode
        if not inventory.get("vb_cable_installed"):
            self.error = "VB-Cable is not installed or its CABLE Input/Output devices are disabled."
            return self.status()
        selected = ["amplifier"] if mode == "amplifier" else ["speaker", "amplifier"]
        endpoints = [roles.get(role) for role in selected]
        virtual_ids = {entry.get("id") for entry in inventory["wasapi_outputs"]
                       if "cable" in entry["name"].lower()}
        if len(set(endpoints)) != len(endpoints) or any(e in virtual_ids or not e for e in endpoints):
            self.error = "Choose distinct physical endpoints; VB-Cable cannot also be a router output (feedback loop)."
            return self.status()
        built = {}
        # Old workers must never see a new session's event being cleared.
        self.stop_event = threading.Event()
        self._profiles, self._controls, self._roles = profiles, controls, roles
        for role in selected:
            endpoint_id = roles.get(role)
            index = self._output_index(endpoint_id, inventory)
            if index is None:
                self.error = f"The {role} WASAPI output is unavailable."
                return self.status()
            built[role] = OutputWorker(role, index, output_names[endpoint_id],
                                       profiles.get(endpoint_id, {}), controls.get(endpoint_id, {}),
                                       self.stop_event)
        self.workers = built
        self.last_outputs = {}
        self.input_name = inventory["capture"]["name"]
        self.error = None
        self.error_detail = None
        self.starting = True
        self.frames_captured = 0
        self.input_overflows = 0
        for worker in self.workers.values():
            worker.start()
        self.thread = threading.Thread(target=self._capture_loop,
                                       args=(inventory["capture"]["index"],),
                                       daemon=True, name="vb-cable-capture")
        self.thread.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.error or any(worker.error for worker in self.workers.values()):
                break
            if self.running and self.frames_captured >= BLOCK_SIZE * 12 and all(
                    worker.running and worker.frames_played >= BLOCK_SIZE * 12 for worker in self.workers.values()):
                self.starting = False
                return self.status()
            time.sleep(0.02)
        if self.starting:
            self.error = self.error or next((w.error for w in self.workers.values() if w.error),
                                            "Audio streams did not make progress within eight seconds.")
            self.error_detail = self.error_detail or next((w.error_detail for w in self.workers.values() if w.error_detail), None)
            self.stop()
        self.starting = False
        return self.status()

    def _capture_loop(self, device_index: int):
        try:
            with _com_scope(), sd.InputStream(device=device_index, samplerate=SAMPLE_RATE,
                                channels=CHANNELS, dtype="float32", blocksize=BLOCK_SIZE,
                                latency=STREAM_LATENCY, extra_settings=sd.WasapiSettings(exclusive=False, auto_convert=True)) as stream:
                self.capture_stream = stream
                self.running = True
                self._current_master_gain = 0.0 if self.master_mute else self.master_gain
                while not self.stop_event.is_set():
                    block, overflowed = stream.read(BLOCK_SIZE)
                    if overflowed:
                        self.input_overflows += 1
                        logging.warning("VB-Cable input overflow")
                    block = np.asarray(block, dtype=np.float32)
                    if self.master_gain > 0 and not self.master_mute and np.max(np.abs(block)) > 10**(-90/20):
                        self.last_audible = time.monotonic()
                    self.frames_captured += len(block)
                    self.last_capture = time.monotonic()
                    self._remember(block)
                    target_master = 0.0 if self.master_mute else self.master_gain
                    if self._current_master_gain == target_master == 1.0:
                        routed = block
                    elif self._current_master_gain == target_master == 0.0:
                        routed = np.zeros_like(block)
                    else:
                        ramp = np.linspace(self._current_master_gain, target_master,
                                           len(block), dtype=np.float32)[:, None]
                        routed = block * ramp
                    self._current_master_gain = target_master
                    workers = list(self.workers.values())
                    for worker in workers:
                        if not worker.error:
                            worker.ring.push(routed)
                    if workers and all(worker.error for worker in workers):
                        failed = next(w for w in workers if w.error)
                        self.error_detail = failed.error_detail
                        raise RuntimeError(failed.error)
        except Exception as exc:
            if not self.stop_event.is_set():
                self.error = str(exc)
                self.error_detail = self.error_detail or stream_error(exc, "capture", self.input_name or "CABLE Output")
                self.stop_event.set()
                logging.exception("VB-Cable capture/router failed: %s", self.error_detail)
        finally:
            self.running = False
            self.capture_stream = None

    def _remember(self, block: np.ndarray):
        n = len(block)
        if n >= len(self.last_audio):
            self.last_audio[:] = block[-len(self.last_audio):]
            self.last_audio_pos = 0
            return
        end = self.last_audio_pos + n
        if end <= len(self.last_audio):
            self.last_audio[self.last_audio_pos:end] = block
        else:
            split = len(self.last_audio) - self.last_audio_pos
            self.last_audio[self.last_audio_pos:] = block[:split]
            self.last_audio[:end-len(self.last_audio)] = block[split:]
        self.last_audio_pos = end % len(self.last_audio)

    def read(self, frames: int = 2048) -> np.ndarray:
        frames = min(max(1, int(frames)), len(self.last_audio))
        if not self.running or time.monotonic() - self.last_capture > 1:
            return np.zeros(frames, dtype=np.float32)
        end = self.last_audio_pos
        start = (end - frames) % len(self.last_audio)
        data = (self.last_audio[start:end] if start < end else
                np.concatenate((self.last_audio[start:], self.last_audio[:end]), axis=0))
        return data.mean(axis=1).copy()

    def update(self, profiles: dict, controls: dict, roles: dict):
        with self.lock:
            self._profiles, self._controls, self._roles = profiles, controls, roles
            for role, worker in self.workers.items():
                endpoint_id = roles.get(role)
                worker.update(profiles.get(endpoint_id, {}), controls.get(endpoint_id, {}))

    def stop(self):
        self.stop_event.set()
        current = threading.current_thread()
        threads = [w.thread for w in self.workers.values()] + [self.thread]
        # A disconnected blocking Read/Write may never return. Abort before
        # joining, then refuse to reuse a session with surviving workers.
        streams = [w.stream for w in self.workers.values()] + [self.capture_stream]
        for stream in streams:
            if stream is not None:
                try:
                    stream.abort()
                except Exception:
                    pass
        for worker in list(self.workers.values()):
            if worker.thread and worker.thread is not current and worker.thread.is_alive():
                worker.thread.join(timeout=1.5)
        if self.thread and self.thread is not current and self.thread.is_alive():
            self.thread.join(timeout=1.5)
        if any(t and t is not current and t.is_alive() for t in threads):
            raise RuntimeError("An audio thread did not stop; restart the app before opening new streams.")
        if self.workers:
            self.last_outputs = {key: value.status() for key, value in self.workers.items()}
        self.workers = {}
        self.thread = None
        self.running = False
        self.input_name = None

    def status(self) -> dict:
        inventory = self.inventory or self.devices()
        workers = list(self.workers.values())
        failure = next((w for w in workers if w.error), None)
        all_failed = bool(workers) and all(w.error for w in workers)
        degraded = bool(workers) and any(w.error or w.recovering for w in workers) and not all_failed
        if all_failed and failure:
            self.error, self.error_detail = failure.error, failure.error_detail
        healthy = self.running and bool(workers) and any(w.running or w.recovering for w in workers)
        if healthy and not self.starting:
            active_workers = [w for w in workers if w.running]
            healthy = (time.monotonic() - self.last_capture < 3 and
                       (not active_workers or any(time.monotonic() - w.last_progress < 3 for w in active_workers)) and
                       all(time.monotonic() - w.last_progress < 3 for w in active_workers))
            if not healthy:
                self.error = "An audio stream stopped making progress for three seconds."
        return {"available": ROUTER_AVAILABLE, "mode": self.mode,
                "running": healthy, "starting": self.starting, "degraded": degraded,
                "error": self.error,
                "error_detail": self.error_detail,
                "degraded_error": failure.error if (degraded and failure) else None,
                "sample_rate": SAMPLE_RATE, "format": "float32 stereo",
                "block_size": BLOCK_SIZE, "input": self.input_name,
                "frames_captured": self.frames_captured,
                "input_overflows": self.input_overflows,
                "restarts": self.restarts,
                "master_volume": round(self.master_volume, 1),
                "master_mute": self.master_mute,
                "master_gain": round(self.master_gain, 6),
                "vb_cable": inventory,
                "outputs": {key: value.status() for key, value in self.workers.items()} or self.last_outputs,
                "setup_steps": [
                    "Install the free VB-Cable driver from vb-audio.com/Cable, then restart Windows.",
                    "In Windows Sound settings, set CABLE Input (VB-Audio Virtual Cable) as the default output.",
                    "Open More sound settings > Recording > Stereo Mix > Properties > Listen and turn off Listen to this device.",
                    "Return here, choose Dual output router, and start routing. Windows volume & mute on CABLE Input act as Master; physical endpoint volumes are held at 100%.",
                ]}
