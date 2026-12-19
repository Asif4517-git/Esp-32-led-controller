"""Regression tests for real Windows sound-control and DSP integration."""

import json
import math
import tempfile
import unittest

import numpy as np
from pathlib import Path
from unittest.mock import patch

from audio_dsp import EqualizerAPOController, EQ_FREQUENCIES, clean_profile
from audio_router import OutputDSP, AudioRing, SAMPLE_RATE, BLOCK_SIZE, DualOutputRouter
from windows_audio import WindowsAudioController


class DirectRouterDSPTests(unittest.TestCase):
    @staticmethod
    def tone(frequency, seconds=1.5, amplitude=0.05):
        t = np.arange(int(SAMPLE_RATE * seconds), dtype=np.float32) / SAMPLE_RATE
        mono = amplitude * np.sin(2 * np.pi * frequency * t)
        return np.column_stack((mono, mono)).astype(np.float32)

    @staticmethod
    def steady_rms(dsp, samples):
        pieces = []
        for start in range(0, len(samples), BLOCK_SIZE):
            block = samples[start:start + BLOCK_SIZE]
            if len(block) == BLOCK_SIZE:
                pieces.append(dsp.process(block))
        out = np.concatenate(pieces, axis=0)[SAMPLE_RATE // 2:]
        return float(np.sqrt(np.mean(out ** 2)))

    def test_ten_db_band_boost_measures_real_gain(self):
        base = clean_profile({"enabled": True, "clipping_protection": False})
        boosted = dict(base)
        boosted["bands"] = list(base["bands"])
        boosted["bands"][5] = 10.0
        tone = self.tone(1000)
        before = self.steady_rms(OutputDSP(base, {}), tone)
        after = self.steady_rms(OutputDSP(boosted, {}), tone)
        measured_db = 20 * math.log10(after / before)
        self.assertGreater(measured_db, 8.5)
        self.assertLess(measured_db, 11.5)

    def test_independent_volume_and_mute(self):
        tone = self.tone(440, seconds=.5)
        loud = OutputDSP({}, {"volume": 100})
        quiet = OutputDSP({}, {"volume": 25})
        muted = OutputDSP({}, {"volume": 100, "mute": True})
        loud_rms = self.steady_rms(loud, np.tile(tone, (4, 1)))
        quiet_rms = self.steady_rms(quiet, np.tile(tone, (4, 1)))
        self.assertAlmostEqual(quiet_rms / loud_rms, .25, delta=.02)
        self.assertEqual(float(np.max(np.abs(muted.process(tone[:BLOCK_SIZE])))), 0.0)

    def test_delay_and_limiter_bounds(self):
        profile = clean_profile({"enabled": True, "delay_ms": 10, "limiter": True,
                                 "clipping_protection": False, "preamp": 12})
        impulse = np.zeros((BLOCK_SIZE * 2, 2), dtype=np.float32)
        impulse[0] = 1
        dsp = OutputDSP(profile, {})
        out = np.concatenate([dsp.process(impulse[:BLOCK_SIZE]),
                              dsp.process(impulse[BLOCK_SIZE:])])
        self.assertEqual(int(np.argmax(np.abs(out[:, 0]))), 480)
        self.assertLessEqual(float(np.max(np.abs(out))), 1.0)

    def test_ring_drift_correction_keeps_output_shape(self):
        ring = AudioRing()
        ring.push(np.ones((BLOCK_SIZE * 8, 2), dtype=np.float32))
        out = ring.read_resampled(BLOCK_SIZE)
        self.assertEqual(out.shape, (BLOCK_SIZE, 2))
        self.assertTrue(np.isfinite(out).all())

    def test_missing_vb_cable_refuses_to_start(self):
        router = DualOutputRouter()
        with patch.object(router, "devices", return_value={"available": True,
                "vb_cable_installed": False, "capture": None, "cable_render": None,
                "wasapi_outputs": [], "error": None}):
            status = router.start("dual", {}, {}, {}, {})
        self.assertFalse(status["running"])
        self.assertIn("VB-Cable", status["error"])


class EqualizerAPOTests(unittest.TestCase):
    def setUp(self):
        self.apo = EqualizerAPOController()
        self.device_id = "{0.0.0.00000000}.{251fa6b9-c686-4f09-901c-c05d2a7bacc1}"

    def test_profile_is_clamped_and_has_ten_bands(self):
        profile = clean_profile({"bands": [99] * 10, "delay_ms": 9999})
        self.assertEqual(len(profile["bands"]), len(EQ_FREQUENCIES))
        self.assertTrue(all(v == 12 for v in profile["bands"]))
        self.assertEqual(profile["delay_ms"], 500)

    def test_generated_config_targets_render_endpoint_and_real_filters(self):
        profile = clean_profile({
            "enabled": True, "bands": [1] * 10, "preamp": 2,
            "bass_boost": 3, "treble": 2, "delay_ms": 12,
            "mono": True, "clipping_protection": True,
        })
        text = self.apo.render({self.device_id: profile}, {self.device_id: "Speakers"})
        self.assertIn("Device: {251fa6b9-c686-4f09-901c-c05d2a7bacc1}", text)
        self.assertIn("GraphicEQ: 31 1.00", text)
        self.assertIn("Filter: ON LS Fc 120 Hz Gain 3.00 dB", text)
        self.assertIn("Filter: ON HS Fc 6000 Hz Gain 2.00 dB", text)
        self.assertIn("Copy: L=0.5*L+0.5*R", text)
        self.assertIn("Delay: 12.00 ms", text)
        self.assertNotIn("Device: Stereo Mix", text)

    def test_apply_installs_managed_include_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "config.txt").write_text("Preamp: 0 dB\n", encoding="utf-8")
            profile = clean_profile({"enabled": True})
            with patch.object(self.apo, "config_dir", return_value=path):
                result = self.apo.apply({self.device_id: profile})
            self.assertTrue(result["configured"])
            self.assertFalse(result["active"])
            self.assertFalse(result["applied"])
            self.assertIn("Include: asif-lighting-control.txt",
                          (path / "config.txt").read_text(encoding="utf-8"))
            self.assertTrue((path / "asif-lighting-control.txt").exists())


