import tempfile
import unittest
from unittest.mock import patch, MagicMock
from ledfx_panel import LedFxPanel, PanelError, local_host, allowed


class ProxyTests(unittest.TestCase):
    def test_only_local_ledfx_origins_and_known_paths(self):
        self.assertEqual(local_host('http://localhost:8889/'),'http://127.0.0.1:8889')
        for value in ['https://example.com','http://192.168.1.1:8888','http://user@localhost:8889','http://127.0.0.1:5000','http://localhost:8889/api','http://localhost:8889?x=1']:
            with self.assertRaises(PanelError):local_host(value)
        self.assertTrue(allowed('GET','/api/schemas'))
        self.assertTrue(allowed('PUT','/api/virtuals/strip/effects'))
        self.assertFalse(allowed('POST','/api/power'))
        self.assertFalse(allowed('GET','/api/../config'))
        self.assertFalse(allowed('GET','http://example.com/api/info'))

    def test_proxy_rejects_server_settings_and_scene_callbacks(self):
        panel=LedFxPanel('.')
        with patch('ledfx_panel.requests.Session') as session:
            for path,body in [('/api/config',{'host':'0.0.0.0'}),('/api/config',{'audio':{'mic_rate':8000}}),('/api/scenes',{'name':'x','scene_puturl':'http://outside/'})]:
                with self.assertRaises(PanelError):panel.call('http://localhost:8889','PUT' if path.endswith('config') else 'POST',path,body)
            session.assert_not_called()

    def test_upstream_error_preserves_reason_and_status(self):
        response=MagicMock(ok=False,status_code=409)
        response.json.return_value={'status':'failed','payload':{'reason':'Virtual is streamed to'}}
        with patch('ledfx_panel.requests.Session') as factory:
            factory.return_value.__enter__.return_value.request.return_value=response
            with self.assertRaisesRegex(PanelError,'streamed') as caught:
                LedFxPanel('.').call('http://localhost:8889','GET','/api/info')
            self.assertEqual(caught.exception.status,409)

    def test_delete_backup_keeps_original_scene(self):
        from pathlib import Path
        import json
        with tempfile.TemporaryDirectory() as root:
            panel=LedFxPanel(root)
            with patch.object(panel,'call',return_value={'scenes':{'night':{'name':'Night','virtuals':{}}}}):
                panel.backup_scene('http://localhost:8889','night')
            backups=list(Path(root).rglob('*.json'))
            self.assertEqual(len(backups),1)
            self.assertEqual(json.loads(backups[0].read_text())['scene']['name'],'Night')

    def test_release_disables_only_virtuals_for_this_esp32(self):
        panel=LedFxPanel('.');panel.host='http://127.0.0.1:8889';panel.ip='192.168.1.33'
        devices={'devices':{'a':{'config':{'ip_address':panel.ip}},'b':{'config':{'ip_address':'192.168.1.99'}}}}
        virtuals={'virtuals':{'ours':{'active':True,'segments':[['a',0,7,False]]},'other':{'active':True,'segments':[['b',0,7,False]]}}}
        with patch.object(panel,'call',side_effect=[devices,virtuals,{}]) as call:
            panel.release()
            self.assertEqual(call.call_count,3)
            self.assertEqual(call.call_args.args[2],'/api/virtuals/ours')
        self.assertIsNone(panel.host)


class PanelRoutesTests(unittest.TestCase):
    def test_saved_managed_panel_restarts_its_own_service_before_health_check(self):
        import app_v2 as app
        import copy
        cfg=copy.deepcopy(app.DEFAULT_CONFIG);cfg.update(mode='music',power_on=True,ledfx_enabled=True,ledfx_panel_host='http://127.0.0.1:8889',ledfx_panel_managed=True)
        bridge=MagicMock();bridge.active=False;panel=MagicMock();panel.host=None
        stop=MagicMock();stop.is_set.side_effect=[False,True]
        order=[];ddp=MagicMock();ddp.release.side_effect=lambda:order.append('release')
        bridge.start.side_effect=lambda:order.append('start');panel.check.side_effect=lambda host:order.append('check')
        with patch.object(app,'config',cfg),patch.object(app,'ledfx_bridge',bridge),patch.object(app,'ledfx_panel',panel),patch.object(app,'ddp',ddp),patch.object(app,'stop_event',stop),patch.object(app,'stop_workers'),patch.object(app,'audio_router') as router:
            router.running=False;app.control_loop()
        self.assertEqual(order,['release','start','check'])
        ddp.send_pixels.assert_not_called()

    def test_cross_origin_request_and_unclaimed_light_write_are_refused(self):
        import app_v2 as app
        client=app.app.test_client()
        with patch.object(app.ledfx_panel,'call') as call:
            response=client.post('/api/ledfx-panel/proxy',headers={'Origin':'https://elsewhere.test'},json={'host':'http://localhost:8889','path':'/api/info'})
            self.assertEqual(response.status_code,403)
            response=client.post('/api/ledfx-panel/proxy',json={'host':'http://localhost:8889','method':'PUT','path':'/api/virtuals'})
            self.assertEqual(response.status_code,409)
            call.assert_not_called()

    def test_light_write_waits_during_volume_handoff(self):
        import app_v2 as app
        host='http://127.0.0.1:8889'
        with (patch.object(app.ledfx_volume_handoff,'host',host),
              patch.object(app.ledfx_panel,'host',host),
              patch.dict(app.loop_state,{'owner':'ledfx'}),
              patch.object(app.ledfx_panel,'call') as call):
            response=app.app.test_client().post('/api/ledfx-panel/proxy',json={
                'host':host,'method':'PUT','path':'/api/virtuals/controller-music',
                'data':{'active':False}})
        self.assertEqual(response.status_code,409)
        call.assert_not_called()

    def test_music_page_contains_integrated_studio(self):
        import app_v2 as app
        with app.app.test_client() as client:
            for path in ['/','/ledfx']:
                response=client.get(path)
                self.assertEqual(response.status_code,200)
                self.assertIn(b'id="lfEffectFields"',response.data)
                self.assertIn(b'id="lfSceneSave"',response.data)
                self.assertIn(b'id="lfAudioFields"',response.data)


if __name__=='__main__':unittest.main()
