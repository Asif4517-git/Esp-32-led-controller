# Windows RGB + Audio Control Center audit

## Existing implementation retained

The project already had Flask Home/Custom/Sound/Settings pages, 12 music
renderers, FFT/AGC/beat detection, WLED palette discovery, DDP transport,
performance/screen lighting, endpoint control via pycaw, a soundcard loopback
monitor, a sounddevice dual router, scipy biquad DSP, APO generation, launcher
and tray, and 13 Sound tests. These were extended rather than replaced. No
ESP32 firmware, WLED effects, palettes or lighting transport was changed.

## Findings

| Problem | Evidence and root cause | Change |
|---|---|---|
| Router stops, two HTTP 409 toasts | `controller.log` repeatedly reports `speaker output stream stopped: data must be C-contiguous`. scipy axis-0 filtering can return a Fortran-strided stereo array; sounddevice rejects it at Write. This was a Python buffer error, with no WASAPI HRESULT. | Copy input, always return/write C-interleaved float32; keep original exception, stage, endpoint and host tuple/HRESULT. |
| Generic disconnected message | Capture replaced the worker exception with `A physical output stream disconnected`; stop discarded workers. | Retain worker diagnostics and counters after teardown. HTTP 409 means the requested audio operation conflicts with current device/router state; it is not a network failure. Shared fetch helpers now show the JSON reason instead of only `HTTP 409`. |
| Repeated failures | Watchdog restarted about every 3.5 seconds, including deterministic buffer bugs. | Startup is serialized, requires frame progress, uses fresh session events, bounded 3–60 second retry backoff, and refuses automatic retries for programming/validation errors. |
| Mode snaps back | `setHealth` assigned the Mode value on every poll. EQ used one timer and read the selected output only when the timer fired. | Mode draft ownership, request revisions, per-output captured payloads and serial save queues; late replies cannot overwrite newer edits. |
| Apparent volume independence | The old 1% probe read endpoint scalar values, not audio levels. | Probe wording corrected; digital gain tests plus actual endpoint-loopback measurements are used for signal evidence. |
| Weak or changed sound | Saved speaker profile contained a -12 dB bass shelf and mono; both physical endpoints had right channels below left (~88–89% vs 100%). | Preserve saved profiles; reset provides neutral DSP/digital controls. Hardware channels are centered only after successful router startup and backed up for restore. |
| APO claims active but no effect | Old status inferred processing from include/file existence; direct mode deliberately generated a bypass include, and the UI still said Equalizer APO was processing. | Direct and Legacy status are distinct. Registry registration is read via actual COM server paths. File existence means configured, never proven audible. Both Realtek outputs were registered with Equalizer APO 1.4.2 on the inspected PC. |
| Stereo Mix conflict risk | Listener was disabled after opening streams. At inspection it was already off. The user's earlier enabled state is historical evidence, not the reproduced cause of this buffer crash. | Journal first, disable Listen and commit/read back before opening streams. Restore on failure/Legacy/shutdown. No recording default or capture volume is changed. |
| Device/restart fragility | Roles could silently fall back to any other endpoint; PortAudio indices came from display-name substring matches and a list frozen at import. | Keep missing saved IDs, resolve actual IMMDevice IDs from PortAudio, re-enumerate with all router streams closed, never substitute a virtual/duplicate sink. |
| False underruns | Zero-valued samples were counted as underruns. | Count WASAPI write-underflow flags and ring starvation/overrun separately; real silence is valid data. |

Format and exclusive-mode conflicts were checked as possibilities. The initial
WASAPI inventory showed all three relevant endpoints at 48 kHz, and both
physical streams opened with shared float32. The observed crash therefore
does not establish an exclusive-mode or format fault. Existing exclusive
checkboxes are not changed. If a future open fails, its actual host HRESULT
and suggested remedy are exposed. The bundled PortAudio's exported
`PaWasapi_UpdateDeviceList` returned `-9986`; stopped-router reinitialization
is used instead. A fresh soundcard import context also avoids that library's
incorrect rejection of COM `S_FALSE` when another audio module was imported
first.

## Controls audit

Further pause-noise work found four rear and five front ring starvation events
in the running router (hardware stream underflows remained zero). The target
queue is now 120 ms instead of 60 ms to provide scheduling reserve. This adds
about 60 ms to playback latency. Beyond the digital gate, the router now owns
physical-output mutes during source silence or Windows master mute/zero. It
unmutes its own outputs on resumed source audio without changing volume;
pre-existing user mutes are not claimed. The recovery journal still restores
the pre-session endpoint state. Unit tests cover owned mute/resume/cleanup.
Actual Windows inspection confirmed both Realtek render endpoints muted during
silence. Passive source and output recordings were exact zero, with zero DC
and zero sample discontinuity. No playback was started. The audible symptom
itself has not been reproduced or verified eliminated by listening. Evidence
is in `.local-audio-backups/noise-ledfx-check.json`.

