"""Audio data-path, startup rollback and honest capability regressions."""
import copy
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from audio_router import (OutputDSP, OutputWorker, AudioRing, DualOutputRouter, QuietPauseGuard,
                          SAMPLE_RATE, BLOCK_SIZE, stream_error, TARGET_BUFFER_FRAMES)
from audio_dsp import EqualizerAPOController, clean_profile
from audio_recovery import RoutingRecovery
from windows_audio import WindowsAudioController, scalar_to_master_gain


class DataPathRegressions(unittest.TestCase):
    def test_movement_alternates_left_right_without_boost_and_off_is_stereo(self):
        x=np.full((SAMPLE_RATE*4,2),.03,dtype=np.float32)
        dsp=OutputDSP({"enabled":True,"movement":True,"movement_speed":.25,"movement_depth":1}, {})
        out=np.concatenate([dsp.process(b) for b in np.split(x,400)])
        self.assertLess(out[SAMPLE_RATE,0],1e-7)
        self.assertAlmostEqual(float(out[SAMPLE_RATE,1]),.03,places=6)
        self.assertLess(out[SAMPLE_RATE*3,1],1e-7)
        self.assertAlmostEqual(float(out[SAMPLE_RATE*3,0]),.03,places=6)
        self.assertLessEqual(float(np.max(out)),.030001)
        self.assertLess(float(abs(np.diff(out,axis=0)).max()),.00001)
        dsp.profile["movement"]=False
        np.testing.assert_allclose(dsp.process(x[:480]),x[:480])

    def test_quiet_pause_guard_removes_residue_and_resumes_without_jump(self):
        guard=QuietPauseGuard()
        residue=np.full((480,2),1e-6,dtype=np.float32)
        for _ in range(100):out=guard.process(residue)
        np.testing.assert_array_equal(out,np.zeros_like(out))
        signal=np.full((480,2),.03,dtype=np.float32)
        out=guard.process(signal)
        self.assertEqual(out[0,0],0)
        self.assertAlmostEqual(float(out[-1,0]),.03,places=6)
        self.assertLess(float(abs(np.diff(out,axis=0)).max()),.0004)
        for _ in range(100):guard.process(residue)
        self.assertEqual(guard.gain,0)
        guard.process(residue,enabled=False)
        np.testing.assert_allclose(guard.process(residue,enabled=False),residue)

    def test_quiet_pause_preserves_audible_quiet_music_and_delay_tails(self):
        guard=QuietPauseGuard()
        music=np.full((480,2),.0001,dtype=np.float32)
        for _ in range(100):np.testing.assert_array_equal(guard.process(music),music)
        guard.process(np.zeros((480*50,2),dtype=np.float32))
        np.testing.assert_array_equal(guard.process(music),music)

    def test_movement_profile_roundtrip_is_finite_and_clamped(self):
        profile=clean_profile({"movement":True,"movement_speed":4,"movement_depth":4,"quiet_pauses":False})
        self.assertTrue(profile["movement"])
        self.assertEqual(profile["movement_speed"],1)
        self.assertEqual(profile["movement_depth"],1)
        self.assertFalse(profile["quiet_pauses"])
        with self.assertRaises(ValueError):clean_profile({"movement_speed":float('nan')})

    def test_eq_output_is_c_interleaved_and_input_unchanged(self):
        rng = np.random.default_rng(15)
        source = np.asfortranarray(rng.normal(0, .02, (480, 2)).astype("float32"))
        original = source.copy()
        output = OutputDSP({"enabled": True, "bands": [6]*10, "mono": True}, {"volume": 40}).process(source)
        self.assertTrue(output.flags.c_contiguous)
        self.assertEqual(output.dtype, np.dtype("float32"))
        np.testing.assert_array_equal(source, original)

    def test_flat_full_power_is_unity_and_second_output_cannot_modify_first(self):
        source = np.full((480, 2), .03, dtype="float32")
        primary = OutputDSP({}, {"volume": 100})
        secondary = OutputDSP({}, {"volume": 25})
        np.testing.assert_allclose(primary.process(source), source, atol=1e-7)
        np.testing.assert_allclose(secondary.process(source), source*.25, atol=1e-7)
        np.testing.assert_allclose(primary.process(source), source, atol=1e-7)

    def test_balance_and_trim_are_per_output_digital_controls(self):
        x = np.full((480, 2), .01, dtype="float32")
        out = OutputDSP({}, {"balance": 100, "gain_trim_db": 6}).process(x)
        self.assertEqual(float(np.max(out[:, 0])), 0)
        np.testing.assert_allclose(out[:, 1], .01*10**(6/20), rtol=1e-5)

    def test_disabled_profile_bypasses_mono_delay_and_eq(self):
        x = np.zeros((480, 2), dtype="float32")
        x[:, 0] = .03
        dsp = OutputDSP({"enabled": False, "mono": True, "delay_ms": 200,
                         "preamp": -20, "bands": [12]*10, "limiter": True}, {})
        np.testing.assert_allclose(dsp.process(x), x)

    def test_soft_limiter_unity_for_quiet_tones_and_bounded_for_overload(self):
        dsp = OutputDSP({"enabled": True, "limiter": True, "clipping_protection": False}, {})
        x = np.full((480, 2), .05, dtype="float32")
        np.testing.assert_allclose(dsp.process(x), x)
        dsp = OutputDSP({"enabled": True, "limiter": True, "preamp": 12, "clipping_protection": False}, {})
        self.assertLessEqual(np.abs(dsp.process(np.ones((480, 2), dtype="float32"))).max(), 1)

    def test_silence_does_not_increment_ring_underrun(self):
        ring = AudioRing()
        ring.push(np.zeros((TARGET_BUFFER_FRAMES+960, 2), dtype="float32"))
        np.testing.assert_array_equal(ring.read_resampled(480), np.zeros((480, 2)))
        self.assertEqual(ring.underruns, 0)

    def test_volume_change_ramps_without_resetting_delay_or_eq_state(self):
        dsp = OutputDSP({"enabled": True, "delay_ms": 10}, {})
        dsp.process(np.ones((480, 2), dtype="float32")*.01)
        delay = dsp.delay.copy()
        dsp.control["volume"] = 0
        dsp.process(np.ones((480, 2), dtype="float32")*.01)
        self.assertTrue(np.any(delay))
        self.assertEqual(dsp.current_gains[0], 0)

    def test_portaudio_hresult_is_retained_with_actionable_fix(self):
        exc = RuntimeError("Error opening OutputStream", -9999, (13, -2004287478, "Device in use"))
        detail = stream_error(exc, "speaker output", "Realtek")
        self.assertEqual(detail["hresult"], "0x8889000A")
        self.assertEqual(detail["portaudio_code"], -9999)
        self.assertIn("exclusive", detail["suggested_fix"])
        self.assertFalse(stream_error(ValueError("data must be C-contiguous"), "write", "x")["retryable"])

    def test_stable_id_resolution_ignores_duplicate_names_and_changed_indices(self):
        inventory = {"wasapi_outputs": [{"id": "A", "name": "Speakers", "index": 9},
                                         {"id": "B", "name": "Speakers", "index": 3}]}
        self.assertEqual(DualOutputRouter._output_index("B", inventory), 3)
        self.assertIsNone(DualOutputRouter._output_index("Speakers", inventory))

    def test_saved_disconnected_endpoint_is_not_replaced_by_hdmi_or_cable(self):
        windows = WindowsAudioController()
        with patch.object(windows, "list_outputs", return_value={"default_id":"cable", "devices":[
                {"id":"cable", "name":"CABLE Input", "active":True},
                {"id":"hdmi", "name":"HDMI", "active":True}]}):
            self.assertEqual(windows.detect_roles({"speaker":"saved-a", "amplifier":"saved-b"}),
                             {"speaker":"saved-a", "amplifier":"saved-b"})


