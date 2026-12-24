import copy
import unittest
from unittest.mock import MagicMock, patch

import app_v2
from wled_ddp import DDPController


class VolumeLightTests(unittest.TestCase):
    def setUp(self):
        self.saved_config = app_v2.config
        app_v2.config = copy.deepcopy(app_v2.DEFAULT_CONFIG)
        app_v2.config.update(mode="performance", power_on=True)
        with app_v2._volume_light_lock:
            app_v2._volume_light.update(started=0.0, level=0.0)

    def tearDown(self):
        app_v2.config = self.saved_config

    def test_volume_controls_white_led_count_and_pulse_returns_to_mode(self):
        with patch.object(app_v2.time, "monotonic", return_value=100.0):
            app_v2.show_volume_light(40)
        level, blend, _ = app_v2.volume_light_state(100.2)
        self.assertEqual(level, 40)
        self.assertAlmostEqual(blend, 1.0)
        self.assertIsNone(app_v2.volume_light_state(101.11))

        with patch.object(app_v2.time, "monotonic", return_value=102.0):
            app_v2.show_volume_light(100)
        self.assertEqual(app_v2.volume_light_state(102.2)[0], 100)

    def test_eight_led_bar_uses_count_not_brightness(self):
        base = [(10, 20, 30)] * 8
        off = (0, 0, 0)
        white = (255, 255, 255)
        self.assertEqual(app_v2.volume_light_frame(base, 0, 1), [off] * 8)
        self.assertEqual(app_v2.volume_light_frame(base, 12.5, 1), [white] + [off] * 7)
        self.assertEqual(app_v2.volume_light_frame(base, 12.6, 1), [white] * 2 + [off] * 6)
        self.assertEqual(app_v2.volume_light_frame(base, 50, 1), [white] * 4 + [off] * 4)
        self.assertEqual(app_v2.volume_light_frame(base, 100, 1), [white] * 8)
        self.assertEqual(app_v2.volume_light_frame(base, 50, 0), base)

    def test_ddp_packet_contains_four_white_pixels_at_half_volume(self):
        controller = DDPController("127.0.0.1", led_count=8)
        controller._sock = MagicMock()
        frame = app_v2.volume_light_frame([(0, 0, 0)] * 8, 50, 1)
        self.assertEqual(controller.send_pixels(frame), (True, None))
        packet = controller._sock.sendto.call_args.args[0]
        self.assertEqual(packet[10:], bytes([255] * 12 + [0] * 12))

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
        self.assertEqual(app_v2.volume_light_state(300.2)[0], 75)


if __name__ == "__main__":
    unittest.main()
