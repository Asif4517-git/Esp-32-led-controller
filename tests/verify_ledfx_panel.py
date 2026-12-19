"""Short real API check. Changes lights only, restores effects/audio settings.

Requires the controller and a running LedFx. Never plays or changes PC audio.
"""
import argparse
import copy
import json
from pathlib import Path
import time
import urllib.request
import urllib.error

BASE='http://127.0.0.1:5000'


def local(path, data=None):
    req=urllib.request.Request(BASE+path,data=None if data is None else json.dumps(data).encode(),headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=30) as response:return json.load(response)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--host',default='http://127.0.0.1:8889');args=parser.parse_args()
    def api(method,path,data=None):return local('/api/ledfx-panel/proxy',{'host':args.host,'method':method,'path':path,'data':data})
    before=api('GET','/api/config');virtuals=api('GET','/api/virtuals');schema=api('GET','/api/schemas');audio=api('GET','/api/audio/devices')
    report={'host':args.host,'checks':[],'restoration_errors':[]}
    root=Path(__file__).resolve().parents[1];folder=root/'.local-audio-backups';folder.mkdir(exist_ok=True)
    (folder/'ledfx-panel-before-test.json').write_text(json.dumps({'config':before,'virtuals':virtuals,'audio':audio},indent=2),encoding='utf-8')
    local('/api/ledfx-panel/claim',{'host':args.host})
    scene_id=None;chosen=next(iter(virtuals['virtuals']),None)
    try:
        assert schema['effects']['energy']['schema']['properties']
        report['checks'].append('real schemas, config, virtuals and audio inventory')
        api('PUT','/api/config',{'global_brightness':max(0,before['global_brightness']-.1)})
        assert abs(api('GET','/api/config')['global_brightness']-max(0,before['global_brightness']-.1))<.001
        report['checks'].append('global brightness write and readback')
        api('PUT','/api/virtuals')
        assert api('GET','/api/virtuals')['paused'] != virtuals['paused']
        time.sleep(2.2)
        assert local('/api/ledfx')['enabled']
        api('PUT','/api/virtuals')
        report['checks'].append('pause/resume retained the running service')
        if chosen:
            v=virtuals['virtuals'][chosen]
            api('PUT',f'/api/virtuals/{chosen}',{'active':False})
            assert not api('GET','/api/virtuals')['virtuals'][chosen]['active']
            api('POST',f'/api/virtuals/{chosen}/effects',{'type':'energy','config':{}})
            api('PUT',f'/api/virtuals/{chosen}/effects',{'type':'energy','config':{'sensitivity':.65,'color_lows':'#112233'}})
            observed=api('GET','/api/virtuals')['virtuals'][chosen]['effect']
            assert observed['type']=='energy' and abs(observed['config']['sensitivity']-.65)<.001
            assert observed['config']['color_lows'].lower()=='#112233'
            api('POST','/api/virtuals',{'id':chosen,'config':{'max_brightness':.5}})
            assert api('GET','/api/virtuals')['virtuals'][chosen]['config']['max_brightness']==.5
            api('PUT',f'/api/virtuals/{chosen}',{'active':True})
            assert api('GET','/api/virtuals')['virtuals'][chosen]['active']
            api('GET','/api/effects/energy/presets')
            report['checks'].append('output off/on, brightness, Energy effect, schema numeric/color fields and presets')
        api('PUT','/api/audio/devices',{'audio_device':audio['active_device_index']})
        api('PUT','/api/config',{'audio':{'delay_ms':10,'min_volume':.23}})
        cfg=api('GET','/api/config');assert cfg['audio']['delay_ms']==10 and abs(cfg['audio']['min_volume']-.23)<.001
        report['checks'].append('audio input selection, delay and minimum volume readback')
        scene_name='Panel verification '+str(time.time_ns())
        api('POST','/api/scenes',{'name':scene_name,'snapshot':True})
        scene_id=next(key for key,value in api('GET','/api/scenes')['scenes'].items() if value['name']==scene_name)
        api('PUT','/api/scenes',{'id':scene_id,'action':'activate'})
        assert api('GET','/api/scenes')['scenes'][scene_id]['active']
        api('DELETE','/api/scenes',{'id':scene_id})
        assert scene_id not in api('GET','/api/scenes')['scenes'];scene_id=None
        report['checks'].append('scene snapshot, activation, backed-up deletion')
        try:
            local('/api/ledfx-panel/proxy',{'host':'http://127.0.0.1:65530','method':'GET','path':'/api/info'})
            raise AssertionError('unreachable port unexpectedly connected')
        except urllib.error.HTTPError as exc:
            assert 'not reachable' in json.load(exc)['error']
        report['checks'].append('friendly unreachable-host response')
        req=urllib.request.Request(args.host+'/api/info',headers={'Origin':'http://localhost:5000'})
        try:
            with urllib.request.urlopen(req,timeout=10) as response:report['direct_cors']={'http':response.status,'allow_origin':response.headers.get('Access-Control-Allow-Origin')}
        except urllib.error.HTTPError as exc:report['direct_cors']={'http':exc.code,'allow_origin':exc.headers.get('Access-Control-Allow-Origin')}
        report['passed']=True
    finally:
        def restore(fn,label):
            try:fn()
            except Exception as exc:report['restoration_errors'].append(f'{label}: {exc}')
        if scene_id:restore(lambda:api('DELETE','/api/scenes',{'id':scene_id}),'temporary scene')
        restore(lambda:api('PUT','/api/config',{'global_brightness':before['global_brightness'],'audio':{k:before['audio'][k] for k in ('delay_ms','min_volume')}}),'global and audio settings')
        for vid,v in virtuals['virtuals'].items():
            if v.get('effect',{}).get('type'):
                restore(lambda vid=vid,v=v:api('POST',f'/api/virtuals/{vid}/effects',{'type':v['effect']['type'],'config':v['effect']['config']}),f'{vid} effect')
            restore(lambda vid=vid,v=v:api('POST','/api/virtuals',{'id':vid,'config':{'max_brightness':v['config']['max_brightness']}}),f'{vid} brightness')
            restore(lambda vid=vid,v=v:api('PUT',f'/api/virtuals/{vid}',{'active':v['active']}),f'{vid} active')
        restore(lambda:api('PUT','/api/virtuals') if api('GET','/api/virtuals')['paused']!=virtuals['paused'] else None,'global pause')
        (folder/'ledfx-panel-test-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        print(json.dumps(report,indent=2))


if __name__=='__main__':main()
