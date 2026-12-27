import copy
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from audio_idle import IdleOutputMute
from ledfx_bridge import LedFxBridge


class PauseMuteTests(unittest.TestCase):
    def test_pause_mutes_once_and_resume_restores_only_owned_mutes(self):
        windows = MagicMock()
        windows.get_device.side_effect = lambda endpoint: {"mute": endpoint == "user-muted"}
        monitor = IdleOutputMute(windows, MagicMock())
        monitor.endpoints = ["speaker", "user-muted"]
        monitor.tick(True)
        monitor.tick(True)
        self.assertEqual(monitor.owned, {"speaker"})
        self.assertEqual(windows.set_mute.call_count, 1)
        monitor.tick(False)
        self.assertEqual(monitor.owned, set())
        self.assertEqual(windows.set_mute.call_args.args, ("speaker", False))
        windows.set_volume.assert_not_called()

    def test_shutdown_restores_pause_mute(self):
        windows = MagicMock()
        monitor = IdleOutputMute(windows, MagicMock())
        monitor.owned = {"speaker"}
        monitor.stop()
        windows.set_mute.assert_called_once_with("speaker", False)


class LedFxTests(unittest.TestCase):
    def test_cable_selected_by_name_prefers_wasapi_and_creates_ddp(self):
        bridge = LedFxBridge(Path.cwd())
        calls = []
        def request(method, path, data=None):
            calls.append((method, path, data))
            if path == "/api/audio/devices" and method == "GET":
                return {"devices": {"1":"MME: CABLE Output", "9":"Windows WASAPI: CABLE Output", "3":"Stereo Mix"}}
            if path == "/api/devices" and method == "GET":return {"devices": {}}
            if path == "/api/devices":return {"device":{"id":"strip"}}
            if path == "/api/virtuals":return {"virtuals":{"v":{"segments":[["strip",0,7,False]]}}}
            return {"status":"success"}
        with patch.object(bridge,"start"), patch.object(bridge,"request",side_effect=request):
            bridge.enable("192.168.1.2",8)
        self.assertTrue(bridge.active)
        self.assertIn(("PUT","/api/audio/devices",{"audio_device":9}),calls)
        self.assertIn(("POST","/api/virtuals/v/effects",{"type":"spectrum","config":{}}),calls)

    def test_missing_cable_does_not_capture_microphone_or_stereo_mix(self):
        bridge=LedFxBridge(Path.cwd())
        with patch.object(bridge,"start"),patch.object(bridge,"request",return_value={"devices":{"1":"Stereo Mix"}}) as request:
            with self.assertRaisesRegex(RuntimeError,"CABLE Output"):
                bridge.enable("192.168.1.2",8)
            self.assertEqual(request.call_count,1)
            self.assertFalse(bridge.active)

    def test_follow_windows_selects_only_the_playing_outputs_loopback(self):
        bridge = LedFxBridge(Path.cwd())
        front = "Realtek HD Audio 2nd output (Realtek(R) Audio)"
        cable = "CABLE Input (VB-Audio Virtual Cable)"
        inputs = {"devices": {
            "1": "Windows WASAPI: Stereo Mix",
            "9": "Windows WASAPI: CABLE Output (VB-Audio Virtual Cable)",
            "12": "Windows WASAPI: Speakers (Realtek(R) Audio) [Loopback]",
            "14": f"Windows WASAPI: {front} [Loopback]",
        }, "active_device_index": 9, "active_device_name": "Windows WASAPI: CABLE Output (VB-Audio Virtual Cable)"}
        with patch.object(bridge, "request", return_value=inputs) as request:
            bridge.select_windows_audio(front)
            request.assert_called_with("PUT", "/api/audio/devices", {"audio_device": 14})
            request.reset_mock()
            bridge.select_windows_audio(cable)
            request.assert_called_once_with("GET", "/api/audio/devices")
            request.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "cannot listen to"):
                bridge.select_windows_audio("Disconnected speakers")
            request.assert_called_once_with("GET", "/api/audio/devices")

    def test_disable_terminates_owned_process_even_if_http_stop_fails(self):
        bridge=LedFxBridge(Path.cwd());bridge.process=MagicMock();process=bridge.process
        process.poll.return_value=None;bridge.active=True;bridge.virtual_id="v"
        with patch.object(bridge,"request",side_effect=RuntimeError("offline")):
            bridge.disable()
        process.terminate.assert_called_once()
        self.assertFalse(bridge.active)

    def test_ledfx_owns_strip_without_controller_frames(self):
        import app_v2 as app
        config=copy.deepcopy(app.DEFAULT_CONFIG)
        config.update(mode="music",power_on=True,ledfx_enabled=True)
        stop=MagicMock();stop.is_set.side_effect=[False,True]
        bridge=MagicMock();bridge.active=False
        order=[]
        ddp=MagicMock();ddp.release.side_effect=lambda:order.append("release")
        bridge.enable.side_effect=lambda *args, **kwargs:order.append("enable")
        with patch.object(app,"config",config),patch.object(app,"stop_event",stop),patch.object(app,"ledfx_bridge",bridge),patch.object(app,"ddp",ddp),patch.object(app,"stop_workers"),patch.object(app,"wled_power"),patch.object(app,"save_config"),patch.object(app.windows_audio,"default_output_name",return_value="Speakers"):
            app.control_loop()
        self.assertEqual(order,["release","enable"])
        ddp.send_pixels.assert_not_called()
        ddp.send_solid.assert_not_called()


if __name__ == "__main__":unittest.main()
