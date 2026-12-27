const {test}=require('node:test');const assert=require('node:assert/strict');const vm=require('node:vm');const fs=require('node:fs');const path=require('node:path');
function harness(){
    class Node{constructor(tag){this.tagName=tag;this.children=[];this.value='';this.dataset={};this.events={};this.classList={add(){},toggle(){}};}append(...children){for(const c of children){if(c&&typeof c==='object')c.parentNode=this;this.children.push(c);}}replaceChildren(...c){this.children=[];this.append(...c);}setAttribute(){}addEventListener(name,fn){this.events[name]=fn;}dispatchEvent(e){this.events[e.type]?.({target:this});}}
    const nodes=new Map(),timers=new Map();let n=0;
    const context=vm.createContext({document:{activeElement:null,getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Node('div'));return nodes.get(id);},createElement:t=>new Node(t),createTextNode:text=>({textContent:text}),addEventListener(){}},setTimeout:fn=>{timers.set(++n,fn);return n;},clearTimeout:id=>timers.delete(id),console,Event:class{constructor(type){this.type=type;}}});
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/ledfx.js'),'utf8'),context);
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/ledfx-palettes.js'),'utf8'),context);
    return {run:code=>vm.runInContext(code,context),context,nodes,timers};
}
test('schema renderer uses numeric bounds, true booleans, enums, and color values',()=>{
    const h=harness();
    h.run("var saved=[];var field=lfField('speed','speed',{type:'integer',minimum:1,maximum:10,default:3,title:'Speed'},{},()=>3,v=>saved.push(v));var input=field.children[1]");
    assert.equal(h.run('input.type'),'range');assert.equal(h.run('input.step'),1);
    h.run("input.value='7';input.events.input({target:input})");assert.equal(h.run('saved[0]'),7);
    h.run("var flag=lfField('mirror','mirror',{type:'boolean',default:false},{},()=>false,v=>saved.push(v));flag.children[1].checked=true;flag.children[1].events.change()");assert.equal(h.run('saved[1]'),true);
    assert.equal(h.run("lfField('read','read',{type:'string',readOnly:true},{},()=>'',()=>{})"),null);
});
test('standard schema references and nullable fields remain correctly typed',()=>{
    const h=harness();
    assert.equal(h.run("lfSchema({$ref:'#/$defs/Speed'},{$defs:{Speed:{type:'number',minimum:0,maximum:1}}}).maximum"),1);
    assert.equal(h.run("lfSchema({anyOf:[{type:'boolean'},{type:'null'}]}).nullable"),true);
    assert.equal(h.run("lfSchema({type:'float'}).type"),'number');
});
test('poll sync leaves focused and pending controls alone',()=>{
    const h=harness();h.run("var input={value:25};lfBind('volume',input,()=>80,v=>input.value=v);document.activeElement=input;lfSync()");assert.equal(h.run('input.value'),25);
    h.run("document.activeElement=null;LFX.dirty.add('volume');lfSync()");assert.equal(h.run('input.value'),25);
    h.run("LFX.dirty.clear();lfSync()");assert.equal(h.run('input.value'),80);
});
test('old write acknowledgement cannot clear a newer pending edit',async()=>{
    const h=harness();h.run("LFX.host='http://127.0.0.1:8889';var finishFirst,finishSecond;var first=lfQueue('gain',()=>new Promise(resolve=>finishFirst=resolve),false)");
    await Promise.resolve();await Promise.resolve();
    h.run("var second=lfQueue('gain',()=>new Promise(resolve=>finishSecond=resolve),false);finishFirst()");
    await h.run('first');assert.equal(h.run("LFX.dirty.has('gain')"),true);
    await Promise.resolve();await Promise.resolve();h.run('finishSecond()');await h.run('second');assert.equal(h.run("LFX.dirty.has('gain')"),false);
});

test('fresh browser discovers the running controller port without changing routing',async()=>{
    const h=harness();h.run("var connections=[];var apiGet=async()=>({active:true,url:'http://127.0.0.1:8889'});lfConnect=async host=>{connections.push(host);return true;}");
    await h.run('lfAutoConnect(null)');
    assert.deepEqual(Array.from(h.run('connections')),['http://127.0.0.1:8889']);
});

test('stale saved port falls back to the live service, but working custom port is preserved',async()=>{
    const h=harness();h.run("var connections=[];var apiGet=async()=>({active:true,url:'http://127.0.0.1:8889'});lfConnect=async host=>{connections.push(host);return host.endsWith('8889');}");
    await h.run("lfAutoConnect('http://127.0.0.1:8888')");
    assert.deepEqual(Array.from(h.run('connections')),['http://127.0.0.1:8888','http://127.0.0.1:8889']);
    h.run('connections=[];lfConnect=async host=>{connections.push(host);return true;}');
    await h.run("lfAutoConnect('http://127.0.0.1:8888')");
    assert.deepEqual(Array.from(h.run('connections')),['http://127.0.0.1:8888']);
});

test('unreachable initial host leaves Connect enabled and polling does not restart connection',async()=>{
    const h=harness();h.run("lfRpc=async()=>{throw new Error('LedFx not reachable');}");
    await h.run("lfConnect('http://127.0.0.1:8888')");
    assert.equal(h.run('LFX.connecting'),false);
    assert.equal(h.nodes.get('lfConnect').disabled,false);
    assert.equal(h.nodes.get('lfConnect').textContent,'Connect');
    h.run('var reconnects=0;lfConnect=async()=>{reconnects++;}');
    await h.run('lfRefresh()');await h.run('lfRefresh()');
    assert.equal(h.run('reconnects'),0);
});

