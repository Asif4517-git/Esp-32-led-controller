import copy
import unittest
from unittest.mock import patch

import app_v2


class VolumeLightTests(unittest.TestCase):
    def setUp(self):
        self.saved_config = app_v2.config
        app_v2.config = copy.deepcopy(app_v2.DEFAULT_CONFIG)
        app_v2.config.update(mode="performance", power_on=True)
        with app_v2._volume_light_lock:
            app_v2._volume_light.update(started=0.0, level=0.0)

    def tearDown(self):
        app_v2.config = self.saved_config

    def test_volume_controls_white_level_and_pulse_returns_to_mode(self):
        with patch.object(app_v2.time, "monotonic", return_value=100.0):
            app_v2.show_volume_light(40)
        white, blend, _ = app_v2.volume_light_state(100.2)
        self.assertEqual(white, 102)
        self.assertAlmostEqual(blend, 1.0)
        self.assertIsNone(app_v2.volume_light_state(101.11))

        with patch.object(app_v2.time, "monotonic", return_value=102.0):
            app_v2.show_volume_light(100)
        self.assertEqual(app_v2.volume_light_state(102.2)[0], 255)

    def test_mute_off_and_ledfx_never_take_over_lights(self):
        with patch.object(app_v2.time, "monotonic", return_value=200.0):
            app_v2.show_volume_light(80, muted=True)
        self.assertEqual(app_v2.volume_light_state(200.2)[0], 0)
        app_v2.config["volume_light_enabled"] = False
        self.assertIsNone(app_v2.volume_light_state(200.2))
        app_v2.config["volume_light_enabled"] = True
        app_v2.config.update(mode="music", ledfx_enabled=True)
        with patch.object(app_v2.time, "monotonic", return_value=201.0):
            app_v2.show_volume_light(100)
        self.assertIsNone(app_v2.volume_light_state(201.2))

    def test_windows_volume_notification_queues_pulse_but_initial_read_does_not(self):
        with (patch.object(app_v2.audio_router, "set_master"),
              patch.object(app_v2, "_schedule_config_save"),
              patch.object(app_v2.time, "monotonic", return_value=300.0)):
            app_v2._on_windows_master_change(.25, False, .2, external=False)
            self.assertIsNone(app_v2.volume_light_state(300.2))
            app_v2._on_windows_master_change(.75, False, .6, external=True)
        self.assertEqual(app_v2.volume_light_state(300.2)[0], 191)


if __name__ == "__main__":
    unittest.main()