Moving sound is a per-output sine sweep with saved on/off, 0.03–1 Hz speed,
and 0–100% strength. It preserves stereo content and only attenuates the
opposite channel; it never adds gain. Profile changes crossfade and carry the
phase forward. It starts off. Quiet pauses runs after output EQ, delay and
crossfades, holds 750 ms, then fades signals below -90 dBFS to exact zero.
It uses a short fade on resume, is enabled by default, and can be disabled.
Very quiet material below that threshold can be suppressed; this is a gate,
not an analogue noise canceller. Both controls are marked unavailable in Legacy.

The 18 December pause-noise investigation recorded exact digital zeros from
VB-Cable and both physical outputs before any mute change. DC and maximum
sample step were zero, with no router overruns or underruns. The intermittent
noise was not reproduced. After adding the safeguard, the same passive test
passed while the Windows master was muted. No tones or other playback were
started while the user was away. Master was left muted at its existing 32%
setting; output trims (49% rear / 11% front) were preserved. The local report
is `.local-audio-backups/pause-noise-check.json`. Synthetic tests verify the
sweep, unity bounds, smooth transitions, quiet-signal hold, zero output and
resume. A real on/off API check persisted settings with master mute retained.

| Control | Direct router | Legacy | Persistence / evidence |
|---|---|---|---|
| Mode + Apply | Dual or amplifier-only streams | Windows output + restored listener | Saved after success; draft unaffected by polling; rollback tests |
| Output role selectors | Distinct physical endpoint IDs | Same saved IDs | Missing endpoint remains selected; no automatic HDMI/CABLE substitution |
| Output volume / mute | Digital per-output gain and ramp | Core Audio scalar/mute | Config + actual output writes; hardware-loopback verifier |
| Balance | Digital L/R attenuation | Core Audio channel levels | Saved; DSP regression checks channel isolation |
| Loudness match / gain trim | -18 to +18 dB digital trim | Unavailable/hidden | Saved; DSP test; clipping headroom may reduce positive trim |
| Main volume and mute | Tracks Windows CABLE Input level and applies one software gain to both outputs | Sets physical Windows levels | CABLE Input 0% and mute measured exact digital silence on both; keyboard/taskbar use the CABLE default |
| Turn on/off dual sound | Saves Windows defaults, switches to CABLE, disables Listen and starts both streams; off restores defaults | Normal Windows sound | Transaction and rollback regression tests; live one-click start passed |
| Windows default buttons | Explicit CABLE choice with previous-default restore | Explicit physical default choice | Defaults are never changed by status polling |
| Capture source | Locked to same CABLE capture as playback/lighting | Selected loopback output | Saved `music_device_id`; source selector unavailable in direct mode |
| EQ output selector | Only routed physical endpoints | Active render endpoints | Profiles keyed by ID; switching preserves pending saves |
| DSP enable | Bypasses profile filters/mono/delay | Omits profile from APO include | Saved; bypass regression |
| 10 sliders / draggable graph / nine presets | scipy biquads | APO GraphicEQ | Saved; graph displays band settings, not measured response |
| Bass / treble / preamp | Shelves and scalar gain | APO shelves/preamp | Saved; headroom calculated from combined response in direct mode |
| Delay / mono | Per-output delay line / equal downmix | APO Delay / Copy | Saved; impulse/bypass tests; hardware delay still needs acoustic sync check |
| Clipping protection | Automatic headroom | Automatic preamp headroom | Saved; not a dynamics compressor |
| Loudness contour | Static +3 dB bass / +1.5 dB treble when enabled | Disabled | Saved; dynamic normalization is unavailable |
| Soft limiter | Bounded soft knee with unity quiet gain | Disabled | Saved; overload and quiet-unity tests; true brickwall/look-ahead unavailable |
| Reset this output | Neutral DSP + digital controls | Neutral DSP | Saved; does not reset routing or WLED |
| Bass/mid/treble sensitivity / reaction / renderer | Lighting analysis only | Lighting analysis only | Existing config; zero sensitivity now stays zero |
| Endpoint slider probe | Diagnostic only | Diagnostic only | Restores 1% probe in finally; not an acoustic test |
| APO backup restore | Disabled to avoid duplicate processing | Explicit whole-file version restore | Byte-preserving backups; auto recovery preserves later unrelated main-file edits |
| Start with Windows | Per-user opt-in launch + tray | Same | Run entry or existing app Startup shortcut; no scheduled service |

The dark page, device cards, meters, sliders and graph remain. Stream counters
are diagnostic observations rather than claims that crackle cannot occur.

## Short live measurements, 18 December 2026

The short check used quiet 1 kHz tones, physical playback loopback recordings,
and restored the original profiles and levels. Changing CABLE Input from 100%
to 50%, 0%, and mute left the CABLE Output recording at -49.03 dBFS. The
router therefore applies the Windows master gain itself; there is no second
attenuation at the cable capture. An external Windows volume change to 0%
updated the router to zero gain, and both physical recordings were exact
digital zero (-240 dBFS reporting floor). Website 0% and mute also gave exact
digital zero on both outputs. These measurements do not test analogue hiss.