test('connection guard prevents overlapping attempts while queued edits settle',async()=>{
    const h=harness();h.run("var finishFlush;lfFlush=()=>new Promise(resolve=>finishFlush=resolve);lfRpc=async()=>{throw new Error('offline');};var first=lfConnect('http://127.0.0.1:8888')");
    await h.run("lfConnect('http://127.0.0.1:8889')");
    h.run('finishFlush()');await h.run('first');
    assert.equal(h.run('LFX.host'),'http://127.0.0.1:8888');
});

test('palettes interpolate real colours and only patch supported foreground fields',()=>{
    const h=harness();h.run("var gradient='linear-gradient(90deg,rgb(255,0,0) 0%,rgb(0,0,255) 100%)';LFX.schemas.effects={energy:{schema:{properties:{color_lows:{format:'color'},color_mids:{format:'color'},color_high:{format:'color'},color_cycler:{type:'boolean'},background_color:{format:'color'}}}},wavelength:{schema:{properties:{gradient:{format:'gradient'}}}},spectrum:{schema:{properties:{background_color:{format:'color'}}}}};");
    assert.equal(h.run("JSON.stringify(lfPalettePatch('energy',gradient))"),JSON.stringify({color_lows:'#ff0000',color_mids:'#800080',color_high:'#0000ff',color_cycler:false}));
    assert.equal(h.run("lfPalettePatch('wavelength',gradient).gradient"),h.run('gradient'));
    assert.equal(h.run("JSON.stringify(lfPalettePatch('spectrum',gradient))"),'{}');
    assert.equal(h.run("lfPalettePatch('energy',null,'#12ab34').color_high"),'#12ab34');
});

test('palette sampling clamps short and single-colour gradients and respects hidden fields',()=>{
    const h=harness();
    assert.equal(h.run("lfPaletteSample(lfPaletteStops('linear-gradient(90deg,#123456 0%)'),1)"),'#123456');
    h.run("LFX.schemas.effects={hidden:{hidden_keys:['color'],schema:{properties:{color:{format:'color'}}}}}");
    assert.equal(h.run("JSON.stringify(lfPalettePatch('hidden',null,'#ffffff'))"),'{}');
});

test('fixed-colour palettes never replace the chosen effect',async()=>{
    const h=harness();h.run("LFX.selected='strip';LFX.virtuals={strip:{effect:{type:'spectrum',config:{}}}};LFX.schemas.effects={spectrum:{schema:{properties:{background_color:{format:'color'}}}},wavelength:{schema:{properties:{gradient:{format:'gradient'}}}}};var writes=[];lfRpc=async(...args)=>writes.push(args);");
    await h.run("lfPaletteApply({},'linear-gradient(90deg,#ff0000 0%,#0000ff 100%)')");
    assert.equal(h.run('writes.length'),0);
    assert.equal(h.run('LFX.virtuals.strip.effect.type'),'spectrum');
    assert.equal(h.run("lfPaletteTarget('spectrum')"),undefined);
});

test('colour updates patch settings without sending an effect replacement',async()=>{
    const h=harness();h.run("var calls=[];lfRpc=async(...args)=>{calls.push(args);return {effect:{type:'energy'}};}");
    await h.run("lfPaletteWrite('http://127.0.0.1:8889','strip','energy',{color_lows:'#123456'})");
    assert.equal(h.run('calls[1][1]'),'PUT');
    assert.equal(h.run('calls[1][3].type'),undefined);
    assert.equal(h.run('calls[1][3].config.color_lows'),'#123456');
});

test('queued colour update is refused after the selected effect changes',async()=>{
    const h=harness();h.run("var calls=[];lfRpc=async(...args)=>{calls.push(args);return {effect:{type:'scroll'}};}");
    await assert.rejects(h.run("lfPaletteWrite('http://127.0.0.1:8889','strip','energy',{color_lows:'#123456'})"),/effect changed/);
    assert.equal(h.run('calls.length'),1);
});

test('Spectrum palette selection enables its renderer without selecting another effect',()=>{
    const h=harness();h.run("LFX.schemas.effects={spectrum:{schema:{properties:{gradient:{format:'gradient',default:'Rainbow'},palette_enabled:{type:'boolean',default:false}}}}};");
    assert.equal(h.run("lfPaletteTarget('spectrum')"),'spectrum');
    assert.equal(h.run("lfPalettePatch('spectrum',null,'#12ab34').gradient"),'#12ab34');
    assert.equal(h.run("lfPalettePatch('spectrum',null,'#12ab34').palette_enabled"),true);
});

test('managed effects use the whole palette without editing native colours',()=>{
    const h=harness();
    h.run("LFX.schemas.effects={rainbow:{schema:{properties:{controller_palette:{default:null},background_color:{format:'color'}}}},energy:{schema:{properties:{controller_palette:{default:null},color_lows:{format:'color'}}}}};var palette='linear-gradient(90deg,#ff0000 0%,#0000ff 100%)'");
    assert.equal(h.run("lfPaletteTarget('rainbow')"),'rainbow');
    assert.equal(h.run("JSON.stringify(lfPalettePatch('rainbow',palette))"),h.run('JSON.stringify({controller_palette:palette})'));
    assert.equal(h.run("JSON.stringify(lfPalettePatch('energy',null,'#12ab34'))"),'{"controller_palette":"#12ab34"}');
});
