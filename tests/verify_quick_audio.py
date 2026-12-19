"""Short, quiet, reversible real-path check of dual gain, master and EQ."""
import concurrent.futures
import copy
import json
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from verify_audio_path import ROOT, RATE, api, capture, measure, dbfs, sc, _com_scope, WindowsAudioController, clean_profile
import numpy as np


def direct(endpoint_id):
    ready = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(capture, endpoint_id, 2.5, ready)
        if not ready.wait(10):
            raise RuntimeError("Direct output recorder did not start")
        with _com_scope():
            t = np.arange(RATE * 3, dtype=np.float32) / RATE
            x = .005 * np.sin(2 * np.pi * 1000 * t)
            with sc.get_speaker(endpoint_id).player(samplerate=RATE, channels=2, blocksize=480) as player:
                player.play(np.column_stack((x, x)))
        return job.result(timeout=15)


def set_control(endpoint_id, action, value):
    api("/api/sound/device", {"device_id": endpoint_id, "action": action, "value": value})


def main():
    original = api("/api/config")
    status = api("/api/sound/status")
    if status["routing_mode"] != "dual" or not status["router"]["running"] or not status["default_is_cable"]:
        raise RuntimeError("Turn on dual sound before this quick test")
    roles = status["roles"]
    cable_id = status["router"]["vb_cable"]["cable_render"]["id"]
    measured_roles = dict(roles, source=status["router"]["vb_cable"]["capture"]["id"])
    windows = WindowsAudioController()
    cable_before = windows.get_device(cable_id)
    flat = clean_profile({"enabled": True, "clipping_protection": False})
    report = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "scope": "digital Windows playback signal at each output",
              "acoustic_noise": "Not measured; a person must listen at both jacks", "completed": False, "restore_errors": [],
              "master_observations": [status["master_volume"]]}
    target = ROOT / "audio_verification.json"

    def save():
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
        temporary.replace(target)

    save()
    try:
        api("/api/sound/master", {"value": 100, "mute": False})
        for endpoint_id in roles.values():
            api("/api/sound/dsp", {"device_id": endpoint_id, "profile": flat})
            for action, value in (("volume", 100), ("mute", False), ("gain_trim", 0), ("balance", 0)):
                set_control(endpoint_id, action, value)
        report["direct_alone"] = {role: direct(endpoint) for role, endpoint in roles.items()}
        save()
        report["both"] = measure(measured_roles, cable_id)
        report["master_observations"].append(api("/api/sound/status")["master_volume"])
        save()
        report["one_output"] = {}
        for role, endpoint in roles.items():
            other = next(value for key, value in roles.items() if key != role)
            set_control(other, "mute", True)
            report["one_output"][role] = measure(measured_roles, cable_id)
            report["master_observations"].append(api("/api/sound/status")["master_volume"])
            set_control(other, "mute", False)
            save()
        report["both_minus_one_db"] = {role: round((report["both"][role]["tone_dbfs"][0] - report["both"]["source"]["tone_dbfs"][0]) -
            (report["one_output"][role][role]["tone_dbfs"][0] - report["one_output"][role]["source"]["tone_dbfs"][0]), 3) for role in roles}
        report["comparison_valid"] = len(set(report["master_observations"])) == 1
        report["power_matching_within_half_db"] = report["comparison_valid"] and all(abs(db) <= .5 for db in report["both_minus_one_db"].values())
        report["both_minus_direct_db"] = {role: round(report["both"][role]["tone_dbfs"][0] -
            report["direct_alone"][role]["tone_dbfs"][0], 3) for role in roles}
        api("/api/sound/master", {"value": 0, "mute": False})
        time.sleep(.15)
        report["windows_volume_zero"] = measure(roles, cable_id)
        save()
        api("/api/sound/master", {"value": 100, "mute": True})
        time.sleep(.15)
        report["windows_muted"] = measure(roles, cable_id)
        save()
        api("/api/sound/master", {"value": 100, "mute": False})
        report["quiet_input_silence"] = measure(measured_roles, cable_id, silent=True)
        report["quiet_input_isolated"] = report["quiet_input_silence"]["source"]["rms_dbfs"][0] < -80
        save()
        report["eq_cut_1khz"] = {}
        for role, endpoint in roles.items():
            cut = copy.deepcopy(flat)
            cut["bands"][5] = -12
            api("/api/sound/dsp", {"device_id": endpoint, "profile": cut})
            report["eq_cut_1khz"][role] = measure(measured_roles, cable_id)
            api("/api/sound/dsp", {"device_id": endpoint, "profile": flat})
            save()
        report["eq_change_db"] = {role: {heard: round((report["eq_cut_1khz"][role][heard]["tone_dbfs"][0] -
            report["eq_cut_1khz"][role]["source"]["tone_dbfs"][0]) -
            (report["both"][heard]["tone_dbfs"][0] - report["both"]["source"]["tone_dbfs"][0]), 3) for heard in roles} for role in roles}
        report["completed"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        def restore(action, label):
            try:
                action()
            except Exception as exc:
                report["restore_errors"].append(f"{label}: {exc}")
        restore(lambda: api("/api/sound/master", {"value": cable_before["volume"], "mute": cable_before["mute"]}), "Windows volume")
        for endpoint in roles.values():
            restore(lambda endpoint=endpoint: api("/api/sound/dsp", {"device_id": endpoint,
                "profile": original.get("audio_dsp_profiles", {}).get(endpoint, {})}), f"{endpoint} EQ")
            control = original.get("audio_route_controls", {}).get(endpoint, {})
            for action, value in (("volume", control.get("volume", 100)), ("mute", control.get("mute", False)),
                                  ("gain_trim", control.get("gain_trim_db", 0)), ("balance", control.get("balance", 0))):
                restore(lambda endpoint=endpoint, action=action, value=value: set_control(endpoint, action, value),
                        f"{endpoint} {action}")
        save()
    print(json.dumps({key: value for key, value in report.items() if key in
          ("completed", "both_minus_one_db", "both_minus_direct_db", "eq_change_db", "windows_volume_zero", "windows_muted", "quiet_input_silence", "restore_errors", "error")}, indent=2))


if __name__ == "__main__":
    main()
