/* Sound Settings controller: real Core Audio operations, DSP profiles and meters. */

const SOUND = {
    data: null,
    devices: [],
    roles: { speaker: null, amplifier: null },
    profiles: {},
    presets: [],
    frequencies: [],
    eqDeviceId: null,
    captureId: null,
    profile: null,
    saveTimer: null,
    pollBusy: false,
    routingDirty: false,
    routingBusy: false,
    revision: 0,
    profileSaves: {},
    profileChains: {},
    controls: {},
    deviceDirty: new Set(),
    initializedConfig: false,
    needsRebuild: false,
    masterHoldUntil: 0,
    masterBusy: false,
    bassBeforeBoost: {},
};

const flatProfile = () => ({
    enabled: false, preset: 'flat', bands: Array(10).fill(0), preamp: 0,
    bass_boost: 0, treble: 0, delay_ms: 0, mono: false,
    clipping_protection: true, loudness_normalization: false, limiter: false,
    movement:false, movement_speed:.15, movement_depth:.7, quiet_pauses:true,
});
const byId = id => document.getElementById(id);
const clamp = (v, a, b) => Math.max(a, Math.min(b, Number(v) || 0));
const deviceById = id => SOUND.devices.find(d => d.id === id);

function db(v) { return `${Number(v).toFixed(1)} dB`; }
function hz(v) { return v >= 1000 ? `${v / 1000}k` : String(v); }

async function soundPost(path, payload) {
    const res = await apiPost(path, payload);
    if (res.success === false) throw new Error(res.error || 'Audio operation failed');
    return res;
}

