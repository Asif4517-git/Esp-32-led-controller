"""Opt-in real Windows audio test. Plays quiet tones; restores all profiles.

Run from the project root: python tests/verify_audio_path.py [--soak 660]
The soak uses a deterministic synthetic musical test signal, not a music
recording. Endpoint loopback cannot measure analogue hiss or room sound.
"""
import argparse
import concurrent.futures
import copy
import json
import math
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from audio_capture import sc
from windows_audio import _com_scope, WindowsAudioController
from audio_dsp import clean_profile
import numpy as np

BASE = "http://127.0.0.1:5000"
RATE = 48000


def api(path, data=None):
    request = urllib.request.Request(BASE + path, data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def dbfs(value):
    return round(20 * math.log10(max(float(value), 1e-12)), 3)


def capture(endpoint_id, seconds, ready):
    with _com_scope():
        microphone = sc.get_microphone(id=endpoint_id, include_loopback=True)
        with microphone.recorder(samplerate=RATE, channels=2, blocksize=4800) as recorder:
            ready.set()
            data = recorder.record(numframes=int(seconds * RATE))[RATE:]
        # Coherent 1 kHz component plus total RMS and peak, per channel.
        oscillator = np.exp(-2j * np.pi * 1000 * np.arange(len(data)) / RATE)
        tone = np.abs(np.mean(data * oscillator[:, None], axis=0)) * math.sqrt(2)
        return {"rms_dbfs": [dbfs(x) for x in np.sqrt(np.mean(data ** 2, axis=0))],
                "tone_dbfs": [dbfs(x) for x in tone], "peak": float(np.max(np.abs(data)))}


def measure(roles, cable_id, silent=False):
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(roles)) as pool:
        events = {role: threading.Event() for role in roles}
        jobs = {role: pool.submit(capture, endpoint, 2.5, events[role]) for role, endpoint in roles.items()}
        for event in events.values():
            if not event.wait(10):
                raise RuntimeError("A loopback recorder did not start")
        with _com_scope():
            cable = sc.get_speaker(cable_id)
            t = np.arange(RATE * 3, dtype=np.float32) / RATE
            signal = np.zeros_like(t) if silent else .01 * np.sin(2 * np.pi * 1000 * t)
            with cable.player(samplerate=RATE, channels=2, blocksize=480) as player:
                player.play(np.column_stack((signal, signal)))
        return {role: job.result(timeout=15) for role, job in jobs.items()}


def checkpoint(report):
    target = ROOT / "audio_verification.json"
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    temporary.replace(target)


