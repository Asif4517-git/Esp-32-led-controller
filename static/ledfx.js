/* Integrated local LedFx client. API shapes come from LedFx's exported schemas. */
const LFX={host:'',online:false,epoch:0,busy:false,virtuals:{},devices:{},scenes:{},config:{},audio:{},schemas:{},selected:null,editorKey:null,revision:0,dirty:new Set(),pending:new Map(),versions:new Map(),bindings:new Map(),chain:Promise.resolve(),owned:null,deleted:null};
const lf=id=>document.getElementById(id);
function lfNode(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function lfMessage(text,error=false){lf('lfMessage').textContent=text;lf('lfMessage').classList.toggle('error',error);}
function lfOnline(online){LFX.online=online;const badge=lf('lfConnection');badge.className=`lf-badge ${online?'online':'offline'}`;badge.replaceChildren(lfNode('i'),document.createTextNode(online?'Connected':'LedFx not reachable'));lf('lfWorkspace').inert=!online;}
async function lfRpc(host,method,path,data){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);try{const response=await fetch('/api/ledfx-panel/proxy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({host,method,path,data}),signal:controller.signal});const result=await response.json();if(!response.ok){const e=new Error(result.error||`LedFx returned ${response.status}`);e.status=response.status;throw e;}return result;}catch(error){if(error.name==='AbortError')throw new Error('LedFx took too long to reply. Click Connect to try again.');throw error;}finally{clearTimeout(timer);}}
const lfRead=path=>lfRpc(LFX.host,'GET',path);
async function lfClaim(host=LFX.host){if(LFX.owned===host)return;const r=await apiPost('/api/ledfx-panel/claim',{host});LFX.owned=r.host;}
function lfQueue(key,task,lighting=true){
    const host=LFX.host,version=++LFX.revision;LFX.versions.set(key,version);LFX.dirty.add(key);lf('lfSaveState').textContent='Applying…';
    const job=LFX.chain.catch(()=>{}).then(async()=>{if(lighting)await lfClaim(host);return task(host);});
    LFX.chain=job.catch(error=>{lfMessage(error.message,true);lf('lfSaveState').textContent='Could not apply';if(error.status===409)LFX.owned=null;});
    return job.finally(()=>{if(!LFX.pending.has(key)&&LFX.versions.get(key)===version)LFX.dirty.delete(key);LFX.revision++;});
}
function lfSchedule(key,task,lighting=true,delay=240){
    const old=LFX.pending.get(key);if(old)clearTimeout(old.timer);
    LFX.dirty.add(key);LFX.revision++;const entry={};
    entry.run=()=>{clearTimeout(entry.timer);LFX.pending.delete(key);lfQueue(key,task,lighting).then(()=>{lf('lfSaveState').textContent='Saved to LedFx';}).catch(()=>{});};
    entry.timer=setTimeout(entry.run,delay);LFX.pending.set(key,entry);
}
async function lfFlush(){for(const entry of [...LFX.pending.values()])entry.run();await LFX.chain;}
async function lfAction(button,key,task,lighting=true){button.disabled=true;try{await lfFlush();await lfQueue(key,task,lighting);lf('lfSaveState').textContent='Saved to LedFx';await lfRefresh();}catch(error){lfMessage(error.message,true);}finally{button.disabled=false;}}
function lfBind(key,element,read,write){LFX.bindings.set(key,{element,read,write});}
function lfSync(){for(const[key,b]of LFX.bindings){if(!LFX.dirty.has(key)&&document.activeElement!==b.element){const value=b.read();if(value!==undefined)b.write(value);}}}
function lfClear(prefix){for(const key of LFX.bindings.keys())if(key.startsWith(prefix))LFX.bindings.delete(key);}
function lfSchema(raw,root=raw){let s={...raw};if(s.$ref){const value=s.$ref.split('/').slice(1).reduce((v,k)=>v?.[k],root);s={...value,...s};delete s.$ref;}if(s.anyOf){const choices=s.anyOf.filter(v=>v.type!=='null');if(choices.length===1)s={...lfSchema(choices[0],root),...s,nullable:s.anyOf.some(v=>v.type==='null')};}s.type=({float:'number',int:'integer',bool:'boolean',color:'string',list:'array',dict:'object'})[s.type]||s.type;return s;}
function lfField(key,name,raw,root,getValue,save){
    const s=lfSchema(raw,root);if(s.readOnly||s['x-readonly']||s['x-ledfx-readonly'])return null;
    const wrap=lfNode('div',undefined,'lf-setting'),label=lfNode('label',s.title||name.replaceAll('_',' ')),value=lfNode('output');label.append(value);wrap.append(label);
    let input,readControl,setControl,event='change';const current=getValue()??s.default;
    if(s.nullable&&s.type==='boolean'){
        input=lfNode('select');for(const[v,t]of [['null','Automatic'],['true','On'],['false','Off']]){const o=lfNode('option',t);o.value=v;input.append(o);}readControl=()=>JSON.parse(input.value);setControl=v=>input.value=String(v??null);
    }else if(s.enum){input=lfNode('select');for(const v of s.enum){const o=lfNode('option',String(v));o.value=JSON.stringify(v);input.append(o);}readControl=()=>JSON.parse(input.value);setControl=v=>input.value=JSON.stringify(v);
    }else if(s.type==='boolean'){input=lfNode('input');input.type='checkbox';readControl=()=>input.checked;setControl=v=>input.checked=!!v;
    }else if(s.type==='number'||s.type==='integer'){
        input=lfNode('input');const bounded=Number.isFinite(s.minimum)&&Number.isFinite(s.maximum);input.type=bounded?'range':'number';if(s.minimum!==undefined)input.min=s.minimum;if(s.maximum!==undefined)input.max=s.maximum;
        input.step=s.multipleOf??(s.type==='integer'?1:bounded?Number(Math.max(.001,(s.maximum-s.minimum)/200).toPrecision(2)):'any');event=bounded?'input':'change';readControl=()=>Number(input.value);setControl=v=>{input.value=v;value.textContent=Number(v).toLocaleString(undefined,{maximumFractionDigits:3});};
    }else if(s.format==='color'||raw.type==='color'&&!raw.gradient){
        const row=lfNode('div',undefined,'lf-color-row'),picker=lfNode('input');picker.type='color';input=lfNode('input');input.type='text';input.spellcheck=false;
        picker.setAttribute('aria-label',`${s.title||name} color picker`);picker.addEventListener('input',()=>{input.value=picker.value;input.dispatchEvent(new Event('change'));});row.append(picker,input);wrap.append(row);readControl=()=>input.value;setControl=v=>{input.value=v??'';if(/^#[a-f\d]{6}$/i.test(v))picker.value=v;};
    }else if(s.type==='string'||s.format==='gradient'){input=lfNode('input');input.type='text';input.spellcheck=false;readControl=()=>input.value;setControl=v=>input.value=v??'';
    }else if(s.type==='object'||s.type==='array'){input=lfNode('textarea');wrap.classList.add('wide');readControl=()=>JSON.parse(input.value);setControl=v=>input.value=JSON.stringify(v??s.default??(s.type==='array'?[]:{}),null,2);label.append(document.createTextNode(' · JSON'));
    }else{return null;}
    input.id=`lf-field-${key.replace(/[^a-zA-Z0-9_-]/g,'-')}`;label.htmlFor=input.id;input.dataset.setting=name;
    if(!input.parentNode)wrap.append(input);setControl(current);
    if(s.description)wrap.append(lfNode('p',s.description));
    input.addEventListener(event,()=>{try{const v=readControl();if(typeof v==='number'&&!Number.isFinite(v))throw new Error('Enter a finite number.');setControl(v);save(v);}catch(error){lfMessage(`Check ${s.title||name}: ${error.message}`,true);}});
    lfBind(key,input,getValue,setControl);return wrap;
}
function lfVirtualList(){
    const signature=JSON.stringify(Object.entries(LFX.virtuals).map(([id,v])=>[id,v.config.name,v.pixel_count]));
    if(lf('lfVirtuals').dataset.signature!==signature){
        lfClear('virtual:');const fragment=document.createDocumentFragment();
        for(const[id,v]of Object.entries(LFX.virtuals)){
            const card=lfNode('article',undefined,'lf-virtual');card.dataset.virtual=id;
            const head=lfNode('div',undefined,'lf-v-head'),select=lfNode('button',undefined,'lf-v-select');select.append(lfNode('strong',v.config.name),lfNode('small',`${v.pixel_count} pixels`));select.addEventListener('click',()=>{LFX.selected=id;lfVirtualList();lfEditor(true);});
            const toggle=lfNode('button',v.active?'On':'Off','lf-toggle');toggle.setAttribute('aria-label',`Toggle ${v.config.name}`);toggle.addEventListener('click',()=>lfAction(toggle,`virtual:${id}:active`,host=>lfRpc(host,'PUT',`/api/virtuals/${encodeURIComponent(id)}`,{active:!LFX.virtuals[id].active})));
            head.append(select,toggle);card.append(head);
            lfBind(`virtual:${id}:active`,toggle,()=>LFX.virtuals[id]?.active,active=>{toggle.textContent=active?'On':'Off';toggle.classList.toggle('off',!active);toggle.setAttribute('aria-pressed',String(!!active));});
            if(LFX.schemas.virtuals?.schema?.properties?.max_brightness){
                const row=lfNode('div',undefined,'lf-v-level'),range=lfNode('input'),label=lfNode('output');range.type='range';range.min=0;range.max=1;range.step=.01;range.setAttribute('aria-label',`${v.config.name} brightness`);row.append(range,label);card.append(row);
                const key=`virtual:${id}:brightness`;range.addEventListener('input',()=>{label.textContent=`${Math.round(range.value*100)}%`;lfSchedule(key,host=>lfRpc(host,'POST','/api/virtuals',{id,config:{max_brightness:Number(range.value)}}));});
                lfBind(key,range,()=>LFX.virtuals[id]?.config.max_brightness,val=>{range.value=val;label.textContent=`${Math.round(val*100)}%`;});
            }else card.append(lfNode('p','Brightness is not exposed by this LedFx version.','lf-help'));
            const state=lfNode('p',undefined,'lf-v-state');card.append(state);lfBind(`virtual:${id}:state`,state,()=>LFX.virtuals[id],latest=>{state.textContent=latest.streaming?'Receiving a live stream':latest.effect?.name||'No effect selected';});fragment.append(card);
        }
        if(!Object.keys(LFX.virtuals).length)fragment.append(lfNode('div','No outputs yet. Add your WLED device in the full LedFx interface, then refresh.','lf-empty'));
        lf('lfVirtuals').replaceChildren(fragment);lf('lfVirtuals').dataset.signature=signature;
    }
    lf('lfCount').textContent=Object.keys(LFX.virtuals).length;
    lf('lfVirtuals').querySelectorAll('[data-virtual]').forEach(card=>card.classList.toggle('selected',card.dataset.virtual===LFX.selected));
    const devicesSignature=JSON.stringify(LFX.devices);
    if(lf('lfDevices').dataset.signature!==devicesSignature){
        lf('lfDevices').replaceChildren();for(const[id,d]of Object.entries(LFX.devices)){const n=lfNode('div',undefined,'lf-device');n.append(lfNode('strong',d.config?.name||id),lfNode('p',`${d.type} · ${d.config?.ip_address||'Local device'}`),lfNode('p',d.online===true?'Online':d.online===false?'Offline':'Status not reported','lf-device-status'));const assignments=Object.values(LFX.virtuals).filter(v=>v.segments?.some(s=>s[0]===id)).map(v=>v.config.name);n.append(lfNode('p',assignments.length?`Controlled by: ${assignments.join(', ')}`:'No output assigned'));lf('lfDevices').append(n);}lf('lfDevices').dataset.signature=devicesSignature;
    }
}
function lfBuildEffectOptions(){const select=lf('lfEffect');select.replaceChildren();for(const[id,e]of Object.entries(LFX.schemas.effects||{}).sort((a,b)=>a[1].name.localeCompare(b[1].name))){const o=lfNode('option',e.name);o.value=id;select.append(o);}lf('lfEffectChips').replaceChildren();for(const id of ['energy','spectrum','scroll','rainbow','wavelength']){const effect=LFX.schemas.effects?.[id];if(!effect)continue;const b=lfNode('button',effect.name);b.dataset.effect=id;b.addEventListener('click',()=>{select.value=id;select.dispatchEvent(new Event('change'));});lf('lfEffectChips').append(b);}}
function lfEditor(force=false){
    const id=LFX.selected,v=LFX.virtuals[id];if(!v)return;
    const type=v.effect?.type,key=`${id}:${type||''}`;
    lf('lfEditingName').textContent=v.config.name;lf('lfEditingNote').textContent=`${v.pixel_count} pixels · Changes save directly to LedFx`;
    if(LFX.dirty.has(`effect-type:${id}`)||!force&&[...LFX.dirty].some(k=>k.startsWith(`effect:${id}:`)))return;
    lf('lfEffect').value=type||'';lf('lfEffectChips').querySelectorAll('button').forEach(b=>b.classList.toggle('active',b.dataset.effect===type));
    if(!force&&LFX.editorKey===key)return;LFX.editorKey=key;lfClear('effect:');lfClear('output:');
    const meta=LFX.schemas.effects?.[type],schema=meta?.schema||{},unsupported=[];lf('lfEffectFields').replaceChildren();lf('lfAdvancedFields').replaceChildren();
    for(const[name,definition]of Object.entries(schema.properties||{})){
        if(name==='controller_palette')continue;
        if(meta.hidden_keys?.includes(name)||meta.permitted_keys?.length&&!meta.permitted_keys.includes(name))continue;
        const fieldKey=`effect:${id}:${type}:${name}`;
        const control=lfField(fieldKey,name,definition,schema,()=>LFX.virtuals[id]?.effect?.config?.[name],value=>{const patch={[name]:value};lfSchedule(fieldKey,host=>lfRpc(host,'PUT',`/api/virtuals/${encodeURIComponent(id)}/effects`,{type,config:patch}));});
        if(control)(meta.advanced_keys?.includes(name)||name==='advanced'?lf('lfAdvancedFields'):lf('lfEffectFields')).append(control);else if(!definition.readOnly)unsupported.push(name);
    }
    lf('lfEffectUnsupported').textContent=!type?'Select an effect to get started.':unsupported.length?`Not editable in this panel: ${unsupported.join(', ')}. Open the full LedFx interface for these fields.`:'';
    lf('lfVirtualFields').replaceChildren();const outputSchema=LFX.schemas.virtuals?.schema||{};
    for(const[name,definition]of Object.entries(outputSchema.properties||{})){
        if(['name','icon_name','max_brightness'].includes(name))continue;
        const fieldKey=`output:${id}:${name}`;const c=lfField(fieldKey,name,definition,outputSchema,()=>LFX.virtuals[id]?.config?.[name],value=>lfSchedule(fieldKey,host=>lfRpc(host,'POST','/api/virtuals',{id,config:{[name]:value}})));if(c)lf('lfVirtualFields').append(c);
    }
    lfLoadPresets(id,type);lfPaletteRender();
}
async function lfLoadPresets(id,type){
    const select=lf('lfPreset'),epoch=LFX.epoch;select.disabled=true;select.replaceChildren(lfNode('option',type?'Loading presets…':'Select an effect first'));LFX.activePresets={};if(!type)return;
    try{const result=await lfRead(`/api/effects/${encodeURIComponent(type)}/presets`);if(epoch!==LFX.epoch||LFX.selected!==id||LFX.virtuals[id]?.effect?.type!==type)return;
        const first=lfNode('option','Choose a preset');first.value='';select.replaceChildren(first);for(const[category,entries]of [['Built in',result.ledfx_presets],['Your presets',result.user_presets]]){const group=lfNode('optgroup');group.label=category;for(const[key,preset]of Object.entries(entries||{})){const option=lfNode('option',preset.name||key);option.value=`${category}:${key}`;LFX.activePresets[option.value]=preset;group.append(option);}if(group.children.length)select.append(group);}select.disabled=false;
    }catch{if(epoch===LFX.epoch&&LFX.selected===id){select.replaceChildren(lfNode('option','Presets not available'));select.disabled=true;}}
}
function lfAudio(){
    lfClear('audio:');lf('lfAudioFields').replaceChildren();
    const choices=LFX.audio.devices||{},wrap=lfNode('div',undefined,'lf-setting wide'),label=lfNode('label','Audio input'),select=lfNode('select');select.id='lfAudioDevice';label.htmlFor=select.id;
    if(LFX.audio.controller_follow_windows!==undefined){
        const option=lfNode('option','Follow Windows playback');
        option.value='windows-default';select.append(option);
    }
    for(const[id,name]of Object.entries(choices)){const o=lfNode('option',name);o.value=id;select.append(o);}wrap.append(label,select);lf('lfAudioFields').append(wrap);
    lfBind('audio:device',select,()=>LFX.audio.controller_follow_windows?'windows-default':LFX.audio.active_device_index,v=>select.value=String(v));
    select.addEventListener('change',()=>{
        const device=select.value==='windows-default'?select.value:Number(select.value);
        lfAction(select,'audio:device',host=>lfRpc(host,'PUT','/api/audio/devices',{audio_device:device}),false);
    });
    const schema=LFX.schemas.audio?.schema||{};
    for(const name of ['delay_ms','min_volume']){const definition=schema.properties?.[name];if(!definition)continue;const key=`audio:${name}`;const c=lfField(key,name,definition,schema,()=>LFX.config.audio?.[name],value=>lfSchedule(key,host=>lfRpc(host,'PUT','/api/config',{audio:{[name]:value}}),false));if(c)lf('lfAudioFields').append(c);}
}
function lfAudioStatus(){
    const audio=LFX.audio;
    lf('lfAudioNote').textContent=audio.controller_audio_error||
        (audio.active_device_name?`Listening to ${audio.active_device_name}.`:'Select the input that carries your music.');
}
function lfScenes(){
    const signature=JSON.stringify(LFX.scenes);if(lf('lfScenes').dataset.signature===signature||lf('lfScenes').contains(document.activeElement))return;lf('lfScenes').dataset.signature=signature;lf('lfScenes').replaceChildren();
    for(const[id,s]of Object.entries(LFX.scenes)){const card=lfNode('article',undefined,`lf-scene ${s.active?'active':''}`);card.append(lfNode('div','✦','lf-scene-icon'),lfNode('h4',s.name),lfNode('p',`${Object.keys(s.virtuals||{}).length} outputs${s.active?' · Active scene':''}`));const actions=lfNode('div',undefined,'lf-scene-actions'),activate=lfNode('button',s.active?'Play again':'Activate','btn btn-primary'),remove=lfNode('button','Delete','btn lf-delete');
        activate.addEventListener('click',()=>lfAction(activate,`scene:${id}:activate`,host=>lfRpc(host,'PUT','/api/scenes',{id,action:'activate'})));
        remove.addEventListener('click',()=>{if(!window.confirm(`Delete “${s.name}”? A backup will be kept and you can restore it here.`))return;lfAction(remove,`scene:${id}:delete`,async host=>{await lfRpc(host,'DELETE','/api/scenes',{id});LFX.deleted={host,scene:JSON.parse(JSON.stringify(s))};lf('lfSceneUndo').hidden=false;},false);});
        actions.append(activate,remove);card.append(actions);lf('lfScenes').append(card);
    }
    if(!Object.keys(LFX.scenes).length)lf('lfScenes').append(lfNode('div','Your scenes will appear here. Save the current setup to create your first one.','lf-empty'));
}
async function lfRefresh(duringConnect=false){
    // A failed initial connection stays actionable instead of flashing Connecting every 2s.
    if(!duringConnect&&!LFX.schemas.effects)return;
    if(LFX.busy||LFX.connecting&&!duringConnect||!LFX.host)return;LFX.busy=true;const epoch=LFX.epoch,revision=LFX.revision,host=LFX.host;
    try{
        const [virtuals,devices,scenes,audio,config]=await Promise.all(['/api/virtuals','/api/devices','/api/scenes','/api/audio/devices','/api/config'].map(path=>lfRpc(host,'GET',path)));
        if(epoch!==LFX.epoch||revision!==LFX.revision)return;
        const audioInventoryChanged=JSON.stringify(LFX.audio.devices)!==JSON.stringify(audio.devices)||
            (LFX.audio.controller_follow_windows===undefined)!==(audio.controller_follow_windows===undefined);
        LFX.virtuals=virtuals.virtuals||{};LFX.devices=devices.devices||{};LFX.scenes=scenes.scenes||{};LFX.audio=audio;LFX.config=config;LFX.paused=!!virtuals.paused;
        if(!LFX.virtuals[LFX.selected])LFX.selected=Object.keys(LFX.virtuals)[0]||null;
        lfOnline(true);lf('lfWorkspace').hidden=false;lf('lfPause').textContent=LFX.paused?'Resume all lights':'Pause all lights';
        lfVirtualList();lfEditor();lfScenes();if(audioInventoryChanged)lfAudio();lfAudioStatus();lfSync();lfPaletteSync();lf('lfUpdated').textContent=`Synced ${new Date().toLocaleTimeString()} · updates every 2s`;
    }catch(error){if(epoch===LFX.epoch){lfOnline(false);lfMessage(error.message,true);}}finally{LFX.busy=false;}
}
async function lfConnect(host=lf('lfHost').value){
    if(LFX.connecting)return;
    LFX.connecting=true;const button=lf('lfConnect');button.disabled=true;button.textContent='Connecting…';const epoch=++LFX.epoch;
    try{
        await lfFlush();LFX.host=host.trim().replace(/\/$/,'');LFX.schemas={};LFX.owned=null;LFX.editorKey=null;LFX.deleted=null;LFX.bindings.clear();lf('lfSceneUndo').hidden=true;LFX.busy=false;
        const info=await lfRead('/api/info');let schemas;
        try{schemas=await lfRead('/api/schemas');}catch(error){if(error.status!==404)throw error;schemas=await lfRead('/api/schema');}
        if(epoch!==LFX.epoch)return;LFX.schemas=schemas;LFX.audio={};lf('lfHost').value=LFX.host;
        try{localStorage.setItem('esp32.ledfx.host',LFX.host);}catch{}
        lf('lfServiceName').textContent=info.name||'LedFx';lf('lfVersion').textContent=`LedFx ${info.version||'version not reported'}`;lf('lfNative').href=LFX.host;lf('lfVirtuals').dataset.signature='';lfBuildEffectOptions();
        const globalSchema=schemas.core?.schema?.properties?.global_brightness;lf('lfBrightness').closest('label').hidden=!globalSchema;
        lfBind('global:brightness',lf('lfBrightness'),()=>LFX.config.global_brightness,v=>{lf('lfBrightness').value=v;lf('lfBrightnessValue').textContent=`${Math.round(v*100)}%`;});
        lfMessage('Connected. Choose a light to edit. Lighting changes hand the strip to LedFx; audio settings only affect how lights listen.');
        await lfRefresh(true);return LFX.online;
    }catch(error){if(epoch===LFX.epoch){lfOnline(false);lf('lfWorkspace').hidden=true;lfMessage(error.message,true);}}finally{LFX.connecting=false;button.disabled=false;button.textContent='Connect';}
}
async function lfAutoConnect(saved){
    // Discover the controller's live service; storage belongs to each browser and
    // cannot reliably tell a fresh browser which port the controller is using.
    let running;try{const state=await apiGet('/api/ledfx');if(state.active&&!state.error)running=state.url;}catch{}
    const host=saved||running||'http://127.0.0.1:8888';lf('lfHost').value=host;
    if(!await lfConnect(host)&&running&&running!==host){lf('lfHost').value=running;await lfConnect(running);}
}
function lfInit(){
    if(!lf('ledfxPanel'))return;let saved;try{saved=localStorage.getItem('esp32.ledfx.host');}catch{}lf('lfHost').value=saved||'http://127.0.0.1:8888';
    lfPaletteInit();
    lf('lfConnect').addEventListener('click',()=>lfConnect());lf('lfHost').addEventListener('keydown',e=>{if(e.key==='Enter')lfConnect();});
    lf('lfManaged').addEventListener('click',async e=>{const button=e.target;button.disabled=true;try{await lfFlush();await apiPost('/api/ledfx',{enabled:true});for(let n=0;n<45;n++){const state=await apiGet('/api/ledfx');if(state.active){lf('lfHost').value=state.url;await lfConnect(state.url);return;}await new Promise(resolve=>setTimeout(resolve,500));}throw new Error('LedFx is still starting. Try Connect on port 8889.');}catch(error){lfMessage(error.message,true);}finally{button.disabled=false;}});
    lf('lfClaim').addEventListener('click',e=>lfAction(e.target,'claim',async host=>{LFX.owned=null;await lfClaim(host);lfMessage('LedFx now controls the lights. The controller is no longer sending competing frames.');},false));
    lf('lfReturn').addEventListener('click',e=>lfAction(e.target,'return',async()=>{await apiPost('/api/ledfx',{enabled:false});LFX.owned=null;lfMessage('Returning the strip to the controller effects.');},false));
    lf('lfPause').addEventListener('click',e=>lfAction(e.target,'global:pause',host=>lfRpc(host,'PUT','/api/virtuals')));
    lf('lfBrightness').addEventListener('input',e=>{const value=Number(e.target.value);lf('lfBrightnessValue').textContent=`${Math.round(value*100)}%`;lfSchedule('global:brightness',host=>lfRpc(host,'PUT','/api/config',{global_brightness:value}));});
    lf('lfEffect').addEventListener('change',async e=>{const id=LFX.selected,type=e.target.value;if(!id||!type)return;const key=`effect-type:${id}`;lf('lfEffectFields').inert=true;lf('lfAdvancedFields').inert=true;await lfAction(e.target,key,host=>lfRpc(host,'POST',`/api/virtuals/${encodeURIComponent(id)}/effects`,{type}));LFX.editorKey=null;await lfRefresh();lf('lfEffectFields').inert=false;lf('lfAdvancedFields').inert=false;});
    lf('lfPreset').addEventListener('change',async e=>{const id=LFX.selected,type=LFX.virtuals[id]?.effect?.type,preset=LFX.activePresets[e.target.value];if(!type||!preset)return;await lfAction(e.target,`effect-type:${id}`,host=>lfRpc(host,'POST',`/api/virtuals/${encodeURIComponent(id)}/effects`,{type,config:preset.config}));LFX.editorKey=null;await lfRefresh();});
    lf('lfResetEffect').addEventListener('click',async e=>{const id=LFX.selected,type=LFX.virtuals[id]?.effect?.type;if(!type)return;await lfAction(e.target,`effect-type:${id}`,host=>lfRpc(host,'POST',`/api/virtuals/${encodeURIComponent(id)}/effects`,{type,config:{}}));LFX.editorKey=null;await lfRefresh();});
    lf('lfSceneSave').addEventListener('click',e=>{const name=lf('lfSceneName').value.trim();if(!name){lf('lfSceneName').focus();return;}lfAction(e.target,'scene:save',async host=>{await lfRpc(host,'POST','/api/scenes',{name,snapshot:true});lf('lfSceneName').value='';},false);});
    lf('lfSceneUndo').addEventListener('click',e=>{const deleted=LFX.deleted;if(!deleted)return;lfAction(e.target,'scene:undo',async host=>{if(host!==deleted.host)throw new Error('Reconnect to the original LedFx server to restore this scene.');await lfRpc(host,'POST','/api/scenes',{name:deleted.scene.name,virtuals:deleted.scene.virtuals,snapshot:false});LFX.deleted=null;e.target.hidden=true;},false);});
    document.querySelectorAll('[data-lf-tab]').forEach(button=>button.addEventListener('click',()=>{document.querySelectorAll('[data-lf-tab]').forEach(b=>{const active=b===button;b.classList.toggle('active',active);b.setAttribute('aria-selected',String(active));lf(`lf-${b.dataset.lfTab}`).hidden=!active;});}));
    document.addEventListener('visibilitychange',()=>{if(!document.hidden&&LFX.host)lfRefresh();});setInterval(()=>{if(!document.hidden&&LFX.host&&!lf('ledfxPanel').hidden)lfRefresh();},2000);lfAutoConnect(saved);
}
document.addEventListener('DOMContentLoaded',lfInit);