function setHealth(data) {
    const routingMode = data.routing_mode || 'legacy';
    const router = data.router || {};
    const routerHealth = byId('routerHealth');
    const direct = routingMode !== 'legacy';
    routerHealth.classList.toggle('offline', !(routingMode === 'dual' && router.running));
    routerHealth.classList.toggle('warning', false);
    routerHealth.innerHTML = `<i></i>${routingMode === 'dual' && router.running ? 'Dual sound is ON' : 'Dual sound is OFF'}`;
    const primaryMessage=byId('dualSoundMessage');
    const activeIds=new Set((data.outputs?.devices||[]).filter(device=>device.active).map(device=>device.id));
    const missingOutput=(['speaker','amplifier'].find(role=>data.roles?.[role]&&!activeIds.has(data.roles[role])));
    if(primaryMessage)primaryMessage.textContent=missingOutput&&!router.running
        ? `${missingOutput==='amplifier'?'Amplifier (front port)':'Speakers (back port)'} is missing in Windows. Reconnect or enable it, then click Turn on dual sound.`
        :router.degraded?'One output disconnected. The app is trying to reconnect it.':router.error&&!router.running?'Could not connect both outputs. Open Advanced for details.':'Windows volume controls both outputs when dual sound is on.';
    const advancedHealth=byId('routingHealthAdvanced');
    if(advancedHealth)advancedHealth.textContent=routingMode==='dual'?'Both outputs':routingMode==='amplifier'?'Amplifier only':'Normal Windows sound';
    const powerButton=byId('dualSoundBtn');
    if(powerButton){powerButton.textContent=routingMode==='dual'&&router.running?'Turn off dual sound':'Turn on dual sound';if(powerButton.dataset)powerButton.dataset.enabled=String(routingMode==='dual'&&router.running);}
    const routingDescription = byId('routingDescription');
    const setup = byId('routerSetup');
    if (!SOUND.routingDirty && !SOUND.routingBusy && document.activeElement !== byId('routingMode')) byId('routingMode').value = routingMode;
    if (routingMode === 'legacy') {
        routingDescription.textContent = 'Legacy mode uses normal Windows routing. Stereo Mix mirroring remains coupled to the default endpoint and is not independent.';
    } else {
        routingDescription.textContent = 'The app captures CABLE Output once at 48 kHz float32, then applies independent DSP and software level to each physical output.';
    }
    const installed = !!router.vb_cable?.vb_cable_installed;
    setup.textContent = installed
        ? (router.error_detail ? `${router.error_detail.hresult || router.error_detail.type}: ${router.error_detail.message}. ${router.error_detail.suggested_fix}` : router.error || (router.running ? 'Both outputs are connected.' : 'Click Turn on dual sound to connect both outputs.'))
        : 'The free VB-Cable driver is missing. Install it, restart Windows, then try again.';
    const defaultWarn = byId('defaultDeviceWarning');
    if (defaultWarn) {
        const showDefaultWarn = direct && installed && !!router.running && data.default_is_cable === false;
        defaultWarn.hidden = !showDefaultWarn;
        if (showDefaultWarn && byId('defaultDeviceWarningText')) {
            byId('defaultDeviceWarningText').textContent = 'Windows volume keys are controlling another output. Click Fix Windows volume.';
        }
    }

    const core = byId('coreAudioHealth');
    core.classList.toggle('offline', !data.outputs?.available);
    core.innerHTML = `<i></i>${data.outputs?.available ? 'Core Audio online' : 'Core Audio unavailable'}`;

    const dsp = data.dsp || {};
    const health = byId('dspHealth');
    const panel = byId('dspStatusPanel');
    panel.classList.toggle('ready', !!dsp.active);
    health.classList.toggle('warning', !dsp.active);
    health.classList.toggle('offline', !dsp.installed);
    health.innerHTML = `<i></i>${dsp.active ? 'DSP streaming' : (dsp.configured ? 'APO configured · unverified' : (direct ? 'Router DSP stopped' : 'DSP setup required'))}`;
    byId('dspStatusTitle').textContent = direct ? (router.running ? 'In-app DSP is streaming at 48 kHz' : 'In-app DSP is stopped') : dsp.configured ? 'APO configuration saved — audible effect unverified' : dsp.active
        ? 'Equalizer APO verified on the measured path'
        : dsp.installed
            ? 'Equalizer APO found — connect this controller'
            : 'Real DSP needs Equalizer APO';
    byId('dspStatusText').textContent = direct
        ? 'Each routed output uses its own app DSP. The managed APO include is bypassed. Unrelated APO/Realtek effects remain as configured; acoustic output still needs a listening check.'
        : dsp.configured ? 'The managed include exists. This alone does not prove audible processing. Check the device registration and the real-path measurement below.' : dsp.active
        ? `Profiles are applied through ${dsp.generated_file || 'the managed APO include file'}.`
        : dsp.installed
            ? 'Enable both Realtek outputs in Equalizer APO Configurator, then save any profile. Administrator access may be needed once.'
            : 'EQ profiles are saved, but no sound is changed until Equalizer APO is installed and enabled for both Realtek outputs.';
    byId('dspInstallLink').hidden = direct || dsp.installed;
    byId('couplingTestBtn').textContent = 'Probe Windows endpoint sliders (not audio gain)';
    const backups = data.apo?.backups || [];
    const restore = byId('apoBackup');
    if (document.activeElement !== restore && restore.options.length !== backups.length) restore.innerHTML = backups.map(name=>`<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join('');
    byId('restoreApoBtn').disabled = direct || !backups.length;
    const verification = data.verification || {};
    byId('audioVerification').textContent = JSON.stringify(verification, null, 2);
    byId('routerCounters').textContent = Object.entries(router.outputs || {}).map(([role,s])=>`${role}: ${s.frames_played || 0} frames · underruns ${s.underflows || 0} · buffer underruns ${s.ring_underruns || 0} · headroom ${s.headroom_db || 0} dB · RMS ${(s.rms || 0).toFixed(6)}`).join(' | ');
    syncMasterUI(data);
}

function syncMasterUI(data) {
    const slider = byId('masterVolume');
    const label = byId('masterValue');
    const muteBtn = byId('masterMuteBtn');
    const busy = SOUND.masterBusy || !!deviceTimers.master || Date.now() < SOUND.masterHoldUntil || document.activeElement === slider;
    if (!busy && data.master_volume !== undefined && data.master_volume !== null) {
        const v = Math.round(Number(data.master_volume));
        slider.value = data.master_volume;
        label.textContent = data.master_mute ? `${v}% (Muted)` : `${v}%`;
    } else if (!busy && muteBtn) {
        const v = Math.round(Number(slider.value || 0));
        label.textContent = data.master_mute ? `${v}% (Muted)` : `${v}%`;
    }
    if (muteBtn && !SOUND.masterBusy) {
        const muted = !!data.master_mute;
        muteBtn.classList.toggle('muted', muted);
        muteBtn.textContent = muted ? '🔇' : '🔊';
        muteBtn.title = muted ? 'Unmute Windows master' : 'Mute Windows master';
    }
}

function roleOptions(role, current) {
    return SOUND.devices.filter(d => d.active && !d.name.toLowerCase().includes('cable')).map(d =>
        `<option value="${escapeHtml(d.id)}" ${d.id === current ? 'selected' : ''}>${escapeHtml(d.name)}</option>`
    ).join('');
}
function escapeHtml(value) {
    const node = document.createElement('div'); node.textContent = String(value); return node.innerHTML;
}

function renderDeviceCards() {
    const grid = byId('audioDeviceGrid');
    const specs = [
        ['speaker', 'Speakers (back port)', 'Back port', '◖'],
        ['amplifier', 'Amplifier (front port)', 'Front port', '◉'],
    ];
    grid.innerHTML = specs.map(([role, title, subtitle, icon]) => {
        const id = SOUND.roles[role];
        const d = deviceById(id) || {};
        const direct = SOUND.data?.routing_mode !== 'legacy';
        const routed = !direct || !!SOUND.data?.router?.outputs?.[role]?.running;
        const recovering = direct && !!SOUND.data?.router?.outputs?.[role]?.recovering;
        const usable = !!d.active && routed;
        const control = Object.assign({volume:100,mute:false,gain_trim_db:0,balance:0}, SOUND.controls[id] || {});
        const shownVolume = direct ? control.volume : (d.volume ?? 0);
        const shownMute = direct ? control.mute : d.mute;
        const badgeText = !d.active ? 'Unavailable' : routed ? 'Connected' : (recovering ? 'Recovering…' : 'Not currently routed');
        return `<article class="panel audio-device-card ${role}" data-role="${role}" data-device="${escapeHtml(id || '')}">
            <div class="device-card-head">
                <div class="device-avatar">${icon}</div>
                <div class="device-title"><h3>${title}</h3><p title="${escapeHtml(d.name || '')}">${subtitle}${direct ? ' · Volume on this output' : ''}</p>
                    <div class="device-badges"><span class="device-badge">${badgeText}</span>${d.is_default ? '<span class="device-badge secondary">Windows default</span>' : ''}</div>
                </div>
                <button class="icon-btn ${shownMute ? 'muted' : ''}" data-action="mute" ${!usable?'disabled':''} title="${shownMute ? 'Unmute' : 'Mute'}">${shownMute ? '🔇' : '🔊'}</button>
            </div>
            <div class="device-volume-line"><input type="range" data-action="volume" min="0" max="100" value="${shownVolume}" ${!usable ? 'disabled' : ''}><strong>${Math.round(shownVolume)}%</strong></div>
            <label class="feature-toggle"><span><strong>Boost bass</strong></span><input type="checkbox" data-action="bass_boost" ${SOUND.profiles[id]?.enabled && Number(SOUND.profiles[id]?.bass_boost || 0) >= 2 ? 'checked' : ''} ${!usable || (!direct && !SOUND.data?.dsp?.active)?'disabled':''}><i></i></label>
            ${direct ? `<div class="field advanced-card-control"><label>Loudness match <span class="range-value">${Number(control.gain_trim_db).toFixed(1)} dB</span></label><input type="range" data-action="gain_trim" min="-18" max="18" step="0.5" value="${control.gain_trim_db}" ${!usable?'disabled':''}></div>` : ''}
            <div class="level-meter"><i style="width:${Math.round((d.peak || 0) * 100)}%"></i></div>
            <div class="balance-line advanced-card-control"><span>L</span><input type="range" data-action="balance" min="-100" max="100" value="${direct ? control.balance : (d.balance || 0)}" ${!usable ? 'disabled' : ''}><span>R</span></div>
            <div class="device-card-foot advanced-card-control">
                <select data-action="role">${roleOptions(role, id)}</select>
                <button class="btn btn-sm" data-action="default" ${direct || d.is_default || !d.active ? 'disabled' : ''}>${direct ? 'Source: CABLE Input' : d.is_default ? 'Default output' : 'Make default'}</button>
            </div>
        </article>`;
    }).join('');

    grid.querySelectorAll('[data-action="volume"]').forEach(input => input.addEventListener('input', e => {
        const card = e.target.closest('.audio-device-card');
        card.querySelector('.device-volume-line strong').textContent = `${e.target.value}%`;
        debounceDevice(card.dataset.device, 'volume', Number(e.target.value));
    }));
    grid.querySelectorAll('[data-action="balance"]').forEach(input => input.addEventListener('input', e => {
        debounceDevice(e.target.closest('.audio-device-card').dataset.device, 'balance', Number(e.target.value));
    }));
    grid.querySelectorAll('[data-action="gain_trim"]').forEach(input => input.addEventListener('input', e => {
        const label=e.target.closest('.field').querySelector('.range-value'); label.textContent=`${Number(e.target.value).toFixed(1)} dB`;
        debounceDevice(e.target.closest('.audio-device-card').dataset.device, 'gain_trim', Number(e.target.value));
    }));
    grid.querySelectorAll('[data-action="bass_boost"]').forEach(input => input.addEventListener('change', e => {
        const id=e.target.closest('.audio-device-card').dataset.device;
        const profile=JSON.parse(JSON.stringify(Object.assign(flatProfile(), SOUND.profiles[id] || {})));
        if(e.target.checked){SOUND.bassBeforeBoost[id]={bass:Number(profile.bass_boost)||0,limiter:!!profile.limiter,clip:!!profile.clipping_protection};profile.bass_boost=3;profile.enabled=true;profile.limiter=true;profile.clipping_protection=false;}
        else {const previous=SOUND.bassBeforeBoost[id];profile.bass_boost=previous?.bass??0;profile.limiter=previous?.limiter??false;profile.clipping_protection=previous?.clip??true;}
        saveProfileFor(id,profile);
        if(SOUND.eqDeviceId===id)loadProfileUI();
    }));
    grid.querySelectorAll('[data-action="mute"]').forEach(btn => btn.addEventListener('click', async e => {
        const card = e.target.closest('.audio-device-card'); const d = deviceById(card.dataset.device);
        if (!d) return;
        const muted = SOUND.data?.routing_mode === 'legacy' ? d.mute : !!SOUND.controls[d.id]?.mute;
        SOUND.revision++;
        try { const r=await soundPost('/api/sound/device', { device_id: d.id, action: 'mute', value: !muted }); if(r.control)SOUND.controls[d.id]=r.control; await pollSound(true); }
        catch (err) { toast(err.message, 'error'); }
    }));
    grid.querySelectorAll('[data-action="default"]').forEach(btn => btn.addEventListener('click', async e => {
        const id = e.target.closest('.audio-device-card').dataset.device;
        try { await soundPost('/api/sound/device', { device_id: id, action: 'default' }); toast('Default Windows output changed', 'success'); await pollSound(true); }
        catch (err) { toast(err.message, 'error'); }
    }));
    grid.querySelectorAll('[data-action="role"]').forEach(select => select.addEventListener('change', async e => {
        const role = e.target.closest('.audio-device-card').dataset.role;
        SOUND.revision++;
        try { await soundPost('/api/sound/roles', { [role]: e.target.value }); SOUND.roles[role] = e.target.value; await pollSound(true); }
        catch (err) { toast(err.message, 'error'); }
    }));
}

const deviceTimers = {};
const deviceVersions = {};
const deviceChains = {};
function debounceDevice(deviceId, action, value) {
    const key = `${deviceId}:${action}`; clearTimeout(deviceTimers[key]);
    SOUND.revision++; SOUND.deviceDirty.add(key);
    const controlKey = action === 'gain_trim' ? 'gain_trim_db' : action;
    SOUND.controls[deviceId] = Object.assign({}, SOUND.controls[deviceId], {[controlKey]:value});
    const version=(deviceVersions[key]||0)+1;deviceVersions[key]=version;
    deviceTimers[key] = setTimeout(() => {
      deviceChains[key]=(deviceChains[key]||Promise.resolve()).then(async()=>{
        try { await soundPost('/api/sound/device', { device_id: deviceId, action, value }); SOUND.revision++; }
        catch (err) { toast(err.message, 'error'); }
        finally { if(version===deviceVersions[key]){SOUND.deviceDirty.delete(key);delete deviceTimers[key];} }
      });
    }, 90);
}

function populateSelectors() {
    const active = SOUND.devices.filter(d => d.active);
    const html = active.map(d => `<option value="${escapeHtml(d.id)}">${escapeHtml(d.name)}</option>`).join('');
    const eq = byId('eqOutput');
    const capture = byId('captureOutput');
    const priorEq = SOUND.eqDeviceId;
    const priorCapture = SOUND.captureId;
    const eqDevices = SOUND.data?.routing_mode==='legacy' ? active : active.filter(d=>Object.entries(SOUND.roles).some(([role,id])=>id===d.id && (SOUND.data.routing_mode==='dual'||role==='amplifier')));
    eq.innerHTML = eqDevices.map(d=>`<option value="${escapeHtml(d.id)}">${escapeHtml(SOUND.roles.speaker===d.id?'Speakers (back port)':SOUND.roles.amplifier===d.id?'Amplifier (front port)':d.name)}</option>`).join(''); capture.innerHTML = html;
    SOUND.eqDeviceId = eqDevices.some(d => d.id === priorEq) ? priorEq : eqDevices[0]?.id;
    SOUND.captureId = active.some(d => d.id === priorCapture) ? priorCapture : (SOUND.devices.find(d=>d.is_default)?.id || active[0]?.id);
    eq.value = SOUND.eqDeviceId || '';
    capture.value = SOUND.captureId || '';
    if (SOUND.data?.routing_mode !== 'legacy') {
        capture.innerHTML = '<option>Windows music (both outputs)</option>';
        capture.disabled = true;
    } else capture.disabled = false;
}

function buildPresets() {
    byId('presetStrip').innerHTML = SOUND.presets.map(p =>
        `<button class="preset-btn" data-preset="${p.id}">${escapeHtml(p.name)}</button>`).join('');
    byId('presetStrip').querySelectorAll('button').forEach(btn => btn.addEventListener('click', () => {
        const preset = SOUND.presets.find(p => p.id === btn.dataset.preset); if (!preset) return;
        SOUND.profile.preset = preset.id;
        SOUND.profile.bands = preset.bands.slice();
        if (preset.id === 'bluetooth') {
            Object.assign(SOUND.profile, {preamp:0, bass_boost:1.5, treble:.5,
                loudness_normalization:false, limiter:true, clipping_protection:false});
        }
        enableProfileForEdit();
        renderProfileUI();
        scheduleProfileSave();
    }));
}

function enableProfileForEdit() {
    if (!SOUND.profile) return;
    SOUND.profile.enabled = true;
    byId('eqEnabled').checked = true;
}

function buildBands() {
    byId('eqBands').innerHTML = SOUND.frequencies.map((frequency, i) =>
        `<label class="eq-band"><strong id="eqValue${i}">0.0</strong><input type="range" min="-12" max="12" step="0.5" value="0" data-band="${i}"><span>${hz(frequency)} Hz</span></label>`
    ).join('');
    byId('eqBands').querySelectorAll('input').forEach(input => input.addEventListener('input', e => {
        const i = Number(e.target.dataset.band); SOUND.profile.bands[i] = Number(e.target.value);
        SOUND.profile.preset = 'custom'; enableProfileForEdit();
        byId(`eqValue${i}`).textContent = Number(e.target.value).toFixed(1);
        drawEqGraph(); updatePresetButtons(); scheduleProfileSave();
    }));
}

function selectedProfile() {
    return JSON.parse(JSON.stringify(Object.assign(flatProfile(), SOUND.profiles[SOUND.eqDeviceId] || {})));
}
function renderProfileUI() {
    if (!SOUND.profile) return;
    byId('eqEnabled').checked = !!SOUND.profile.enabled;
    SOUND.profile.bands.forEach((value, i) => {
        const input = document.querySelector(`[data-band="${i}"]`); if (input) input.value = value;
        if (byId(`eqValue${i}`)) byId(`eqValue${i}`).textContent = Number(value).toFixed(1);
    });
    const fields = [['preamp','preamp','preampValue',db],['bassBoost','bass_boost','bassBoostValue',db],['treble','treble','trebleValue',db],['delayMs','delay_ms','delayValue',v=>`${Math.round(v)} ms`]];
    fields.forEach(([id,key,label,fmt]) => { byId(id).value = SOUND.profile[key]; byId(label).textContent = fmt(SOUND.profile[key]); });
    byId('monoToggle').checked = !!SOUND.profile.mono;
    byId('clipToggle').checked = !!SOUND.profile.clipping_protection;
    byId('loudnessToggle').checked = !!SOUND.profile.loudness_normalization;
    byId('limiterToggle').checked = !!SOUND.profile.limiter;
    const direct = SOUND.data?.routing_mode !== 'legacy';
    byId('loudnessToggle').disabled = !direct;
    byId('limiterToggle').disabled = !direct;
    byId('movementToggle').checked=!!SOUND.profile.movement;
    byId('movementSpeed').value=SOUND.profile.movement_speed;
    byId('movementDepth').value=SOUND.profile.movement_depth;
    byId('movementSpeedValue').textContent=`One sweep every ${(1/SOUND.profile.movement_speed).toFixed(1)} seconds`;
    byId('movementDepthValue').textContent=`${Math.round(SOUND.profile.movement_depth*100)}%`;
    byId('movementState').textContent=direct?(SOUND.profile.enabled&&SOUND.profile.movement?'On for this output. Switch off for normal stereo.':'Off. Normal stereo plays when this switch is off.'):'Not available with normal Windows sound. Turn on dual sound to use this effect.';
    ['movementToggle','movementSpeed','movementDepth','quietPausesToggle'].forEach(id=>byId(id).disabled=!direct);
    byId('quietPausesToggle').checked=SOUND.profile.quiet_pauses!==false;
    updatePresetButtons(); drawEqGraph();
}
function loadProfileUI() {
    SOUND.profile = selectedProfile();
    renderProfileUI();
}
function updatePresetButtons() {
    document.querySelectorAll('.preset-btn').forEach(b => b.classList.toggle('active', b.dataset.preset === SOUND.profile?.preset));
}

function drawEqGraph() {
    const canvas = byId('eqGraph'); if (!canvas || !SOUND.profile) return;
    const ratio = window.devicePixelRatio || 1, rect = canvas.getBoundingClientRect();
    canvas.width = Math.max(1, rect.width * ratio); canvas.height = Math.max(1, rect.height * ratio);
    const c = canvas.getContext('2d'); c.scale(ratio, ratio); const w = rect.width, h = rect.height, pad = 28;
    c.clearRect(0,0,w,h); c.lineWidth=1; c.font='10px Segoe UI'; c.fillStyle='#64748b';
    [-12,-6,0,6,12].forEach(v => { const y=pad+(12-v)/24*(h-pad*2); c.strokeStyle=v===0?'#475569':'#232d3f'; c.beginPath(); c.moveTo(pad,y); c.lineTo(w-pad,y); c.stroke(); c.fillText(`${v>0?'+':''}${v}`,4,y+3); });
    const points = SOUND.profile.bands.map((v,i)=>[pad+i*(w-pad*2)/9,pad+(12-v)/24*(h-pad*2)]);
    const fill=c.createLinearGradient(0,pad,0,h-pad); fill.addColorStop(0,'rgba(6,182,212,.28)'); fill.addColorStop(1,'rgba(99,102,241,0)');
    c.beginPath(); c.moveTo(points[0][0],h-pad); points.forEach(p=>c.lineTo(...p)); c.lineTo(points.at(-1)[0],h-pad); c.closePath(); c.fillStyle=fill; c.fill();
    c.beginPath(); points.forEach((p,i)=>i?c.lineTo(...p):c.moveTo(...p)); c.strokeStyle='#67e8f9'; c.lineWidth=2.5; c.shadowColor='#06b6d4'; c.shadowBlur=10; c.stroke(); c.shadowBlur=0;
    points.forEach(p=>{c.beginPath();c.arc(...p,4,0,Math.PI*2);c.fillStyle='#e8eefc';c.fill();});
}

function scheduleProfileSave() { saveProfileFor(SOUND.eqDeviceId, SOUND.profile); }
function saveProfileFor(deviceId, selected) {
    if (!deviceId || !selected) return;
    const profile=JSON.parse(JSON.stringify(selected)), revision=++SOUND.revision;
    SOUND.profiles[deviceId] = profile;
    byId('eqSaveState').textContent = 'Saving profile…'; clearTimeout(SOUND.profileSaves[deviceId]?.timer);
    const save = {revision}; SOUND.profileSaves[deviceId]=save;
    save.timer = setTimeout(() => {
      SOUND.profileChains[deviceId]=(SOUND.profileChains[deviceId] || Promise.resolve()).then(async()=>{
        try {
            const res = await soundPost('/api/sound/dsp', { device_id: deviceId, profile });
            SOUND.revision++;
            if(SOUND.profileSaves[deviceId]!==save)return;
            SOUND.profiles[deviceId] = JSON.parse(JSON.stringify(res.profile || profile));
            if(SOUND.eqDeviceId===deviceId)byId('eqSaveState').textContent = res.applied
                ? `Applied now to ${deviceById(deviceId)?.name || 'selected output'}.`
                : 'Saved — processing has not been verified on this output.';
        } catch (err) { byId('eqSaveState').textContent = err.message; toast(err.message,'error'); }
        finally { if(SOUND.profileSaves[deviceId]===save)delete SOUND.profileSaves[deviceId]; }
      });
    }, 220);
}

function drawSpectrum(analysis) {
    const canvas=byId('heroVisualizer'); const rect=canvas.getBoundingClientRect(); const r=window.devicePixelRatio||1;
    canvas.width=Math.max(1,rect.width*r);canvas.height=Math.max(1,rect.height*r);const c=canvas.getContext('2d');c.scale(r,r);
    const bands=analysis?.bands||Array(8).fill(0), w=rect.width,h=rect.height,gap=8,bw=(w-56-gap*(bands.length-1))/bands.length;
    c.clearRect(0,0,w,h); bands.forEach((v,i)=>{const x=28+i*(bw+gap),bh=Math.max(3,clamp(v,0,1)*(h-24));const g=c.createLinearGradient(0,h-bh,0,h);g.addColorStop(0,i<2?'#f472b6':i<5?'#67e8f9':'#818cf8');g.addColorStop(1,'rgba(99,102,241,.22)');c.fillStyle=g;c.beginPath();c.roundRect(x,h-bh-8,bw,bh,5);c.fill();});
    ['bass','mid','treble'].forEach(key=>{const v=clamp(analysis?.[key],0,1);byId(`${key}Meter`).style.setProperty('--level',v);byId(`${key}MeterValue`).textContent=`${Math.round(v*100)}%`;});
}

function updateLive(data, rebuild=false, fresh=true) {
    const inventoryChanged = JSON.stringify(SOUND.devices.map(d=>[d.id,d.active]))!==JSON.stringify((data.outputs?.devices||[]).map(d=>[d.id,d.active]));
    SOUND.data=data; SOUND.devices=data.outputs?.devices||[]; if(fresh)SOUND.roles=data.roles||SOUND.roles;
    const modeChanged = SOUND.lastMode!==data.routing_mode;
    SOUND.lastMode=data.routing_mode;
    rebuild ||= inventoryChanged || modeChanged;
    // Polling must not replace the profile currently being edited. Otherwise
    // a 350 ms status response can undo a preset/slider change before its
    // debounced save request is sent.
    if (fresh) {
        Object.entries(data.profiles||{}).forEach(([id,profile])=>{if(!SOUND.profileSaves[id])SOUND.profiles[id]=profile;});
        Object.entries(data.route_controls||{}).forEach(([id,control])=>{if(![...SOUND.deviceDirty].some(key=>key.startsWith(`${id}:`)))SOUND.controls[id]=control;});
    }
    setHealth(data);
    if (rebuild && fresh && !SOUND.deviceDirty.size && !byId('audioDeviceGrid').contains(document.activeElement)) { SOUND.needsRebuild=false; populateSelectors(); renderDeviceCards(); syncMasterUI(data); if (!SOUND.frequencies.length) { SOUND.frequencies=data.dsp_metadata?.frequencies||[]; SOUND.presets=data.dsp_metadata?.presets||[]; buildPresets(); buildBands(); } if(!SOUND.profileSaves[SOUND.eqDeviceId])loadProfileUI(); }
    else {
        if(rebuild)SOUND.needsRebuild=true;
        SOUND.devices.forEach(d=>{const card=document.querySelector(`.audio-device-card[data-device="${CSS.escape(d.id)}"]`);if(card){const meter=card.querySelector('.level-meter i');if(meter)meter.style.width=`${Math.round((d.peak||0)*100)}%`;
          if(fresh){const direct=data.routing_mode!=='legacy', control=SOUND.controls[d.id]||{};
            [['volume',direct?(control.volume??100):d.volume],['balance',direct?(control.balance??0):d.balance],['gain_trim',control.gain_trim_db??0]].forEach(([action,value])=>{const input=card.querySelector(`[data-action="${action}"]`);if(input&&document.activeElement!==input&&!SOUND.deviceDirty.has(`${d.id}:${action}`)){input.value=value??0;if(action==='volume')card.querySelector('.device-volume-line strong').textContent=`${Math.round(value??0)}%`;if(action==='gain_trim')input.closest('.field').querySelector('.range-value').textContent=db(value);}});
            const muted=direct?control.mute:d.mute, button=card.querySelector('[data-action="mute"]');button.classList.toggle('muted',!!muted);button.textContent=muted?'🔇':'🔊';button.title=muted?'Unmute':'Mute';
          }
        }});
        if(fresh && SOUND.eqDeviceId && !SOUND.profileSaves[SOUND.eqDeviceId] && !document.activeElement?.closest('.eq-workspace,.enhancement-panel') && JSON.stringify(SOUND.profile)!==JSON.stringify(selectedProfile()))loadProfileUI();
    }
    const monitor=data.analysis||{}; drawSpectrum(monitor.analysis||{});
    byId('captureState').textContent=monitor.running?'Music signal ready':(monitor.error?'Music signal unavailable':'Connecting…');
}

async function pollSound(rebuild=false) {
    SOUND.needsRebuild ||= rebuild;
    if (SOUND.pollBusy) return; SOUND.pollBusy=true;
    const revision=SOUND.revision;
    try { const q=SOUND.captureId?`?capture_id=${encodeURIComponent(SOUND.captureId)}`:''; const data=await apiGet(`/api/sound/status${q}`); updateLive(data,SOUND.needsRebuild||!SOUND.data, revision===SOUND.revision); }
    catch(err){byId('captureState').textContent='Audio service unavailable';}
    finally{SOUND.pollBusy=false;}
}

async function switchDefaultToCable(requireConfirm = true) {
    if (requireConfirm && typeof window.confirm === 'function') {
        const ok = window.confirm('Switch Windows default output to CABLE Input? (You can undo this anytime with "Restore previous Windows default".)');
        if (!ok) return;
    }
    try {
        await soundPost('/api/sound/cable-default', {});
        toast('Windows default switched to CABLE Input', 'success');
        await pollSound(true);
    } catch (e) { toast(e.message, 'error'); }
}

function bindUI() {
    const advanced=byId('advancedContent');
    if(advanced){
        const lighting=byId('lightingPanel');
        const shell=byId('soundAdvanced');
        shell.before(lighting);
        ['soundTechnicalHealth','routingPanel','dspStatusPanel','enhancementPanel','soundNotes','soundRecovery'].forEach(id=>advanced.append(byId(id)));
        byId('soundColumns').remove();
        shell.addEventListener('toggle',()=>document.body.classList.toggle('sound-show-advanced',shell.open));
    }
    byId('dualSoundBtn').addEventListener('click',async()=>{
        const button=byId('dualSoundBtn'),enable=button.dataset.enabled!=='true';
        if(enable&&typeof window.confirm==='function'&&!window.confirm('Play through both outputs and make Windows volume control them together? Your previous sound settings will be saved.'))return;
        button.disabled=true;button.textContent=enable?'Connecting…':'Turning off…';SOUND.routingBusy=true;
        try{await soundPost('/api/sound/dual-sound',{enabled:enable});SOUND.routingDirty=false;await pollSound(true);toast(enable?'Dual sound is on':'Dual sound is off','success');}
        catch(err){toast(err.message,'error');await pollSound(true);}
        finally{button.disabled=false;SOUND.routingBusy=false;}
    });
    byId('masterVolume').addEventListener('input', e=>{const value=Number(e.target.value);SOUND.revision++;SOUND.masterHoldUntil=Date.now()+800;byId('masterValue').textContent=`${Math.round(value)}%`;clearTimeout(deviceTimers.master);deviceTimers.master=setTimeout(async()=>{SOUND.masterBusy=true;try{const r=await soundPost('/api/sound/master',{value});SOUND.masterHoldUntil=Date.now()+500;if(SOUND.data&&r.volume!==undefined){SOUND.data.master_volume=r.volume;SOUND.data.master_mute=!!r.mute;}await pollSound(true);}catch(err){toast(err.message,'error');}finally{SOUND.masterBusy=false;delete deviceTimers.master;}},90);});
    if (byId('masterMuteBtn')) {
        byId('masterMuteBtn').addEventListener('click', async()=>{SOUND.revision++;SOUND.masterBusy=true;SOUND.masterHoldUntil=Date.now()+600;const nextMute=!SOUND.data?.master_mute;try{const r=await soundPost('/api/sound/master',{mute:nextMute});if(SOUND.data){SOUND.data.master_mute=!!r.mute;}syncMasterUI(SOUND.data||{master_volume:byId('masterVolume').value,master_mute:nextMute});await pollSound(true);}catch(err){toast(err.message,'error');}finally{SOUND.masterBusy=false;}});
    }
    byId('routingMode').addEventListener('change',()=>{SOUND.routingDirty=true;SOUND.revision++;byId('routingDraft').textContent='Mode change pending — click Apply.';});
    byId('applyRoutingBtn').addEventListener('click', async()=>{const btn=byId('applyRoutingBtn'),mode=byId('routingMode').value;btn.disabled=true;SOUND.routingBusy=true;try{const r=await soundPost('/api/sound/routing',{mode});if(byId('routingMode').value===mode){SOUND.routingDirty=false;byId('routingDraft').textContent='';}toast(`Routing mode: ${r.mode}`,'success');await pollSound(true);}catch(err){toast(err.message,'error');await pollSound(true);}finally{btn.disabled=false;SOUND.routingBusy=false;}});
    byId('cableDefaultBtn').addEventListener('click',()=>switchDefaultToCable(true));
    if (byId('fixDefaultCableBtn')) byId('fixDefaultCableBtn').addEventListener('click',()=>switchDefaultToCable(true));
    byId('restoreDefaultBtn').addEventListener('click',()=>soundPost('/api/sound/restore-default',{}).then(()=>pollSound(true)).catch(e=>toast(e.message,'error')));
    byId('legacyFallbackBtn').addEventListener('click',async()=>{byId('routingMode').value='legacy';SOUND.routingDirty=true;byId('applyRoutingBtn').click();});
    byId('ampOnlyBtn').addEventListener('click',async()=>{byId('routingMode').value='amplifier';SOUND.routingDirty=true;byId('applyRoutingBtn').click();});
    byId('restoreApoBtn').addEventListener('click',()=>soundPost('/api/sound/apo-restore',{backup:byId('apoBackup').value}).then(()=>pollSound(true)).catch(e=>toast(e.message,'error')));
    byId('captureOutput').addEventListener('change', e=>{SOUND.captureId=e.target.value;setConfig({music_device_id:SOUND.captureId});pollSound(false);});
    byId('eqOutput').addEventListener('change', e=>{SOUND.eqDeviceId=e.target.value;loadProfileUI();});
    byId('eqEnabled').addEventListener('change',e=>{SOUND.profile.enabled=e.target.checked;scheduleProfileSave();});
    byId('movementToggle').addEventListener('change',e=>{if(!SOUND.profile)return;SOUND.profile.movement=e.target.checked;if(e.target.checked)enableProfileForEdit();renderProfileUI();scheduleProfileSave();});
    [['movementSpeed','movement_speed'],['movementDepth','movement_depth']].forEach(([id,key])=>byId(id).addEventListener('input',e=>{if(!SOUND.profile)return;SOUND.profile[key]=Number(e.target.value);renderProfileUI();scheduleProfileSave();}));
    byId('quietPausesToggle').addEventListener('change',e=>{if(!SOUND.profile)return;SOUND.profile.quiet_pauses=e.target.checked;scheduleProfileSave();});
    [['preamp','preamp','preampValue',db],['bassBoost','bass_boost','bassBoostValue',db],['treble','treble','trebleValue',db],['delayMs','delay_ms','delayValue',v=>`${Math.round(v)} ms`]].forEach(([id,key,label,fmt])=>byId(id).addEventListener('input',e=>{SOUND.profile[key]=Number(e.target.value);enableProfileForEdit();byId(label).textContent=fmt(e.target.value);scheduleProfileSave();}));
    byId('monoToggle').addEventListener('change',e=>{SOUND.profile.mono=e.target.checked;enableProfileForEdit();scheduleProfileSave();});
    byId('clipToggle').addEventListener('change',e=>{SOUND.profile.clipping_protection=e.target.checked;scheduleProfileSave();});
    byId('loudnessToggle').addEventListener('change',e=>{SOUND.profile.loudness_normalization=e.target.checked;enableProfileForEdit();scheduleProfileSave();});
    byId('limiterToggle').addEventListener('change',e=>{SOUND.profile.limiter=e.target.checked;enableProfileForEdit();scheduleProfileSave();});
    byId('resetSoundBtn').addEventListener('click',async()=>{const id=SOUND.eqDeviceId;clearTimeout(SOUND.profileSaves[id]?.timer);delete SOUND.profileSaves[id];await(SOUND.profileChains[id]||Promise.resolve());try{const r=await soundPost('/api/sound/reset',{device_id:id});SOUND.profiles[id]=r.profile;SOUND.controls[id]={volume:100,mute:false,balance:0,gain_trim_db:0};if(SOUND.eqDeviceId===id)loadProfileUI();await pollSound(true);toast('Output DSP and digital controls reset','success');}catch(e){toast(e.message,'error');}});
    byId('couplingTestBtn').addEventListener('click',async e=>{const btn=e.target;btn.disabled=true;btn.textContent='Testing and restoring…';try{const r=await soundPost('/api/sound/coupling-test',{});const box=byId('couplingResult');box.hidden=false;box.textContent=r.message;}catch(err){toast(err.message,'error');}finally{btn.disabled=false;btn.textContent='Probe Windows endpoint sliders (not audio gain)';}});
    [['lightBass','music_bass_sensitivity','lightBassValue',v=>`${Number(v).toFixed(1)}×`],['lightMid','music_mid_sensitivity','lightMidValue',v=>`${Number(v).toFixed(1)}×`],['lightTreble','music_treble_sensitivity','lightTrebleValue',v=>`${Number(v).toFixed(1)}×`],['reactionSpeed','music_reaction_speed','reactionValue',v=>`${Math.round(Number(v)*100)}%`]].forEach(([id,key,label,fmt])=>byId(id).addEventListener('input',e=>{byId(label).textContent=fmt(e.target.value);pushConfigDebounced(key,Number(e.target.value));}));
    byId('lightingRenderer').addEventListener('change',e=>setConfig({music_renderer:e.target.value}));
    byId('volumeLightToggle').addEventListener('change',e=>setConfig({volume_light_enabled:e.target.checked}));
    const graph=byId('eqGraph');
    function editGraph(e){if(!SOUND.profile)return;const rect=graph.getBoundingClientRect();const i=Math.round(clamp((e.clientX-rect.left-28)/(rect.width-56),0,1)*9);const value=Math.round(clamp(12-(e.clientY-rect.top-28)/(rect.height-56)*24,-12,12)*2)/2;SOUND.profile.bands[i]=value;SOUND.profile.preset='custom';enableProfileForEdit();renderProfileUI();scheduleProfileSave();}
    graph.addEventListener('pointerdown',e=>{graph.setPointerCapture(e.pointerId);editGraph(e);});
    graph.addEventListener('pointermove',e=>{if(graph.hasPointerCapture(e.pointerId))editGraph(e);});
    byId('startWithWindows').addEventListener('change',async e=>{const enabled=e.target.checked;e.target.disabled=true;try{const r=await soundPost('/api/sound/startup',{enabled});byId('startupState').textContent=r.message;}catch(err){e.target.checked=!enabled;toast(err.message,'error');}finally{e.target.disabled=false;}});
    window.addEventListener('resize',()=>{drawEqGraph();if(SOUND.data)drawSpectrum(SOUND.data.analysis?.analysis);});
}
const cfgTimers={};function pushConfigDebounced(key,value){clearTimeout(cfgTimers[key]);cfgTimers[key]=setTimeout(()=>setConfig({[key]:value}),120);}

function onConfigLoaded(cfg) {
    if(SOUND.initializedConfig)return;SOUND.initializedConfig=true;
    byId('masterVolume').value=cfg.audio_master_volume??50;byId('masterValue').textContent=`${Math.round(cfg.audio_master_volume??50)}%`;
    [['lightBass','music_bass_sensitivity','lightBassValue',v=>`${Number(v).toFixed(1)}×`,1],['lightMid','music_mid_sensitivity','lightMidValue',v=>`${Number(v).toFixed(1)}×`,1],['lightTreble','music_treble_sensitivity','lightTrebleValue',v=>`${Number(v).toFixed(1)}×`,1],['reactionSpeed','music_reaction_speed','reactionValue',v=>`${Math.round(Number(v)*100)}%`,.55]].forEach(([id,key,label,fmt,def])=>{const v=cfg[key]??def;byId(id).value=v;byId(label).textContent=fmt(v);});
    byId('lightingRenderer').value=cfg.music_renderer||'spectrum';SOUND.captureId=cfg.music_device_id||null;
    byId('volumeLightToggle').checked=cfg.volume_light_enabled!==false;
    apiGet('/api/sound/startup').then(r=>{byId('startWithWindows').checked=r.enabled;byId('startupState').textContent=r.message;}).catch(err=>{byId('startupState').textContent=err.message;});
}
function onStatusUpdate(data) {
    const status=byId('volumeLightStatus');
    if(!status)return;
    const enabled=data?.config?.volume_light_enabled!==false;
    const error=data?.loop?.volume_light_error;
    status.textContent=!enabled?'':error?`Volume lights unavailable: ${error}`:data?.device_online===false?'Volume lights are waiting for WLED to reconnect.':data?.loop?.volume_light?'Showing Windows volume…':'';
    status.hidden=!status.textContent;
}

document.addEventListener('DOMContentLoaded',()=>{bindUI();pollSound(true);setInterval(()=>pollSound(false),350);});