class APORecoveryRegressions(unittest.TestCase):
    def test_auto_recovery_preserves_later_unrelated_main_file_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/"config.txt").write_text("Include: personal.txt\n",encoding="utf-8")
            apo=EqualizerAPOController()
            with patch.object(apo,"config_dir",return_value=root):
                snapshot=apo.snapshot()
                apo.apply({"A":{"enabled":True}})
                with (root/"config.txt").open("a",encoding="utf-8") as handle:
                    handle.write("Include: added-while-routing.txt\n")
                apo.restore_snapshot(snapshot,preserve_unrelated=True)
                restored=(root/"config.txt").read_text()
                self.assertIn("personal.txt",restored)
                self.assertIn("added-while-routing.txt",restored)
                self.assertNotIn("Include: asif-lighting-control.txt",restored)

    def test_backups_preserve_unrelated_bytes_and_restore_generated_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = b"# unrelated\r\nInclude: personal.txt\r\n"
            (root/"config.txt").write_bytes(original)
            (root/"asif-lighting-control.txt").write_bytes(b"# original generated\r\n")
            apo = EqualizerAPOController()
            with patch.object(apo, "config_dir", return_value=root):
                name = apo.backup()
                apo.apply({"A": {"enabled":True}})
                self.assertIn("personal.txt", (root/"config.txt").read_text())
                apo.restore(name)
                self.assertEqual((root/"config.txt").read_bytes(), original)
                self.assertEqual((root/"asif-lighting-control.txt").read_bytes(), b"# original generated\r\n")

    def test_recovery_journal_precedes_changes_and_survives_restore_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            windows, apo = MagicMock(), MagicMock()
            windows.list_outputs.return_value = {"available":True,"default_id":"cable"}
            windows.get_device.return_value = {"id":"A","volume":64,"mute":False,"balance":0}
            windows.stereo_mix_listen.return_value = {"available":True,"device_id":"mix","enabled":True}
            apo.snapshot.return_value = {"installed":False}
            recovery = RoutingRecovery(Path(directory)/"recovery.json", windows, apo)
            snapshot = recovery.prepare(["A"])
            self.assertTrue(recovery.path.exists())
            self.assertTrue(snapshot["listen"]["enabled"])
            windows.restore_endpoints.side_effect = RuntimeError("unplugged")
            self.assertIn("unplugged", recovery.restore()[0])
            self.assertTrue(recovery.path.exists())
            windows.restore_endpoints.side_effect = None
            self.assertEqual(recovery.restore(), [])
            self.assertFalse(recovery.path.exists())


