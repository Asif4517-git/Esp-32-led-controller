/* Node's built-in runner: real Sound JS functions with delayed network replies. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function harness() {
    const elements = new Map(), timers = new Map(), posts = [];
    let nextTimer=0;
    const drawing = new Proxy({}, {get:(_,key)=>key==='createLinearGradient'?()=>({addColorStop(){}}):()=>{}});
    function element(id) {
        if(!elements.has(id))elements.set(id,{id,value:'',textContent:'',innerHTML:'',options:[],checked:false,
            disabled:false,hidden:false,classList:{toggle(){}},style:{setProperty(){}},
            contains(){return false;},getBoundingClientRect(){return {width:1000,height:250};},
            getContext(){return drawing;},querySelectorAll(){return [];}});
        return elements.get(id);
    }
    const context=vm.createContext({
        document:{getElementById:element,activeElement:null,addEventListener(){},
            querySelector:element,querySelectorAll(){return [];},createElement(){return {set textContent(v){this.innerHTML=v;}};}},
        window:{devicePixelRatio:1,addEventListener(){}},CSS:{escape:x=>x},console,
        setTimeout(fn){timers.set(++nextTimer,fn);return nextTimer;},clearTimeout(id){timers.delete(id);},
        setInterval(){},apiPost:async(path,payload)=>{posts.push({path,payload});return {success:true,profile:payload.profile,applied:true};},
        apiGet:async()=>({}),toast(){},setConfig(){},
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/sound.js'),'utf8'),context);
    return {context,elements,element,timers,posts,run:code=>vm.runInContext(code,context),
        async flush(){const queued=[...timers.values()];timers.clear();for(const fn of queued)fn();await Promise.resolve();await Promise.all(Object.values(vm.runInContext('SOUND.profileChains',context)));}};
}

test('polling cannot overwrite unapplied mode or focused mode selector',()=>{
    const h=harness();
    h.run("byId('routingMode').value='amplifier';SOUND.routingDirty=true;setHealth({routing_mode:'dual',router:{vb_cable:{vb_cable_installed:true}}})");
    assert.equal(h.element('routingMode').value,'amplifier');
    h.run("SOUND.routingDirty=false;document.activeElement=byId('routingMode');setHealth({routing_mode:'dual',router:{}})");
    assert.equal(h.element('routingMode').value,'amplifier');
    h.run("document.activeElement=null;setHealth({routing_mode:'dual',router:{}})");
    assert.equal(h.element('routingMode').value,'dual');
});

test('switching output before debounce saves the right profile to each endpoint',async()=>{
    const h=harness();
    h.run("SOUND.eqDeviceId='rear';SOUND.profile=flatProfile();SOUND.profile.bands[5]=-8;scheduleProfileSave();SOUND.eqDeviceId='front';SOUND.profile=flatProfile();SOUND.profile.bands[5]=7;scheduleProfileSave()");
    await h.flush();
    assert.equal(h.posts.length,2);
    assert.equal(h.posts[0].payload.device_id,'rear');
    assert.equal(h.posts[0].payload.profile.bands[5],-8);
    assert.equal(h.posts[1].payload.device_id,'front');
    assert.equal(h.posts[1].payload.profile.bands[5],7);
});

test('late save acknowledgement cannot replace a newer edit',async()=>{
    const h=harness();let release;
    h.context.apiPost=(_,payload)=>new Promise(resolve=>{release=()=>resolve({success:true,profile:payload.profile});});
    h.run("SOUND.eqDeviceId='rear';SOUND.profile=flatProfile();SOUND.profile.bands[5]=-4;scheduleProfileSave()");
    const callback=[...h.timers.values()][0];h.timers.clear();callback();await Promise.resolve();
    h.run("SOUND.profile.bands[5]=9;scheduleProfileSave()");
    release();await Promise.resolve();await Promise.resolve();
    assert.equal(h.run("SOUND.profiles.rear.bands[5]"),9);
    assert.equal(h.run("SOUND.profile.bands[5]"),9);
});

test('profile edit owns a copy of its ten bands',()=>{
    const h=harness();
    h.run("SOUND.eqDeviceId='rear';SOUND.profiles.rear=flatProfile();SOUND.profile=selectedProfile();SOUND.profile.bands[0]=10");
    assert.equal(h.run('SOUND.profiles.rear.bands[0]'),0);
});

test('movement controls show the saved per-output settings and disable in Legacy',()=>{
    const h=harness();
    h.run("SOUND.data={routing_mode:'dual'};SOUND.profile=flatProfile();SOUND.profile.enabled=true;SOUND.profile.movement=true;SOUND.profile.movement_speed=.25;SOUND.profile.movement_depth=.5;renderProfileUI()");
    assert.equal(h.element('movementToggle').checked,true);
    assert.equal(h.element('movementSpeed').value,.25);
    assert.equal(h.element('movementDepthValue').textContent,'50%');
    assert.equal(h.element('movementToggle').disabled,false);
    h.run("SOUND.data.routing_mode='legacy';renderProfileUI()");
    assert.equal(h.element('movementToggle').disabled,true);
    assert.equal(h.element('quietPausesToggle').disabled,true);
});

test('master slider syncs with Windows but does not jump while focused or held',()=>{
    const h=harness();
    h.run("syncMasterUI({master_volume:35,master_mute:false})");
    assert.equal(h.element('masterVolume').value,35);
    assert.equal(h.element('masterValue').textContent,'35%');
    h.run("document.activeElement=byId('masterVolume');syncMasterUI({master_volume:80,master_mute:false})");
    assert.equal(h.element('masterVolume').value,35);
    h.run("document.activeElement=null;SOUND.masterHoldUntil=Date.now()+5000;syncMasterUI({master_volume:80,master_mute:false})");
    assert.equal(h.element('masterVolume').value,35);
    h.run("SOUND.masterHoldUntil=0;syncMasterUI({master_volume:0,master_mute:true})");
    assert.equal(h.element('masterVolume').value,0);
    assert.equal(h.element('masterValue').textContent,'0% (Muted)');
});

test('default device warning shows when direct mode default is not CABLE Input',()=>{
    const h=harness();
    h.run("setHealth({routing_mode:'dual',default_is_cable:false,default_warning:'Not CABLE',router:{vb_cable:{vb_cable_installed:true},running:true}})");
    assert.equal(h.element('defaultDeviceWarning').hidden,false);
    assert.match(h.element('defaultDeviceWarningText').textContent,/Fix Windows volume/);
    h.run("setHealth({routing_mode:'dual',default_is_cable:true,router:{vb_cable:{vb_cable_installed:true},running:true}})");
    assert.equal(h.element('defaultDeviceWarning').hidden,true);
});

test('volume light status reports LedFx handoff errors and clears after recovery',()=>{
    const h=harness();
    h.run("onStatusUpdate({config:{volume_light_enabled:true},loop:{volume_light_error:'LedFx is offline'}})");
    assert.match(h.element('volumeLightStatus').textContent,/LedFx is offline/);
    assert.equal(h.element('volumeLightStatus').hidden,false);
    h.run("onStatusUpdate({config:{volume_light_enabled:true},device_online:true,loop:{volume_light:false}})");
    assert.equal(h.element('volumeLightStatus').hidden,true);
});
