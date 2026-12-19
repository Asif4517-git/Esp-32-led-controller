"""On-demand WASAPI loopback monitor for the Sound Settings visualizer."""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from audio_analysis import AudioAnalyzer
from audio_capture import AudioCapture


class SoundMonitor:
    """Capture only while the Sound page is actively polling.

    This is separate from Music mode so the visualizer and meters work on the
    dedicated page without changing the current WLED lighting mode. Capture is
    automatically released a few seconds after the page closes.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._capture: Optional[AudioCapture] = None
        self._analyzer: Optional[AudioAnalyzer] = None
        self._wanted_device: Optional[str] = None
        self._open_device: Optional[str] = None
        self._keepalive_until = 0.0
        self._analysis = self._empty()
        self.last_error: Optional[str] = None

    @staticmethod
    def _empty():
        return {
            "bands": [0.0] * 8, "bass": 0.0, "mid": 0.0,
            "treble": 0.0, "vu_level": 0.0, "beat": False,
            "beat_strength": 0.0,
        }

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="sound-monitor")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._close_capture()

    def touch(self, device_id: Optional[str] = None):
        with self._lock:
            if device_id != self._wanted_device:
                self._wanted_device = device_id
            self._keepalive_until = time.time() + 3.0
        self.start()

    def select_device(self, device_id: Optional[str]):
        with self._lock:
            self._wanted_device = device_id
            self._keepalive_until = time.time() + 3.0
        self.start()

    def _close_capture(self):
        capture = self._capture
        self._capture = None
        self._open_device = None
        if capture:
            try:
                capture.stop()
            except Exception:
                pass

    def _ensure_capture(self, wanted: Optional[str]) -> bool:
        if (self._capture and self._capture.is_running
                and self._open_device == wanted):
            return True
        self._close_capture()
        capture = AudioCapture(source="system", device_id=wanted)
        if not capture.start():
            self.last_error = capture.last_error
            return False
        self._capture = capture
        self._open_device = wanted
        self._analyzer = AudioAnalyzer(num_bands=8)
        self.last_error = None
        return True

    def _run(self):
        # soundcard/WASAPI uses COM internally. Python-created threads are not
        # COM apartments until explicitly initialized.
        com_initialized = False
        try:
            import comtypes
            try:
                comtypes.CoInitializeEx(0)
                com_initialized = True
            except OSError as exc:
                # An existing, differently configured apartment remains
                # usable; only balance references acquired in this function.
                if getattr(exc, "winerror", None) != -2147417850:
                    raise
        except Exception:
            comtypes = None
        while not self._stop.is_set():
            with self._lock:
                active = time.time() < self._keepalive_until
                wanted = self._wanted_device
            if not active:
                if self._capture:
                    self._close_capture()
                    with self._lock:
                        self._analysis = self._empty()
                self._stop.wait(0.25)
                continue
            try:
                if not self._ensure_capture(wanted):
                    self._stop.wait(1.0)
                    continue
                samples = self._capture.read(2048) if self._capture else None
                if samples is not None and self._analyzer is not None:
                    result = self._analyzer.analyze(samples)
                    analysis = {
                        "bands": [round(float(x), 4) for x in result["bands"]],
                        "bass": round(float(result["bass"]), 4),
                        "mid": round(float(result["mid"]), 4),
                        "treble": round(float(result["treble"]), 4),
                        "vu_level": round(float(result["vu_level"]), 4),
                        "beat": bool(result["beat_detected"]),
                        "beat_strength": round(float(result.get("beat_strength", 0)), 4),
                    }
                    with self._lock:
                        self._analysis = analysis
                self._stop.wait(1 / 45)
            except Exception as exc:
                self.last_error = str(exc)
                logging.warning("Sound monitor capture failed: %s", exc)
                self._close_capture()
                self._stop.wait(0.75)
        self._close_capture()
        if com_initialized and comtypes is not None:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    def status(self):
        with self._lock:
            analysis = dict(self._analysis)
            analysis["bands"] = list(self._analysis.get("bands", []))
            return {
                "running": bool(self._capture and self._capture.is_running),
                "device_id": self._open_device,
                "device_name": self._capture.device_name if self._capture else None,
                "analysis": analysis,
                "error": self.last_error,
            }