With neutral DSP, zero headroom reduction, 100% physical endpoints and 100%
digital output trims, a controlled 34% Windows master comparison gave rear
Speakers -0.225 dB and front Amplifier -2.292 dB when both played versus
the same route with the other output muted. A previous quick repeat gave
+0.160 and -0.356 dB respectively. The front result is inconsistent, so the
requested 0.5 dB matching target is **not verified**. The first comparison
changed master during the run and is invalid. Realtek processing or recording
variation remains possible; no automatic gain compensation is claimed.

A -12 dB 1 kHz EQ cut on the front measured -12.69 dB on the front and
+0.439 dB on the rear. A separate rear cut measured -11.732 dB on the rear
and -0.169 dB on the front, normalized to the recorded VB-Cable source. This
confirms both EQ paths change the intended digital outputs. A 10+ minute
synthetic stress run had zero reported router underruns before the front
output was invalidated with `AUDCLNT_E_DEVICE_INVALIDATED` (`0x88890004`).
The recorder emitted discontinuity warnings during some short recordings,
and music was playing during the nominal silence stage. Do not interpret
those data as a verified noise floor or as proof of clean analogue playback.

## Windows changes and recovery

`audio_routing_recovery.json` contains the session's original physical levels,
mute/balance, Stereo Mix Listen enabled state and managed APO file bytes. It
is written atomically before mutation and retained if any restore fails.
The next launch attempts recovery before opening streams. APO also keeps
distinct version backups inside its config folder in `esp-controller-backups`.
The pre-repair local snapshot is in `.local-audio-backups` (ignored by Git).

Direct startup disables the old listener before opening shared streams,
waits for actual frames, and reserves endpoint unity only after success.
On failure, state is restored and Speakers is a safety default if needed.
Successful recovery reclaims CABLE only while the safety fallback still
belongs to this app; a user selecting another default is not overridden.
Legacy restores the previous listener state. It mirrors only if the listener
was originally enabled and already targeted the right output. Otherwise it
plays Speakers alone; manually configuring a legacy mirror is optional.

No Windows default recording device, microphone level, driver installation,
exclusive checkbox, Realtek effect or speaker configuration is silently changed.
Start-with-Windows is offered, not newly enabled by this repair. The inspected
PC already had an app startup shortcut. Windows shutdown/reboot and physical
unplug/replug need a manual check; an app relaunch is a separate test.

## Verification and limits

Run these from the repository root using the free dependencies in
`requirements.txt`:

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -p "test_*.py" -v
node --test tests/test_sound_ui.cjs
python tests/verify_v2.py
python tests/verify_audio_path.py --soak 660
python tests/test_music_behavior.py
```

The live verifier uses a quiet 1 kHz signal through CABLE Input, recording
each physical endpoint's WASAPI loopback. It measures a -12 dB band change,
100% versus 25% faders, mute, and the shared Windows source level. The report
includes RMS, coherent tone levels and both outputs for every change. Its
11-minute stress signal is synthetic musical material; it is not a human
music-listening test. `audio_verification.json` is local, ignored by Git, and
shown on the Sound page. Physical endpoint loopback measures the digital
render signal; it cannot establish the actual amplifier's power, analogue
noise floor or acoustic quality.

Free manual check after the app tests:

1. Play a familiar bass-heavy song through CABLE Input. Set both digital
   faders to a comfortable level. Lower Speakers to zero: only the amplifier
   should remain. Reverse the test, then try each mute and balance control.
2. On one output, set a strong 1 kHz cut or Bass Boost. Toggle DSP and listen
   for the change on that output only. Reset returns the profile to neutral.
3. Pause audio and listen for hiss/hum; resume music for 10+ minutes and
   listen for crackle or dropouts. Digital zero alone cannot certify this.
4. Reboot Windows with start-at-sign-in enabled; confirm CABLE remains the
   source and both outputs return. Replug each output and watch the exact
   saved ID recover; explicitly reselect if Windows recreates an endpoint.
5. If analogue noise remains, compare the existing rear and front ports,
   use the same power strip, and try reducing Realtek/spatial enhancements.
   In Legacy APO, disabling all audio enhancements can disable APO itself;
   use Device Selector troubleshooting for original driver effects instead.

Do not buy anything for these checks. The amplifier-only observation already
suggests a software-path problem; the repair does not claim to have heard or
eliminated analogue noise. Source mute/attenuation, physical amplification
limits and an actual failing analogue connection cannot be undone by EQ.

References: [sounddevice WASAPI settings](https://python-sounddevice.readthedocs.io/en/latest/api/platform-specific-settings.html),
[PortAudio endpoint API](https://files.portaudio.com/docs/v19-doxydocs/pa__win__wasapi_8h.html),
[Equalizer APO reference](https://sourceforge.net/p/equalizerapo/wiki/Configuration%20reference/),
[Equalizer APO troubleshooting](https://sourceforge.net/p/equalizerapo/wiki/Documentation/).
