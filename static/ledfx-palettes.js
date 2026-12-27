/* Reuse the controller's real WLED palette previews as LedFx colour values.
   WLED palette IDs are never sent to LedFx or used to change lighting ownership. */
const LF_PALETTES={items:[],error:'Loading palettes…'};
function lfPaletteStops(gradient){
    const stops=[];
    for(const m of String(gradient).matchAll(/(?:rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)|#([\da-f]{6}))\s+([\d.]+)%/gi)){
        const rgb=m[4]?[0,2,4].map(i=>parseInt(m[4].slice(i,i+2),16)):[+m[1],+m[2],+m[3]];
        if(rgb.every(v=>v<=255))stops.push({at:+m[5]/100,rgb});
    }
    return stops.sort((a,b)=>a.at-b.at);
}
function lfPaletteSample(stops,at){
    if(!stops.length)throw new Error('This palette has no colour preview.');
    const right=stops.find(s=>s.at>=at)||stops.at(-1),left=[...stops].reverse().find(s=>s.at<=at)||stops[0];
    const mix=right.at===left.at?0:Math.max(0,Math.min(1,(at-left.at)/(right.at-left.at)));
    return '#'+left.rgb.map((v,i)=>Math.round(v+(right.rgb[i]-v)*mix).toString(16).padStart(2,'0')).join('');
}
function lfPaletteProperties(type){
    const meta=LFX.schemas.effects?.[type]||{};
    return Object.fromEntries(Object.entries(meta.schema?.properties||{}).filter(([k,s])=>!s.readOnly&&!meta.hidden_keys?.includes(k)&&(!meta.permitted_keys?.length||meta.permitted_keys.includes(k))));
}
function lfPalettePatch(type,gradient,solid){
    const props=lfPaletteProperties(type),patch={},stops=solid?null:lfPaletteStops(gradient);
    if(props.controller_palette)return {controller_palette:solid||gradient};
    const groups=[['lows_color','color_lows','color_low','low_band','color_beat','color_min','color'],['color_mid','color_mids','mid_band','mids_color','hit_color','color_scan','color_bar','text_color'],['color_high','high_band','high_color','sparks_color','strobe_color','color_max']];
    if(props.gradient)patch.gradient=solid||gradient;
    groups.forEach((keys,i)=>keys.forEach(key=>{if(props[key]?.format==='color'||props[key]?.type==='color')patch[key]=solid||lfPaletteSample(stops,i/2);}));
    // Do not recolour just the background of an effect with fixed foreground colours.
    if(Object.keys(patch).length&&props.color_cycler)patch.color_cycler=false;
    if(Object.keys(patch).length&&props.palette_enabled)patch.palette_enabled=true;
    return patch;
}
function lfPaletteTarget(type){
    if(Object.keys(lfPalettePatch(type,null,'#ff0000')).length)return type;
}
function lfPaletteApply(button,gradient,solid){
    const id=LFX.selected,effect=LFX.virtuals[id]?.effect,type=lfPaletteTarget(effect?.type);
    if(!id||!type){lfMessage('This effect has fixed colours in LedFx. Your selected effect has been kept.');return;}
    const patch=lfPalettePatch(type,gradient,solid);
    return lfAction(button,`effect:${id}:${type}:palette`,async host=>{
        await lfPaletteWrite(host,id,type,patch);
        lfMessage('Colour applied. Your effect is unchanged.');
    });
}
async function lfPaletteWrite(host,id,type,patch){
    const path=`/api/virtuals/${encodeURIComponent(id)}/effects`,current=await lfRpc(host,'GET',path);
    if(current.effect?.type!==type)throw new Error('The effect changed. Choose the colour again for the current effect.');
    // Omitting type makes this a settings-only update: it cannot replace an effect.
    return lfRpc(host,'PUT',path,{config:patch});
}
function lfPaletteRender(){
    if(!lf('lfPaletteList'))return;
    const type=LFX.virtuals[LFX.selected]?.effect?.type,props=lfPaletteProperties(type);
    const supported=Object.keys(lfPalettePatch(type,null,'#ff0000')).length>0,target=lfPaletteTarget(type),available=!!LFX.selected&&!!target;
    lf('lfPaletteReset').hidden=!supported;lf('lfPaletteReset').disabled=!supported;lf('lfSolid').disabled=!available;
    lf('lfPaletteSearch').closest('label').hidden=!available;lf('lfPaletteList').hidden=!available;lf('lfSolidLabel').hidden=!available;
    lf('lfPaletteNote').textContent=!available
        ?'This LedFx instance offers no palette control for this effect. Use the controller’s LedFx to recolour it.'
        :props.controller_palette||props.gradient
            ?'Pick a palette to change the colours while keeping the effect.'
            :'The palette supplies the colours this effect supports.';
    const search=lf('lfPaletteSearch').value.trim().toLowerCase(),list=lf('lfPaletteList');list.replaceChildren();
    for(const item of LF_PALETTES.items.filter(p=>p.name.toLowerCase().includes(search))){
        const button=lfNode('button',undefined,'lf-palette-item'),label=lfNode('span',item.name+(item.dynamic?' · snapshot':'')),bar=lfNode('span',undefined,'lf-palette-bar');
        button.type='button';button.disabled=!available;button.dataset.palette=item.value;button.setAttribute('aria-label',`Use ${item.name} palette`);bar.style.background=item.gradient;button.append(label,bar);
        button.addEventListener('click',()=>lfPaletteApply(button,item.gradient));list.append(button);
    }
    if(!list.children.length)list.append(lfNode('p',LF_PALETTES.items.length?'No matching palettes.':LF_PALETTES.error,'lf-help'));
    lfPaletteSync();
}
function lfPaletteSync(){
    const effect=LFX.virtuals[LFX.selected]?.effect;if(!effect||!lf('lfPaletteList'))return;
    const key=`effect:${LFX.selected}:${effect.type}:palette`;if(LFX.dirty.has(key))return;
    const match=LF_PALETTES.items.find(item=>{const patch=lfPalettePatch(effect.type,item.gradient);return Object.keys(patch).length&&Object.entries(patch).every(([k,v])=>String(effect.config[k]).toLowerCase()===String(v).toLowerCase());});
    for(const b of lf('lfPaletteList').querySelectorAll('button')){const active=!!match&&b.dataset.palette===match.value;b.classList.toggle('active',active);b.setAttribute('aria-pressed',String(active));}
    lf('lfPaletteSelection').textContent=match?match.name:effect.config.controller_palette?'Custom colour':'Effect colours';
}
async function lfPaletteInit(){
    lf('lfPaletteSearch').addEventListener('input',lfPaletteRender);
    lf('lfSolid').addEventListener('change',e=>lfPaletteApply(e.target,null,e.target.value));
    lf('lfPaletteReset').addEventListener('click',e=>{
        const id=LFX.selected,type=LFX.virtuals[id]?.effect?.type,props=lfPaletteProperties(type),keys=Object.keys(lfPalettePatch(type,null,'#ff0000'));
        const patch=props.controller_palette?{controller_palette:null}:
            Object.fromEntries(keys.filter(k=>props[k]?.default!==undefined).map(k=>[k,props[k].default]));
        if(keys.length)lfAction(e.target,`effect:${id}:${type}:palette`,host=>lfPaletteWrite(host,id,type,patch));
    });
    try{const data=await apiGet('/api/palettes');LF_PALETTES.items=(data.items||[]).filter(p=>lfPaletteStops(p.gradient).length);LF_PALETTES.error='No palettes available. Check the WLED connection.';}catch{LF_PALETTES.error='Palettes unavailable. Check the WLED connection and reload.';}
    lfPaletteRender();
}