@unittest.skipUnless(WindowsAudioController().available, "Windows Core Audio only")
class CoreAudioReadOnlyTests(unittest.TestCase):
    def test_realtek_outputs_are_detected_without_writes(self):
        controller = WindowsAudioController()
        state = controller.list_outputs()
        self.assertTrue(state["available"])
        active_names = [d["name"] for d in state["devices"] if d["active"]]
        self.assertTrue(any("Realtek" in name for name in active_names))
        roles = controller.detect_roles()
        self.assertTrue(roles["speaker"])
        self.assertTrue(roles["amplifier"])
        self.assertNotEqual(roles["speaker"], roles["amplifier"])


class SoundAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app_v2
        cls.module = app_v2
        cls.original_config = app_v2.config
        cls.save_patcher = patch.object(app_v2, "save_config")
        cls.save_patcher.start()
        app_v2.config = dict(app_v2.DEFAULT_CONFIG)
        app_v2.config["audio_output_roles"] = {"speaker": None, "amplifier": None}
        app_v2.config["audio_dsp_profiles"] = {}
        cls.client = app_v2.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.module.sound_monitor.stop()
        cls.module.audio_router.stop()
        cls.module.config = cls.original_config
        cls.save_patcher.stop()

    def test_sound_page_renders(self):
        response = self.client.get("/sound")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Sound Settings", response.data)
        self.assertIn(b"Turn on dual sound", response.data)
        self.assertIn(b"Equalizer", response.data)

    def test_sound_status_reports_capabilities(self):
        response = self.client.get("/api/sound/status")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("outputs", payload)
        self.assertIn("dsp", payload)
        self.assertIn("loudness_normalization", payload["dsp"]["supported"])

    def test_invalid_device_action_is_rejected(self):
        response = self.client.post("/api/sound/device", json={
            "device_id": "missing", "action": "unknown", "value": 1,
        })
        self.assertEqual(response.status_code, 400)

    def test_direct_routing_refuses_missing_vb_cable_without_changing_mode(self):
        self.module.config["audio_routing_mode"] = "legacy"
        with patch.object(self.module.audio_router, "devices", return_value={
                "available": True, "vb_cable_installed": False,
                "capture": None, "cable_render": None, "wasapi_outputs": [], "error": None}):
            response = self.client.post("/api/sound/routing", json={"mode": "dual"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.module.config["audio_routing_mode"], "legacy")
        self.assertIn("VB-Cable", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
