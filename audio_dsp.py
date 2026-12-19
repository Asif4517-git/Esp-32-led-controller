"""Real system-wide DSP integration through Equalizer APO.

The app writes one generated include file and adds one managed Include line to
Equalizer APO's config.txt.  Equalizer APO watches these files and reloads the
filters without restarting applications.  When Equalizer APO is not installed,
profiles remain persisted in config.json but are explicitly reported as not
applied; no UI-only audio claims are made.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import base64
import hashlib
import threading
import re
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

EQ_FREQUENCIES = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]

EQ_PRESETS: Dict[str, list] = {
    "flat":       [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "bluetooth":  [3.5, 4, 3, 1.5, 0, 0, 0, 1, 1.5, 1],
    "bass_boost": [6, 5, 4, 2, 1, 0, 0, 0, 0, 0],
    "phonk":      [7, 6, 3, 0, -2, -1, 1, 3, 2, 1],
    "music":      [3, 2, 1, 0, -1, 0, 1, 2, 3, 2],
    "gaming":     [2, 1, -1, -2, 0, 2, 4, 4, 2, 1],
    "cinema":     [4, 3, 1, 0, 2, 3, 2, 2, 3, 2],
    "vocal":      [-3, -2, -1, 0, 2, 4, 5, 3, 1, 0],
    "custom":     [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
}

PRESET_LABELS = {
    "flat": "Flat", "bluetooth": "Bluetooth-like", "bass_boost": "Bass Boost", "phonk": "Phonk",
    "music": "Music", "gaming": "Gaming", "cinema": "Cinema",
    "vocal": "Vocal", "custom": "Custom",
}

DEFAULT_PROFILE = {
    "enabled": False,
    "preset": "flat",
    "bands": EQ_PRESETS["flat"],
    "preamp": 0.0,
    "bass_boost": 0.0,
    "treble": 0.0,
    "delay_ms": 0.0,
    "mono": False,
    "clipping_protection": True,
    # Equalizer APO alone has no dynamics compressor/brickwall limiter.
    "loudness_normalization": False,
    "limiter": False,
    "movement": False,
    "movement_speed": 0.15,
    "movement_depth": 0.7,
    "quiet_pauses": True,
}

MANAGED_INCLUDE = "Include: asif-lighting-control.txt"
GENERATED_NAME = "asif-lighting-control.txt"


def clean_profile(raw: Optional[dict]) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    profile = dict(DEFAULT_PROFILE)
    profile.update(raw)
    preset = str(profile.get("preset", "flat")).lower()
    if preset not in EQ_PRESETS:
        preset = "custom"
    profile["preset"] = preset

    bands = profile.get("bands")
    if not isinstance(bands, list) or len(bands) != len(EQ_FREQUENCIES):
        bands = list(EQ_PRESETS.get(preset, EQ_PRESETS["flat"]))
    numbers = list(bands) + [profile.get(key, 0) for key in ("preamp", "bass_boost", "treble", "delay_ms", "movement_speed", "movement_depth")]
    if any(not math.isfinite(float(value)) for value in numbers):
        raise ValueError("Audio gains and delays must be finite numbers")
    profile["bands"] = [max(-12.0, min(12.0, float(x))) for x in bands]
    profile["preamp"] = max(-20.0, min(12.0, float(profile.get("preamp", 0))))
    profile["bass_boost"] = max(-12.0, min(12.0, float(profile.get("bass_boost", 0))))
    profile["treble"] = max(-12.0, min(12.0, float(profile.get("treble", 0))))
    profile["delay_ms"] = max(0.0, min(500.0, float(profile.get("delay_ms", 0))))
    profile["movement_speed"] = max(0.03, min(1.0, float(profile.get("movement_speed", .15))))
    profile["movement_depth"] = max(0.0, min(1.0, float(profile.get("movement_depth", .7))))
    for key in ("enabled", "mono", "clipping_protection",
                "loudness_normalization", "limiter", "movement", "quiet_pauses"):
        profile[key] = bool(profile.get(key, False))
    return profile


class EqualizerAPOController:
    """Detect, configure, and accurately report Equalizer APO support."""

    def __init__(self):
        self.last_error: Optional[str] = None
        self.lock = threading.RLock()

    @staticmethod
    def endpoint_installation() -> list:
        """Read registration evidence, which is not proof of live processing."""
        if os.name != "nt":
            return []
        import winreg
        evidence = []
        root = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as endpoints:
                for i in range(winreg.QueryInfoKey(endpoints)[0]):
                    guid = winreg.EnumKey(endpoints, i)
                    try:
                        with winreg.OpenKey(endpoints, guid + r"\FxProperties") as fx:
                            values = [winreg.EnumValue(fx, j)[:2] for j in range(winreg.QueryInfoKey(fx)[1])]
                            values = [(key, value) for key, value in values if key.lower().startswith("{d04e05a6-")]
                            registered = False
                            for _, value in values:
                                for clsid in re.findall(r"\{[0-9a-fA-F-]{36}\}", str(value)):
                                    try:
                                        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "CLSID\\" + clsid + r"\InprocServer32") as server:
                                            registered |= "equalizerapo.dll" in str(winreg.QueryValue(server, None)).lower()
                                    except OSError:
                                        pass
                            evidence.append({"id": "{0.0.0.00000000}." + guid,
                                             "fx_properties": {key: str(value) for key, value in values}, "apo_registration_detected": registered})
                    except OSError:
                        continue
        except OSError:
            pass
        return evidence

    @staticmethod
    def _registry_path() -> Optional[Path]:
        if os.name != "nt":
            return None
        try:
            import winreg
            for hive, key in (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\EqualizerAPO"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\EqualizerAPO"),
            ):
                try:
                    with winreg.OpenKey(hive, key) as handle:
                        value, _ = winreg.QueryValueEx(handle, "ConfigPath")
                        if value:
                            return Path(value)
                except OSError:
                    continue
        except Exception:
            pass
        return None

    def config_dir(self) -> Optional[Path]:
        registered = self._registry_path()
        candidates = [
            registered,
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "EqualizerAPO" / "config",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "EqualizerAPO" / "config",
        ]
        for path in candidates:
            if path and path.is_dir() and (path / "config.txt").exists():
                return path
        return None

    def status(self) -> dict:
        config_dir = self.config_dir()
        installed = config_dir is not None
        writable = bool(installed and os.access(config_dir, os.W_OK))
        include_installed = False
        generated = False
        if installed:
            try:
                include_installed = MANAGED_INCLUDE.lower() in (
                    config_dir / "config.txt").read_text(encoding="utf-8", errors="ignore").lower()
                generated = (config_dir / GENERATED_NAME).exists()
            except Exception:
                pass
        return {
            "installed": installed,
            "active": False,
            "configured": bool(installed and include_installed and generated),
            "processing_verified": False,
            "endpoint_installation": self.endpoint_installation(),
            "writable": writable,
            "config_path": str(config_dir) if config_dir else None,
            "generated_file": str(config_dir / GENERATED_NAME) if config_dir else None,
            "setup_required": not installed or not include_installed,
            "download_url": "https://sourceforge.net/projects/equalizerapo/",
            "supported": {
                "equalizer": installed,
                "per_output_profiles": installed,
                "preamp": installed,
                "bass_treble": installed,
                "delay": installed,
                "mono": installed,
                "clipping_protection": installed,
                "loudness_normalization": False,
                "brickwall_limiter": False,
            },
            "limitations": [
                "Loudness normalization requires an external compressor/VST and is not enabled by this app.",
                "Equalizer APO has no built-in brickwall limiter; clipping protection uses automatic preamp headroom.",
                "Run Equalizer APO Configurator once and enable both Realtek outputs before DSP can affect them.",
                "Moving sound and Quiet pauses require the direct router and are unavailable in Legacy mode.",
            ],
            "last_error": self.last_error,
            "backups": [p.name for p in sorted((config_dir / "esp-controller-backups").glob("*.json"), reverse=True)] if installed else [],
        }

    def snapshot(self) -> dict:
        directory = self.config_dir()
        if not directory:
            return {"installed": False}
        return {"installed": True, "files": {name: (base64.b64encode((directory / name).read_bytes()).decode("ascii")
                       if (directory / name).exists() else None) for name in ("config.txt", GENERATED_NAME)}}

    def backup(self) -> Optional[str]:
        snapshot = self.snapshot()
        if not snapshot["installed"]:
            return None
        directory = self.config_dir() / "esp-controller-backups"
        directory.mkdir(exist_ok=True)
        # Keep a durable original and one version for every distinct state.
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:12]
        existing = list(directory.glob(f"*-{digest}.json"))
        if existing:
            return existing[0].name
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-{digest}.json"
        self._atomic_write(directory / name, json.dumps(snapshot, indent=2))
        return name

    def restore_snapshot(self, snapshot: dict, preserve_unrelated: bool = False):
        if not snapshot.get("installed"):
            return
        directory = self.config_dir()
        for name in ("config.txt", GENERATED_NAME):
            content = snapshot["files"].get(name)
            path = directory / name
            if name == "config.txt" and preserve_unrelated and path.exists() and content is not None:
                original = base64.b64decode(content)
                current = path.read_bytes()
                original_text = original.decode("utf-8", errors="replace")
                current_text = current.decode("utf-8", errors="replace")
                if MANAGED_INCLUDE.lower() in original_text.lower():
                    # We never changed the main file in this case. Keep any
                    # external edits made during the direct session.
                    continue
                separator = "" if original_text.endswith(("\n", "\r")) else "\n"
                expected = original_text + separator + "\n# Managed by ESP 32 RGB Controller\n" + MANAGED_INCLUDE + "\n"
                if current_text.replace("\r\n", "\n") != expected.replace("\r\n", "\n") and current != original:
                    lines = [line for line in current_text.splitlines(keepends=True)
                             if line.strip().lower() not in (MANAGED_INCLUDE.lower(), "# managed by esp 32 rgb controller")]
                    self._atomic_write(path, "".join(lines))
                    continue
            if content is None:
                path.unlink(missing_ok=True)
            else:
                # Preserve original bytes, including encoding and line endings.
                data = base64.b64decode(content)
                fd, temporary = tempfile.mkstemp(dir=str(directory))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)

    def restore(self, name: str) -> dict:
        with self.lock:
            if Path(name).name != name or not name.endswith(".json"):
                raise ValueError("Select an APO backup from this controller")
            path = self.config_dir() / "esp-controller-backups" / name
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.backup()
            self.restore_snapshot(snapshot)
            return {"success": True, "dsp": self.status()}

    @staticmethod
    def _effective_preamp(profile: dict) -> tuple[float, float]:
        requested = float(profile["preamp"])
        if not profile.get("clipping_protection"):
            return requested, 0.0
        # Filters stack, so reserve conservatively for the strongest graphic
        # band plus positive shelf boosts. This is deterministic headroom,
        # unlike a fake limiter toggle.
        boost = max(0.0, max(profile["bands"]))
        boost += max(0.0, float(profile["bass_boost"]))
        boost += max(0.0, float(profile["treble"]))
        reduction = max(0.0, requested + boost)
        return requested - reduction, reduction

    @staticmethod
    def _device_guid(device_id: str) -> str:
        # Equalizer APO Device matching accepts endpoint GUID text. The final
        # GUID is more stable/readable than the full MMDevice ID prefix.
        text = str(device_id).strip()
        marker = ".{"
        if marker in text:
            return "{" + text.rsplit(marker, 1)[1]
        return text

    def render(self, profiles: Dict[str, dict], device_names: Optional[Dict[str, str]] = None) -> str:
        device_names = device_names or {}
        lines = [
            "# Generated by ESP 32 RGB Controller - Sound Settings",
            "# Do not edit: changes are replaced when a sound profile is saved.",
            "# Recording devices and Stereo Mix are intentionally not selected.",
            "",
        ]
        enabled_count = 0
        for device_id, raw in profiles.items():
            profile = clean_profile(raw)
            if not profile["enabled"]:
                continue
            enabled_count += 1
            name = device_names.get(device_id, "Windows output")
            effective, headroom = self._effective_preamp(profile)
            lines.extend([
                f"# {name}",
                f"Device: {self._device_guid(device_id)}",
                "Channel: all",
                f"Preamp: {effective:.2f} dB",
                "GraphicEQ: " + "; ".join(
                    f"{hz} {gain:.2f}" for hz, gain in zip(EQ_FREQUENCIES, profile["bands"])
                ),
            ])
            if abs(profile["bass_boost"]) >= 0.01:
                lines.append(f"Filter: ON LS Fc 120 Hz Gain {profile['bass_boost']:.2f} dB Q 0.70")
            if abs(profile["treble"]) >= 0.01:
                lines.append(f"Filter: ON HS Fc 6000 Hz Gain {profile['treble']:.2f} dB Q 0.70")
            if profile["mono"]:
                lines.append("Copy: L=0.5*L+0.5*R R=0.5*L+0.5*R")
            if profile["delay_ms"] > 0:
                lines.append(f"Delay: {profile['delay_ms']:.2f} ms")
            if headroom > 0:
                lines.append(f"# Automatic clipping headroom: -{headroom:.2f} dB")
            if profile.get("loudness_normalization"):
                lines.append("# Loudness normalization requested but unsupported without an external VST.")
            if profile.get("limiter"):
                lines.append("# Brickwall limiter requested but unsupported by stock Equalizer APO.")
            lines.append("")
        if not enabled_count:
            lines.append("# No DSP profiles are enabled. Audio passes through unchanged.")
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _atomic_write(path: Path, content: str):
        fd, temp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        finally:
            try:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            except Exception:
                pass

    def apply(self, profiles: Dict[str, dict], device_names: Optional[Dict[str, str]] = None) -> dict:
        with self.lock:
            return self._apply(profiles, device_names)

    def _apply(self, profiles: Dict[str, dict], device_names: Optional[Dict[str, str]] = None) -> dict:
        config_dir = self.config_dir()
        if not config_dir:
            self.last_error = (
                "Equalizer APO is not installed. Profiles were saved but are not processing audio."
            )
            result = self.status()
            result.update({"success": False, "applied": False, "error": self.last_error})
            return result
        try:
            generated_path = config_dir / GENERATED_NAME
            main_path = config_dir / "config.txt"
            main = main_path.read_text(encoding="utf-8", errors="replace")
            rendered = self.render(profiles, device_names)
            changed = not generated_path.exists() or generated_path.read_text(encoding="utf-8") != rendered
            snapshot = self.snapshot()
            if changed or MANAGED_INCLUDE.lower() not in main.lower():
                self.backup()
            if changed:
                self._atomic_write(generated_path, rendered)
            if MANAGED_INCLUDE.lower() not in main.lower():
                separator = "" if main.endswith(("\n", "\r")) else "\n"
                main += separator + "\n# Managed by ESP 32 RGB Controller\n" + MANAGED_INCLUDE + "\n"
                self._atomic_write(main_path, main)
            self.last_error = None
            result = self.status()
            result.update({"success": True, "applied": False, "configured": True,
                           "message": "Configuration saved. APO device registration and audible effect require a real-path measurement."})
            return result
        except PermissionError:
            self.last_error = "Equalizer APO config is not writable. Run the controller once as administrator."
        except Exception as exc:
            self.last_error = str(exc)
            logging.exception("Could not apply Equalizer APO configuration")
        if 'snapshot' in locals():
            self.restore_snapshot(snapshot)
        result = self.status()
        result.update({"success": False, "applied": False, "error": self.last_error})
        return result

    def reset_profile(self) -> dict:
        return clean_profile(DEFAULT_PROFILE)

    def preset(self, name: str) -> dict:
        key = str(name or "flat").lower()
        if key not in EQ_PRESETS:
            key = "flat"
        profile = clean_profile(DEFAULT_PROFILE)
        profile["preset"] = key
        profile["bands"] = list(EQ_PRESETS[key])
        return profile

    def metadata(self) -> dict:
        return {
            "frequencies": EQ_FREQUENCIES,
            "presets": [
                {"id": key, "name": PRESET_LABELS[key], "bands": values}
                for key, values in EQ_PRESETS.items()
            ],
        }
