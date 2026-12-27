"""Windows Core Audio endpoint control for the Sound Settings page.

Render volume, balance, mute and default-device operations use Core Audio.
The routing transaction can also read or set Stereo Mix's Listen checkbox;
the previous state is journaled before a change. Each operation enumerates
current devices again so reconnects do not leave stale COM objects behind.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Optional

AUDIO_AVAILABLE = False
AUDIO_IMPORT_ERROR: Optional[str] = None

try:
    # Core Audio endpoint APIs work in an MTA and soundcard may initialize COM
    # before this module. Request MTA before importing comtypes/pycaw, while
    # still tolerating an already-established apartment.
    # PortAudio can have initialized the importing thread as STA. Importing
    # comtypes with a conflicting flag fails before _com_scope can help.
    import ctypes
    apartment, qualifier = ctypes.c_int(), ctypes.c_int()
    result = ctypes.windll.ole32.CoGetApartmentType(ctypes.byref(apartment), ctypes.byref(qualifier)) if os.name == "nt" else -1
    sys.coinit_flags = 2 if result == 0 and apartment.value in (0, 3) else 0
    import comtypes
    from pycaw.constants import CLSID_CPolicyConfigClient, DEVICE_STATE, EDataFlow, ERole
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
    from pycaw.callbacks import AudioEndpointVolumeCallback
    from pycaw.api.mmdeviceapi import PROPERTYKEY
    from pycaw.api.mmdeviceapi.depend import PROPVARIANT
    from comtypes import COMMETHOD, GUID, IUnknown
    from comtypes.automation import VT_BOOL
    from comtypes.persist import STGM_READ, STGM_READWRITE
    AUDIO_AVAILABLE = os.name == "nt"
    APP_VOLUME_CONTEXT = GUID("{A51F0001-3232-4E4F-9000-000000000001}") if AUDIO_AVAILABLE else None
except Exception as exc:  # pragma: no cover - platform/dependency fallback
    comtypes = None
    AudioUtilities = None
    AudioEndpointVolumeCallback = object
    IAudioMeterInformation = None
    CLSID_CPolicyConfigClient = DEVICE_STATE = EDataFlow = ERole = None
    APP_VOLUME_CONTEXT = None
    AUDIO_IMPORT_ERROR = str(exc)


class AudioControlError(RuntimeError):
    """A Windows endpoint could not be read or controlled."""


@contextmanager
def _com_scope():
    """Initialise COM for the current Flask or polling thread."""
    if not AUDIO_AVAILABLE:
        raise AudioControlError(
            AUDIO_IMPORT_ERROR or "Windows Core Audio is available only on Windows"
        )
    initialized_here = False
    try:
        try:
            comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED
            initialized_here = True
        except OSError as exc:
            # RPC_E_CHANGED_MODE means another audio library already selected
            # STA for this thread. COM is usable, but this scope did not add a
            # COM initialization reference and therefore must not remove one.
            if getattr(exc, "winerror", None) != -2147417850:
                raise
        yield
    finally:
        if initialized_here:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _state_name(state: Any) -> str:
    name = getattr(state, "name", None)
    return str(name or state).lower()


def _clamp(value: Any, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return low


def scalar_to_master_gain(scalar: Any, muted: bool = False, db: Optional[float] = None) -> float:
    """Convert an endpoint volume scalar [0..1] + mute to perceptual linear gain [0..1].

    Uses Windows Core Audio's endpoint dB level when provided (exact perceptual
    audio taper, clamped <= 0.0 dB so 100% is exact unity and never boosted).
    Falls back to a 60 dB log curve when dB is unavailable.
    """
    s = _clamp(scalar, 0.0, 1.0)
    if bool(muted) or s <= 0.0:
        return 0.0
    if s >= 1.0:
        return 1.0
    if db is not None:
        return min(1.0, 10.0 ** (min(0.0, float(db)) / 20.0))
    return min(1.0, 10.0 ** (60.0 * (s - 1.0) / 20.0))


class WindowsAudioController:
    """Thread-safe facade over Windows Core Audio render endpoints."""

    LISTEN_GUID = "{24DBB0FC-9311-4B3D-9CF0-18FF155639D4}"
    LISTEN_CHECKBOX_PID = 1

    def __init__(self):
        self._lock = threading.RLock()
        self.last_error: Optional[str] = None
        self.last_refresh = 0.0

    @property
    def available(self) -> bool:
        return AUDIO_AVAILABLE

    def _render_devices(self, active_only: bool = False):
        state = DEVICE_STATE.ACTIVE.value if active_only else DEVICE_STATE.MASK_ALL.value
        devices = AudioUtilities.GetAllDevices(
            data_flow=EDataFlow.eRender.value,
            device_state=state,
        )
        return [d for d in devices if str(d.id).startswith("{0.0.0.")]

    @staticmethod
    def _find(devices: Iterable[Any], device_id: str):
        wanted = str(device_id or "").lower()
        for device in devices:
            if str(device.id).lower() == wanted:
                return device
        raise AudioControlError("The selected output is disconnected or unavailable")

    @staticmethod
    def _meter(device) -> float:
        try:
            iface = device._dev.Activate(
                IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None
            )
            meter = iface.QueryInterface(IAudioMeterInformation)
            return round(float(meter.GetPeakValue()), 4)
        except Exception:
            return 0.0

    @staticmethod
    def _snapshot(device, default_id: Optional[str] = None) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "id": str(device.id),
            "name": str(device.FriendlyName or "Unknown output"),
            "state": _state_name(device.state),
            "active": "active" in _state_name(device.state),
            "is_default": str(device.id).lower() == str(default_id or "").lower(),
            "volume": None,
            "mute": None,
            "peak": 0.0,
            "channels": [],
            "balance": 0.0,
        }
        if not item["active"]:
            return item

        try:
            endpoint = device.EndpointVolume
            item["volume"] = round(float(endpoint.GetMasterVolumeLevelScalar()) * 100, 1)
            item["mute"] = bool(endpoint.GetMute())
            count = int(endpoint.GetChannelCount())
            channels = [
                round(float(endpoint.GetChannelVolumeLevelScalar(i)) * 100, 1)
                for i in range(count)
            ]
            item["channels"] = channels
            if len(channels) >= 2 and max(channels[0], channels[1]) > 0:
                item["balance"] = round(
                    (channels[1] - channels[0]) / max(channels[0], channels[1]) * 100,
                    1,
                )
            item["peak"] = WindowsAudioController._meter(device)
        except Exception as exc:
            item["error"] = str(exc)
        return item

    def default_output_name(self) -> Optional[str]:
        with self._lock, _com_scope():
            device = AudioUtilities.GetSpeakers()
            return str(device.FriendlyName) if device and device.FriendlyName else None

    def list_outputs(self, include_inactive: bool = False) -> Dict[str, Any]:
        with self._lock:
            try:
                with _com_scope():
                    default = AudioUtilities.GetSpeakers()
                    default_id = str(default.id) if default else None
                    devices = self._render_devices(active_only=not include_inactive)
                    outputs = [self._snapshot(d, default_id) for d in devices]
                    outputs.sort(key=lambda x: (not x["active"], not x["is_default"], x["name"].lower()))
                    self.last_error = None
                    self.last_refresh = time.time()
                    return {
                        "available": True,
                        "default_id": default_id,
                        "devices": outputs,
                        "last_refresh": self.last_refresh,
                    }
            except Exception as exc:
                self.last_error = str(exc)
                logging.warning("Core Audio enumeration failed: %s", exc)
                return {
                    "available": False,
                    "error": str(exc),
                    "devices": [],
                    "last_refresh": time.time(),
                }

    def detect_roles(self, preferred: Optional[Dict[str, str]] = None) -> Dict[str, Optional[str]]:
        """Pick the rear speakers and front 2nd output without changing Windows."""
        preferred = preferred or {}
        status = self.list_outputs()
        active = [d for d in status.get("devices", []) if d.get("active")]
        ids = {d["id"] for d in active}

        # A disconnected saved endpoint must stay selected. Never silently
        # substitute an HDMI device or VB-Cable for the user's amplifier.
        speaker = preferred.get("speaker")
        amplifier = preferred.get("amplifier")

        if not amplifier:
            amplifier = next((d["id"] for d in active if "2nd output" in d["name"].lower()), None)
        if not speaker:
            speaker = next((d["id"] for d in active
                            if "speaker" in d["name"].lower()
                            and d["id"] != amplifier), None)
        return {"speaker": speaker, "amplifier": amplifier}

    def get_device(self, device_id: str) -> Dict[str, Any]:
        with self._lock, _com_scope():
            devices = self._render_devices(active_only=False)
            default = AudioUtilities.GetSpeakers()
            device = self._find(devices, device_id)
            return self._snapshot(device, str(default.id) if default else None)

    def set_volume(self, device_id: str, percent: Any, event_context: Any = None) -> Dict[str, Any]:
        value = _clamp(percent, 0, 100)
        with self._lock, _com_scope():
            device = self._find(self._render_devices(True), device_id)
            endpoint = device.EndpointVolume
            # Set the endpoint scalar. Existing left/right offsets are retained
            # by Windows; the balance API below is the only operation that
            # intentionally alters channel scalars.
            endpoint.SetMasterVolumeLevelScalar(value / 100.0, event_context)
            return self._snapshot(device)

    def set_mute(self, device_id: str, muted: Any, event_context: Any = None) -> Dict[str, Any]:
        with self._lock, _com_scope():
            device = self._find(self._render_devices(True), device_id)
            device.EndpointVolume.SetMute(1 if bool(muted) else 0, event_context)
            return self._snapshot(device)

    def endpoint_gain_state(self, device_id: str) -> Dict[str, Any]:
        """Read scalar [0..1], dB, mute, and perceptual unity-capped gain."""
        with self._lock, _com_scope():
            device = self._find(self._render_devices(True), device_id)
            ep = device.EndpointVolume
            scalar = float(ep.GetMasterVolumeLevelScalar())
            db = float(ep.GetMasterVolumeLevel())
            muted = bool(ep.GetMute())
            return {
                "scalar": scalar,
                "volume": round(scalar * 100.0, 1),
                "db": round(db, 2),
                "mute": muted,
                "gain": scalar_to_master_gain(scalar, muted, db),
            }

    def endpoint_format_info(self, device_id: str) -> Dict[str, Any]:
        """Read Windows DeviceFormat and MixFormat for an audio endpoint."""
        if not self.available:
            return {"error": "Core Audio unavailable"}
        with self._lock, _com_scope():
            class _IPolicyConfigFmt(IUnknown):
                _case_insensitive_ = True
                _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
                _methods_ = (
                    COMMETHOD([], ctypes.HRESULT, "GetMixFormat", (["in"], ctypes.c_wchar_p, "wszDeviceId"), (["out"], ctypes.POINTER(ctypes.c_void_p), "ppFormat")),
                    COMMETHOD([], ctypes.HRESULT, "GetDeviceFormat", (["in"], ctypes.c_wchar_p, "wszDeviceId"), (["in"], ctypes.c_int, "bDefault"), (["out"], ctypes.POINTER(ctypes.c_void_p), "ppFormat")),
                )

            class _WFX(ctypes.Structure):
                _pack_ = 1
                _fields_ = [
                    ("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort),
                    ("nSamplesPerSec", ctypes.c_uint), ("nAvgBytesPerSec", ctypes.c_uint),
                    ("nBlockAlign", ctypes.c_ushort), ("wBitsPerSample", ctypes.c_ushort),
                    ("cbSize", ctypes.c_ushort),
                ]

            class _WFEX(ctypes.Structure):
                _pack_ = 1
                _fields_ = [
                    ("Format", _WFX), ("wValidBitsPerSample", ctypes.c_ushort),
                    ("dwChannelMask", ctypes.c_uint), ("SubFormat", ctypes.c_ubyte * 16),
                ]

            ctypes.windll.ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            pc = comtypes.CoCreateInstance(CLSID_CPolicyConfigClient, _IPolicyConfigFmt, comtypes.CLSCTX_ALL)
            out: Dict[str, Any] = {}
            for label, ptr in (("device_format", pc.GetDeviceFormat(str(device_id), 0)),
                               ("mix_format", pc.GetMixFormat(str(device_id)))):
                try:
                    w = ctypes.cast(ptr, ctypes.POINTER(_WFEX)).contents
                    valid = int(w.wValidBitsPerSample) if w.Format.wFormatTag == 0xFFFE else int(w.Format.wBitsPerSample)
                    out[label] = {
                        "sample_rate": int(w.Format.nSamplesPerSec),
                        "channels": int(w.Format.nChannels),
                        "container_bits": int(w.Format.wBitsPerSample),
                        "valid_bits": valid,
                    }
                finally:
                    if ptr:
                        ctypes.windll.ole32.CoTaskMemFree(ptr)
            return out

    def set_balance(self, device_id: str, balance: Any) -> Dict[str, Any]:
        """Set stereo balance (-100 left, 0 centre, +100 right)."""
        value = _clamp(balance, -100, 100)
        with self._lock, _com_scope():
            device = self._find(self._render_devices(True), device_id)
            endpoint = device.EndpointVolume
            count = int(endpoint.GetChannelCount())
            if count < 2:
                raise AudioControlError("This endpoint does not expose stereo channels")
            master = float(endpoint.GetMasterVolumeLevelScalar())
            left = master * (1.0 - max(0.0, value) / 100.0)
            right = master * (1.0 - max(0.0, -value) / 100.0)
            endpoint.SetChannelVolumeLevelScalar(0, left, None)
            endpoint.SetChannelVolumeLevelScalar(1, right, None)
            return self._snapshot(device)

    def set_default(self, device_id: str) -> Dict[str, Any]:
        """Set one render endpoint as default for all Windows roles."""
        with self._lock, _com_scope():
            device = self._find(self._render_devices(True), device_id)
            AudioUtilities.SetDefaultDevice(
                str(device.id),
                roles=[ERole.eConsole, ERole.eMultimedia, ERole.eCommunications],
            )
            return self._snapshot(device, str(device.id))

    def default_roles(self) -> dict:
        with self._lock, _com_scope():
            enumerator = AudioUtilities.GetDeviceEnumerator()
            return {role.name: str(enumerator.GetDefaultAudioEndpoint(EDataFlow.eRender.value, role.value).GetId())
                    for role in (ERole.eConsole, ERole.eMultimedia, ERole.eCommunications)}

    def restore_defaults(self, roles: dict):
        with self._lock, _com_scope():
            for name, endpoint_id in roles.items():
                role = ERole[name]
                self._find(self._render_devices(True), endpoint_id)
                AudioUtilities.SetDefaultDevice(endpoint_id, roles=[role])

    def set_master(self, device_ids: Iterable[str], percent: Any) -> Dict[str, Any]:
        """Set the same real endpoint volume on the selected outputs."""
        results = []
        seen = set()
        for device_id in device_ids:
            if device_id and device_id not in seen:
                seen.add(device_id)
                results.append(self.set_volume(device_id, percent))
        return {"success": True, "devices": results, "volume": _clamp(percent, 0, 100)}

    @staticmethod
    def _property_key(pid: int):
        key = PROPERTYKEY()
        key.fmtid = GUID(WindowsAudioController.LISTEN_GUID)
        key.pid = pid
        return key

    def stereo_mix_listen(self, enabled: Optional[bool] = None) -> Dict[str, Any]:
        """Read or change Stereo Mix's Windows Listen checkbox.

        The direct router calls this only after VB-Cable and both physical
        outputs have been validated. Disabling the old mirror removes the
        duplicate path that causes feedback/noise. Legacy mode does not
        automatically re-enable it because that could unexpectedly create a
        feedback path; the UI reports the current state explicitly.
        """
        if not self.available:
            return {"available": False, "enabled": False,
                    "error": AUDIO_IMPORT_ERROR or "Windows Core Audio is unavailable"}
        with self._lock, _com_scope():
            captures = AudioUtilities.GetAllDevices(
                data_flow=EDataFlow.eCapture.value,
                device_state=DEVICE_STATE.MASK_ALL.value,
            )
            target = next((d for d in captures
                           if "stereo mix" in str(d.FriendlyName or "").lower()), None)
            if target is None:
                return {"available": False, "enabled": False,
                        "message": "Stereo Mix was not found; no legacy Listen mirror is active."}
            enumerator = AudioUtilities.GetDeviceEnumerator()
            device = enumerator.GetDevice(str(target.id))
            store = device.OpenPropertyStore(STGM_READWRITE if enabled is not None else STGM_READ)
            key = self._property_key(self.LISTEN_CHECKBOX_PID)
            before = bool(store.GetValue(key).GetValue())
            if enabled is not None and before != bool(enabled):
                value = PROPVARIANT(VT_BOOL)
                value.union.boolVal = bool(enabled)
                store.SetValue(key, value)
                store.Commit()
            current = bool(store.GetValue(key).GetValue())
            if enabled is not None and current != bool(enabled):
                raise AudioControlError("Windows did not save the Stereo Mix Listen setting. Turn it off in Recording > Stereo Mix > Listen, then retry.")
            return {"available": True, "device_id": str(target.id),
                    "enabled": current, "changed": current != before}

    def reserve_router_endpoints(self, device_ids: Iterable[str]) -> Dict[str, Any]:
        """Unmute and set physical router endpoints to unity (100%)."""
        results = []
        seen = set()
        for device_id in device_ids:
            if device_id and device_id not in seen:
                seen.add(device_id)
                self.set_mute(device_id, False)
                results.append(self.set_volume(device_id, 100))
                self.set_balance(device_id, 0)
        return {"success": True, "devices": results}

    def restore_endpoints(self, snapshots: Iterable[dict]):
        errors = []
        for item in snapshots:
            try:
                self.set_volume(item["id"], item["volume"])
                self.set_balance(item["id"], item.get("balance", 0))
                self.set_mute(item["id"], item["mute"])
            except Exception as exc:
                errors.append(f"{item.get('name', item['id'])}: {exc}")
        if errors:
            raise AudioControlError("Could not restore endpoint levels: " + "; ".join(errors))

    def test_volume_coupling(self, primary_id: str, secondary_id: str) -> Dict[str, Any]:
        """Reversibly check whether primary endpoint volume changes secondary.

        The primary moves by one percentage point for 200 ms and is restored in
        a finally block. Recording endpoints and Stereo Mix properties are never
        touched.
        """
        before_primary = self.get_device(primary_id)
        before_secondary = self.get_device(secondary_id)
        original = float(before_primary.get("volume") or 0)
        probe = original - 1.0 if original >= 2.0 else original + 1.0
        changed_secondary = before_secondary.get("volume")
        try:
            self.set_volume(primary_id, probe)
            time.sleep(0.20)
            changed_secondary = self.get_device(secondary_id).get("volume")
        finally:
            self.set_volume(primary_id, original)
        coupled = abs(float(changed_secondary or 0) - float(before_secondary.get("volume") or 0)) >= 0.5
        return {
            "success": True,
            "coupled": coupled,
            "primary_before": original,
            "primary_probe": probe,
            "secondary_before": before_secondary.get("volume"),
            "secondary_during_probe": changed_secondary,
            "message": (
                "The secondary endpoint follows the primary endpoint volume."
                if coupled else
                "Windows endpoint sliders are separate. This does not measure signal independence: Stereo Mix can still capture after the primary volume. Use the real path measurements to check audio gain."
            ),
        }


class WindowsMasterVolumeMonitor:
    """Real-time IAudioEndpointVolume callback monitor for the Windows master endpoint."""

    def __init__(self, on_change):
        self._on_change = on_change
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._target_id: Optional[str] = None
        self._rebind_needed = threading.Event()

    def start(self, device_id: str):
        with self._lock:
            changed = (str(device_id or "").lower() != str(self._target_id or "").lower())
            self._target_id = device_id
            if not AUDIO_AVAILABLE or not device_id:
                return
            if self._thread is not None and self._thread.is_alive():
                if changed:
                    self._rebind_needed.set()
                return
            self._stop.clear()
            self._rebind_needed.clear()
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="windows-master-volume"
            )
            self._thread.start()

    def stop(self):
        with self._lock:
            self._stop.set()
            self._rebind_needed.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _run(self):
        monitor = self

        class _EndpointCallback(AudioEndpointVolumeCallback):
            def __init__(self, endpoint):
                super().__init__()
                self._endpoint = endpoint

            def on_notify(self, new_volume, new_mute, event_context, channels, channel_volumes):
                try:
                    scalar = float(new_volume)
                    muted = bool(new_mute)
                    external = True
                    if event_context and APP_VOLUME_CONTEXT is not None:
                        try:
                            external = (event_context.contents != APP_VOLUME_CONTEXT)
                        except Exception:
                            external = True
                    db = None
                    try:
                        db = float(self._endpoint.GetMasterVolumeLevel())
                    except Exception:
                        pass
                    gain = scalar_to_master_gain(scalar, muted, db)
                    monitor._on_change(scalar, muted, gain, external)
                except Exception:
                    logging.exception("Master volume callback error")

        with _com_scope():
            while not self._stop.is_set():
                target = self._target_id
                endpoint = None
                callback = None
                registered = False
                try:
                    if not target:
                        self._stop.wait(0.5)
                        continue
                    enumerator = AudioUtilities.GetDeviceEnumerator()
                    raw_dev = enumerator.GetDevice(str(target))
                    device = AudioUtilities.CreateDevice(raw_dev)
                    endpoint = device.EndpointVolume
                    scalar = float(endpoint.GetMasterVolumeLevelScalar())
                    muted = bool(endpoint.GetMute())
                    db = float(endpoint.GetMasterVolumeLevel())
                    self._on_change(scalar, muted, scalar_to_master_gain(scalar, muted, db), False)
                    callback = _EndpointCallback(endpoint)
                    endpoint.RegisterControlChangeNotify(callback)
                    registered = True
                    self._rebind_needed.clear()
                    while not self._stop.is_set() and not self._rebind_needed.is_set():
                        self._stop.wait(0.25)
                except Exception as exc:
                    logging.debug("Master volume monitor waiting for endpoint: %s", exc)
                    self._stop.wait(1.0)
                finally:
                    if registered and endpoint is not None and callback is not None:
                        try:
                            endpoint.UnregisterControlChangeNotify(callback)
                        except Exception:
                            pass