class RoutingTransactionRegressions(unittest.TestCase):
    def setUp(self):
        import app_v2
        self.app = app_v2
        self.before = app_v2.config
        app_v2.config = copy.deepcopy(app_v2.DEFAULT_CONFIG)
        app_v2.config["audio_output_roles"] = {"speaker":"A","amplifier":"B"}
        self.client = app_v2.app.test_client()
        self.patches = [patch.object(app_v2, "save_config"), patch.object(app_v2,"windows_audio"),
                        patch.object(app_v2,"audio_router"), patch.object(app_v2,"equalizer_apo"),
                        patch.object(app_v2,"routing_recovery"),patch.object(app_v2,"idle_output_mute")]
        self.save, self.windows, self.router, self.apo, self.recovery, self.idle = [p.start() for p in self.patches]
        self.windows.list_outputs.return_value = {"available":True,"default_id":"cable","devices":[
            {"id":"A","name":"Speakers","active":True},{"id":"B","name":"Front","active":True}]}
        self.windows.detect_roles.return_value = {"speaker":"A","amplifier":"B"}
        self.router.devices.return_value = {"vb_cable_installed":True,"cable_render":{"id":"cable"}}
        self.router.status.return_value = {"running":False,"error":"write failure"}
        self.router.starting = False
        self.router.start.return_value = {"running":True}
        self.apo.config_dir.return_value = None
        self.windows.stereo_mix_listen.return_value = {"available":True,"enabled":False}
        self.windows.default_roles.return_value = {"eConsole":"cable","eMultimedia":"cable","eCommunications":"cable"}
        self.recovery.restore.return_value = []
        self.idle.status.return_value = {"muted_outputs":[],"error":None}

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.app.config = self.before
        self.app.owns_audio_session = False

    def test_listener_disabled_before_router_and_levels_reserved_after_success(self):
        events = []
        self.recovery.prepare.side_effect = lambda ids:events.append("backup")
        self.windows.stereo_mix_listen.side_effect = lambda enabled=None: events.append("listen") or {}
        self.router.start.side_effect = lambda *a:events.append("start") or {"running":True}
        self.windows.reserve_router_endpoints.side_effect = lambda ids:events.append("levels")
        self.app.apply_audio_routing("dual")
        self.assertLess(events.index("backup"), events.index("listen"))
        self.assertLess(events.index("listen"), events.index("start"))
        self.assertLess(events.index("start"), events.index("levels"))

    def test_start_failure_returns_409_original_reason_and_restores(self):
        self.router.start.return_value = {"running":False,"error":"data must be C-contiguous"}
        response = self.client.post("/api/sound/routing",json={"mode":"dual"})
        self.assertEqual(response.status_code,409)
        self.assertIn("C-contiguous",response.get_json()["error"])
        self.recovery.restore.assert_called_once()
        self.windows.reserve_router_endpoints.assert_not_called()
        self.assertEqual(self.app.config["audio_routing_mode"],"legacy")

    def test_duplicate_endpoints_rejected_before_windows_mutation(self):
        self.windows.detect_roles.return_value = {"speaker":"A","amplifier":"A"}
        with self.assertRaisesRegex(Exception,"distinct"):
            self.app.apply_audio_routing("dual")
        self.recovery.prepare.assert_not_called()

    def test_digital_balance_does_not_change_windows_endpoint(self):
        self.app.config["audio_routing_mode"]="dual"
        response=self.client.post("/api/sound/device",json={"device_id":"B","action":"balance","value":70})
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.app.config["audio_route_controls"]["B"]["balance"],70)
        self.windows.set_balance.assert_not_called()

    def test_disconnected_saved_output_keeps_editable_digital_settings(self):
        self.app.config["audio_routing_mode"]="dual"
        self.windows.list_outputs.return_value={"available":True,"default_id":"cable","devices":[
            {"id":"A","name":"Speakers","active":True}]}
        response=self.client.post("/api/sound/device",json={"device_id":"B","action":"volume","value":65})
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.app.config["audio_route_controls"]["B"]["volume"],65)
        response=self.client.post("/api/sound/dsp",json={"device_id":"B","profile":{"enabled":True}})
        self.assertEqual(response.status_code,200)
        self.assertFalse(response.get_json()["applied"])
        self.assertTrue(self.app.config["audio_dsp_profiles"]["B"]["enabled"])

    def test_device_loss_restores_journal_and_selects_playable_fallback(self):
        self.app.config["audio_routing_mode"]="dual"
        self.recovery.load.return_value={"saved":True}
        self.windows.list_outputs.return_value={"available":True,"default_id":"cable","devices":[
            {"id":"cable","name":"CABLE Input","active":True,"is_default":True},
            {"id":"A","name":"Speakers","active":True,"is_default":False},
            {"id":"B","name":"Front","active":False,"is_default":False}]}
        self.app.recover_audio_safety("Front output disconnected")
        self.recovery.restore.assert_called_once()
        self.windows.set_default.assert_called_once_with("A")
        self.assertEqual(self.app.config["audio_safety_default_restore"]["original_id"],"cable")
        self.assertEqual(self.app.config["audio_routing_mode"],"dual")

    def test_missing_front_output_refuses_one_click_before_changing_default(self):
        self.windows.list_outputs.return_value={"available":True,"default_id":"A","devices":[
            {"id":"A","name":"Speakers","active":True,"is_default":True},
            {"id":"cable","name":"CABLE Input","active":True,"is_default":False}]}
        response=self.client.post("/api/sound/dual-sound",json={"enabled":True})
        self.assertEqual(response.status_code,409)
        self.assertIn("Amplifier (front port)",response.get_json()["error"])
        self.windows.set_default.assert_not_called()
        self.recovery.prepare.assert_not_called()

    def test_silent_cable_default_is_moved_to_rear_without_changing_levels(self):
        self.app.config["audio_routing_mode"]="dual"
        self.windows.list_outputs.return_value={"available":True,"default_id":"cable","devices":[
            {"id":"cable","name":"CABLE Input","active":True,"is_default":True},
            {"id":"A","name":"Speakers","active":True,"is_default":False}]}
        self.router.starting=False
        self.router.status.return_value={"running":False}
        self.assertTrue(self.app.ensure_playable_default())
        self.windows.set_default.assert_called_once_with("A")
        self.windows.set_volume.assert_not_called()
        self.assertEqual(self.app.config["audio_safety_default_restore"]["original_id"],"cable")

    def test_one_click_switches_windows_default_before_routing_and_saves_undo(self):
        self.windows.default_roles.return_value={"eConsole":"A","eMultimedia":"A","eCommunications":"A"}
        events=[]
        self.windows.set_default.side_effect=lambda _:events.append("default")
        self.recovery.prepare.side_effect=lambda _:events.append("backup")
        self.router.start.side_effect=lambda *a:events.append("start") or {"running":True}
        response=self.client.post("/api/sound/dual-sound",json={"enabled":True})
        self.assertEqual(response.status_code,200)
        self.assertLess(events.index("default"),events.index("backup"))
        self.assertLess(events.index("backup"),events.index("start"))
        self.assertEqual(self.app.config["audio_dual_previous_defaults"]["eConsole"],"A")
        self.assertNotIn("audio_dual_pending_defaults",self.app.config)

    def test_one_click_failure_restores_all_previous_default_roles(self):
        previous={"eConsole":"A","eMultimedia":"A","eCommunications":"A"}
        self.windows.default_roles.return_value=previous
        self.router.start.return_value={"running":False,"error":"open failed"}
        response=self.client.post("/api/sound/dual-sound",json={"enabled":True})
        self.assertEqual(response.status_code,409)
        self.assertIn("open failed",response.get_json()["error"])
        self.windows.restore_defaults.assert_called_once_with(previous)
        self.assertNotIn("audio_dual_previous_defaults",self.app.config)
        self.assertNotIn("audio_dual_pending_defaults",self.app.config)

    def test_website_master_controls_cable_not_physical_outputs(self):
        self.app.config["audio_routing_mode"]="dual"
        self.router.status.return_value={"running":True}
        self.router.master_gain=0
        self.windows.endpoint_gain_state.return_value={"volume":0,"mute":False,"gain":0}
        response=self.client.post("/api/sound/master",json={"value":0})
        self.assertEqual(response.status_code,200)
        self.windows.set_volume.assert_called_once_with("cable",0,event_context=self.app.APP_VOLUME_CONTEXT)
        self.windows.set_master.assert_not_called()
        self.router.set_master.assert_called_once_with(0,False,gain=0)

    def test_master_gain_perceptual_unity_and_mute(self):
        self.assertEqual(scalar_to_master_gain(0.0, False, -96.0), 0.0)
        self.assertEqual(scalar_to_master_gain(1.0, False, 0.0), 1.0)
        self.assertEqual(scalar_to_master_gain(1.0, False, 6.0), 1.0)  # never boosted
        self.assertEqual(scalar_to_master_gain(1.0, True, 0.0), 0.0)
        mid = scalar_to_master_gain(0.5, False, -10.51)
        self.assertAlmostEqual(mid, 10 ** (-10.51 / 20.0), places=5)
        self.assertLess(mid, 0.5)  # perceptual log curve < linear 0.5

    def test_master_endpoint_sync_preserves_individual_trims(self):
        self.app.config["audio_routing_mode"] = "dual"
        self.router.status.return_value={"running":True}
        self.app.config["audio_route_controls"] = {
            "A": {"volume": 100.0, "mute": False, "gain_trim_db": 0.0, "balance": 0.0},
            "B": {"volume": 35.0, "mute": False, "gain_trim_db": 2.0, "balance": 0.0},
        }
        self.router.devices.return_value = {"vb_cable_installed": True, "cable_render": {"id": "cable"}}
        self.router.master_gain = 0.202
        self.windows.endpoint_gain_state.return_value = {"volume": 40.0, "mute": False, "gain": 0.202}
        resp = self.client.post("/api/sound/master", json={"value": 40})
        self.assertEqual(resp.status_code, 200)
        self.windows.set_volume.assert_called_once()
        self.router.set_master.assert_called_once_with(40.0, False, gain=0.202)
        # Per-output trims are NOT clobbered
        self.assertEqual(self.app.config["audio_route_controls"]["A"]["volume"], 100.0)
        self.assertEqual(self.app.config["audio_route_controls"]["B"]["volume"], 35.0)

    def test_status_handles_missing_cable_render_and_warns_non_cable_default(self):
        self.app.config["audio_routing_mode"] = "dual"
        self.apo.metadata.return_value = {}
        self.apo.status.return_value = {}
        self.router.status.return_value = {"running": False, "vb_cable": {"vb_cable_installed": False, "cable_render": None}}
        resp = self.client.get("/api/sound/status")
        self.assertEqual(resp.status_code, 200)
        self.router.status.return_value = {
            "running": True,
            "vb_cable": {"vb_cable_installed": True, "cable_render": {"id": "cable"}},
            "outputs": {},
        }
        self.windows.list_outputs.return_value = {
            "available": True, "default_id": "A",
            "devices": [
                {"id": "A", "name": "Speakers", "active": True, "volume": 100, "mute": False, "balance": 0},
                {"id": "cable", "name": "CABLE Input", "active": True, "volume": 65, "mute": False, "balance": 0},
            ],
        }
        resp2 = self.client.get("/api/sound/status")
        self.assertEqual(resp2.status_code, 200)
        payload = resp2.get_json()
        self.assertFalse(payload["default_is_cable"])
        self.assertIn("CABLE Input", payload["default_warning"])
        self.assertEqual(payload["master_volume"], 65)

    def test_ring_drift_correction_is_phase_continuous_without_spikes(self):
        for target_delta in (-700, 700):
            ring = AudioRing()
            total = TARGET_BUFFER_FRAMES + BLOCK_SIZE * 25
            t = np.arange(total, dtype=np.float64) / SAMPLE_RATE
            sine = (0.5 * np.sin(2 * np.pi * 1000.0 * t)).astype(np.float32)
            stereo = np.column_stack((sine, sine))
            for i in range(0, len(stereo), BLOCK_SIZE):
                ring.push(stereo[i:i + BLOCK_SIZE])
            if target_delta < 0:
                while ring.frames > TARGET_BUFFER_FRAMES + target_delta:
                    ring.read_resampled(BLOCK_SIZE)
            else:
                extra_t = (np.arange(1000, dtype=np.float64) + total) / SAMPLE_RATE
                extra = (0.5 * np.sin(2 * np.pi * 1000.0 * extra_t)).astype(np.float32)
                ring.push(np.column_stack((extra, extra)))
            blocks = [ring.read_resampled(BLOCK_SIZE) for _ in range(15)]
            out = np.concatenate(blocks, axis=0)
            diffs = np.abs(np.diff(out[:, 0]))
            expected = 0.5 * 2 * math.pi * 1000.0 / SAMPLE_RATE
            self.assertLessEqual(float(diffs.max()), expected * 1.05)

    def test_worker_recovers_in_place_after_device_invalidation(self):
        stop = threading.Event()
        worker = OutputWorker("amplifier", 0, "Front", {}, {}, stop)
        opens = {"n": 0}
        inv_exc = RuntimeError("Unanticipated host error", -9999, (2, -2004287484, "AUDCLNT_E_DEVICE_INVALIDATED"))

        class FakeStream:
            def __init__(self, fail_on_write):
                self.fail_on_write = fail_on_write
                self.writes = 0
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def write(self, data):
                self.writes += 1
                if self.fail_on_write and self.writes == 2:
                    raise inv_exc
                if self.writes >= 4 and opens["n"] >= 2:
                    stop.set()
                return False

        def fake_output_stream(**kw):
            opens["n"] += 1
            return FakeStream(fail_on_write=(opens["n"] == 1))

        with patch("audio_router._com_scope"), patch("audio_router.sd.OutputStream", side_effect=fake_output_stream):
            worker.start()
            worker.thread.join(timeout=3.0)
        self.assertGreaterEqual(opens["n"], 2)
        self.assertEqual(worker.recoveries, 1)
        self.assertIsNone(worker.error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
