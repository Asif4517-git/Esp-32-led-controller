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
        animation = patch.object(app_v2, "_volume_light", app_v2.VolumeLightAnimation())
        animation.start()
        self.addCleanup(animation.stop)

    def tearDown(self):
        app_v2.config = self.saved_config

    def test_volume_controls_white_led_count_and_pulse_returns_to_mode(self):
        with patch.object(app_v2.time, "monotonic", return_value=100.0):
            app_v2.show_volume_light(40)
        fill, blend = app_v2.volume_light_state(100.2)
        self.assertEqual(fill, 4)
        self.assertAlmostEqual(blend, 1.0)
        self.assertIsNone(app_v2.volume_light_state(101.11))

        with patch.object(app_v2.time, "monotonic", return_value=102.0):
            app_v2.show_volume_light(100)
        self.assertEqual(app_v2.volume_light_state(102.2)[0], 8)

    def test_eight_led_bar_uses_count_not_brightness(self):
        base = [(10, 20, 30)] * 8
        off = (0, 0, 0)
        white = (255, 255, 255)
        self.assertEqual(app_v2.volume_light_frame(base, 0, 1), [off] * 8)
        self.assertEqual(app_v2.volume_light_frame(base, 1, 1), [white] + [off] * 7)
        self.assertEqual(app_v2.volume_light_frame(base, 2, 1), [white] * 2 + [off] * 6)
        self.assertEqual(app_v2.volume_light_frame(base, 4, 1), [white] * 4 + [off] * 4)
        self.assertEqual(app_v2.volume_light_frame(base, 8, 1), [white] * 8)
        self.assertEqual(app_v2.volume_light_frame(base, 4, 0), base)

    def test_repeated_volume_events_keep_the_bar_lit_and_only_fade_the_edge(self):
        animation = app_v2.VolumeLightAnimation()
        animation.update(2, 10.0)
        animation.update(2, 10.06)
        self.assertAlmostEqual(animation.sample(10.12)[1], 1)

        animation.update(3, 10.14)
        fill, opacity = animation.sample(10.20)
        frame = app_v2.volume_light_frame([(0, 0, 0)] * 8, fill, opacity)
        self.assertEqual(frame[:2], [(255, 255, 255)] * 2)
        self.assertTrue(0 < frame[2][0] < 255)
        self.assertEqual(frame[3:], [(0, 0, 0)] * 5)

        # Reverse direction mid-transition without a discontinuity.
        animation.update(2, 10.20)
        self.assertEqual(animation.sample(10.20), (fill, opacity))
        self.assertEqual(animation.sample(10.33), (2, 1))

        # A new change during fade-out continues from the visible brightness.
        before = animation.sample(11.1)
        animation.update(3, 11.1)
        self.assertEqual(animation.sample(11.1), before)
        self.assertEqual(animation.sample(11.24), (3, 1))

    def test_ddp_packet_contains_four_white_pixels_at_half_volume(self):
        controller = DDPController("127.0.0.1", led_count=8)
        controller._sock = MagicMock()
        frame = app_v2.volume_light_frame([(0, 0, 0)] * 8, 4, 1)
        self.assertEqual(controller.send_pixels(frame), (True, None))
        packet = controller._sock.sendto.call_args.args[0]
        self.assertEqual(packet[10:], bytes([255] * 12 + [0] * 12))

    def test_mute_toggle_and_ledfx_still_queue_the_bar(self):
        with patch.object(app_v2.time, "monotonic", return_value=200.0):
            app_v2.show_volume_light(80, muted=True)
        self.assertEqual(app_v2.volume_light_state(200.2)[0], 0)
        app_v2.config["volume_light_enabled"] = False
        self.assertIsNone(app_v2.volume_light_state(200.2))
        app_v2.config["volume_light_enabled"] = True
        app_v2.config.update(mode="music", ledfx_enabled=True)
        with patch.object(app_v2.time, "monotonic", return_value=201.0):
            app_v2.show_volume_light(100)
        self.assertEqual(app_v2.volume_light_state(201.2)[0], 8)
        app_v2.config.update(mode="off", power_on=False)
        with patch.object(app_v2.time, "monotonic", return_value=202.0):
            app_v2.show_volume_light(50)
        self.assertEqual(app_v2.volume_light_state(202.2)[0], 4)

    def test_ledfx_handoff_pauses_only_matching_virtual_then_restores_it(self):
        calls = []
        def api(host, method, path, body=None):
            calls.append((method, path, body))
            if path == "/api/devices":
                return {"devices": {
                    "ours": {"config": {"ip_address": "192.168.1.33"}},
                    "other": {"config": {"ip_address": "192.168.1.99"}}}}
            if path == "/api/virtuals":
                return {"virtuals": {
                    "bar": {"active": True, "segments": [["ours", 0, 7, False]]},
                    "unrelated": {"active": True, "segments": [["other", 0, 7, False]]}}}
            return {"status": "success"}
        handoff = app_v2.LedFxVolumeHandoff()
        with patch.object(app_v2.ledfx_panel, "call", side_effect=api), patch.object(app_v2, "save_config"):
            handoff.begin("http://127.0.0.1:8889", "192.168.1.33", 8)
            self.assertEqual(app_v2.config["volume_light_ledfx_restore"]["virtuals"], ["bar"])
            self.assertIn(("PUT", "/api/virtuals/bar", {"active": False}), calls)
            self.assertNotIn(("PUT", "/api/virtuals/unrelated", {"active": False}), calls)
            handoff.sender.release = MagicMock(return_value=(True, None))
            handoff.restore()
        self.assertIn(("PUT", "/api/virtuals/bar", {"active": True}), calls)
        self.assertNotIn("volume_light_ledfx_restore", app_v2.config)

    def test_interrupted_ledfx_handoff_restores_saved_virtual(self):
        app_v2.config["volume_light_ledfx_restore"] = {
            "host": "http://127.0.0.1:8889", "virtuals": ["bar"]}
        handoff = app_v2.LedFxVolumeHandoff()
        with (patch.object(app_v2.ledfx_panel, "call") as call,
              patch.object(app_v2, "save_config")):
            handoff.recover()
        call.assert_called_once_with("http://127.0.0.1:8889", "PUT", "/api/virtuals/bar", {"active": True})
        self.assertNotIn("volume_light_ledfx_restore", app_v2.config)

    def test_off_mode_shows_bar_then_switches_wled_off_again(self):
        app_v2.config.update(mode="off", power_on=False)
        stop = MagicMock()
        stop.is_set.side_effect = [False, False, True]
        sender = MagicMock()
        sender.send_pixels.return_value = (True, None)
        panel = MagicMock()
        panel.host = None
        bridge = MagicMock()
        bridge.active = False
        with (patch.object(app_v2, "stop_event", stop),
              patch.object(app_v2, "volume_light_state", side_effect=[(4, 1), None]),
              patch.object(app_v2, "DDPController", return_value=sender),
              patch.object(app_v2, "ledfx_panel", panel),
              patch.object(app_v2, "ledfx_bridge", bridge),
              patch.object(app_v2, "off_volume_sender", None),
              patch.object(app_v2, "_last_power_sync", False),
              patch.object(app_v2, "wled_power", return_value=(True, None)) as power,
              patch.object(app_v2, "stop_workers")):
            app_v2.control_loop()
        self.assertIn((255, 255, 255), sender.send_pixels.call_args_list[1].args[0])
        self.assertEqual(sender.send_pixels.call_args_list[1].args[0][4], (0, 0, 0))
        self.assertEqual([call.args[0] for call in power.call_args_list], [True, False])
        sender.release.assert_called_once()

    def test_windows_volume_notification_queues_pulse_but_initial_read_does_not(self):
        with (patch.object(app_v2.audio_router, "set_master"),
              patch.object(app_v2, "_schedule_config_save"),
              patch.object(app_v2.time, "monotonic", return_value=300.0)):
            app_v2._on_windows_master_change(.25, False, .2, external=False)
            self.assertIsNone(app_v2.volume_light_state(300.2))
            app_v2._on_windows_master_change(.75, False, .6, external=True)
        self.assertEqual(app_v2.volume_light_state(300.2)[0], 6)


if __name__ == "__main__":
    unittest.main()