def soak(seconds, cable_id, report):
    start = api("/api/sound/status")["router"]
    samples = []
    failures = []
    started = time.monotonic()
    with _com_scope(), sc.get_speaker(cable_id).player(samplerate=RATE, channels=2, blocksize=480) as player:
        for n in range(seconds):
            t = (np.arange(RATE, dtype=np.float32) + n * RATE) / RATE
            # Quiet chord + bass pulse + treble: broadband musical stress signal.
            chord = sum(np.sin(2*np.pi*f*t) for f in (110, 220, 277.18, 329.63, 440, 1000, 4000))
            envelope = .5 + .5*np.sin(2*np.pi*2*t)**2
            x = (.002 * chord * envelope).astype(np.float32)
            player.play(np.column_stack((x, x)))
            if n % 10 == 0:
                state = api("/api/sound/status")["router"]
                samples.append({"second": n, "router": state})
                if not state["running"] or state["error"]:
                    failures.append({"second": n, "error": state["error"]})
                report["soak"] = {"signal": "quiet synthetic musical stress signal; no human listening",
                                  "requested_seconds": seconds, "elapsed_seconds": round(time.monotonic()-started, 2),
                                  "start": start, "end": state, "failures": failures, "samples": samples,
                                  "completed": False}
                checkpoint(report)
                print(f"soak {n}/{seconds}s, running={state['running']}", flush=True)
    final = api("/api/sound/status")["router"]
    return {"signal": "quiet synthetic musical stress signal; no human listening", "requested_seconds": seconds,
            "elapsed_seconds": round(time.monotonic()-started, 2), "start": start, "end": final,
            "failures": failures, "samples": samples, "completed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--soak", type=int, default=0)
    arguments = parser.parse_args()
    original = api("/api/config")
    state = api("/api/sound/status")
    if not state["router"]["running"] or state["routing_mode"] != "dual":
        raise RuntimeError("Apply Dual output routing before running real-path verification")
    roles = state["roles"]
    cable_id = state["router"]["vb_cable"]["cable_render"]["id"]
    windows = WindowsAudioController()
    cable_before = windows.get_device(cable_id)
    report = {"timestamp_utc": datetime.now(timezone.utc).isoformat(),
              "scope": "digital physical-endpoint WASAPI loopback, not acoustic output",
              "acoustic_noise": "Unverified: no microphone or human listening", "roles": roles,
              "completed": False, "restoration_errors": []}
    flat = clean_profile({"enabled": True, "clipping_protection": False})
    checkpoint(report)
    try:
        for endpoint_id in roles.values():
            api("/api/sound/dsp", {"device_id": endpoint_id, "profile": flat})
            for action, value in (("volume", 100), ("mute", False), ("gain_trim", 0), ("balance", 0)):
                api("/api/sound/device", {"device_id": endpoint_id, "action": action, "value": value})
        report["silence"] = measure(roles, cable_id, silent=True)
        checkpoint(report)
        report["flat"] = measure(roles, cable_id)
        checkpoint(report)
        boosted = copy.deepcopy(flat)
        boosted["bands"][5] = -12
        report["eq"] = {}
        for role, endpoint_id in roles.items():
            api("/api/sound/dsp", {"device_id": endpoint_id, "profile": boosted})
            measured = measure(roles, cable_id)
            report["eq"][role] = {"band": "1 kHz", "requested_db": -12, "outputs": measured,
                "change_db": {r: round(measured[r]["tone_dbfs"][0]-report["flat"][r]["tone_dbfs"][0], 3) for r in roles}}
            checkpoint(report)
            api("/api/sound/dsp", {"device_id": endpoint_id, "profile": flat})
        report["volume"] = {}
        for role, endpoint_id in roles.items():
            api("/api/sound/device", {"device_id": endpoint_id, "action": "volume", "value": 25})
            report["volume"][role] = measure(roles, cable_id)
            checkpoint(report)
            api("/api/sound/device", {"device_id": endpoint_id, "action": "volume", "value": 100})
        report["mute"] = {}
        for role, endpoint_id in roles.items():
            api("/api/sound/device", {"device_id": endpoint_id, "action": "mute", "value": True})
            report["mute"][role] = measure(roles, cable_id)
            checkpoint(report)
            api("/api/sound/device", {"device_id": endpoint_id, "action": "mute", "value": False})
        windows.set_volume(cable_id, 50)
        report["cable_volume_50"] = measure(roles, cable_id)
        checkpoint(report)
        windows.set_volume(cable_id, cable_before["volume"])
        if arguments.soak:
            report["soak"] = soak(arguments.soak, cable_id, report)
        report["completed"] = True
        report["passed"] = not report.get("soak", {}).get("failures")
    except Exception as exc:
        report["test_error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        def restore(action, description):
            try:
                action()
            except Exception as exc:
                report["restoration_errors"].append(f"{description}: {type(exc).__name__}: {exc}")

        restore(lambda: windows.set_volume(cable_id, cable_before["volume"]), "CABLE Input volume")
        for endpoint_id in roles.values():
            restore(lambda endpoint_id=endpoint_id: api("/api/sound/dsp", {"device_id": endpoint_id,
                    "profile": original.get("audio_dsp_profiles", {}).get(endpoint_id, {})}),
                    f"{endpoint_id} DSP profile")
            control = original.get("audio_route_controls", {}).get(endpoint_id, {})
            for action, value in (("volume", control.get("volume", 100)), ("mute", control.get("mute", False)),
                                  ("gain_trim", control.get("gain_trim_db", 0)), ("balance", control.get("balance", 0))):
                restore(lambda endpoint_id=endpoint_id, action=action, value=value: api("/api/sound/device",
                        {"device_id": endpoint_id, "action": action, "value": value}),
                        f"{endpoint_id} {action}")
        if report["restoration_errors"]:
            report["passed"] = False
        checkpoint(report)
        print(json.dumps({key:value for key,value in report.items() if key != "soak"}, indent=2), flush=True)
        if "soak" in report:
            print("soak", report["soak"]["elapsed_seconds"], "seconds; failures", report["soak"]["failures"])


if __name__ == "__main__":
    main()
