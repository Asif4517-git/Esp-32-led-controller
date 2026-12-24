<div align="center">
  <img src="assets/banner.svg" alt="ESP 32 LED Controller — performance, music and screen-reactive lighting for WLED" width="100%">
</div>

<h1 align="center">ESP 32 LED Controller</h1>

<p align="center">
  <strong>Real-time lighting for a WLED ESP32 strip that follows your PC — CPU, RAM and GPU load, music, or whatever is on your screen.</strong>
</p>

<p align="center">
  <a href="https://www.python.org/"><img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white"></a>
  <a href="https://kno.wled.ge/"><img alt="WLED 0.16.x" src="https://img.shields.io/badge/WLED-0.16.x-00b4ff"></a>
  <img alt="Windows 10 / 11" src="https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6?logo=windows&logoColor=white">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-22c55e"></a>
</p>

---

## About

I built this to make one ESP32 LED strip do everything on my desk: show how
hard the PC is working, react to music, and act as ambient light behind the
monitor. It runs entirely on your own machine — a small Flask dashboard on
`http://localhost:5000` talks to WLED over your LAN, with no cloud service and
no extra hardware.

The strip is driven over **DDP** (UDP 4048) for the live modes, so it updates
at 30–60 fps instead of the one-second crawl you get from HTTP requests.
Custom mode is the exception: it hands the strip back to WLED and lets the
ESP32 animate its own effects.

**By Asif** · Windows 10/11 · WLED 0.16.x · Python 3.10+

## Screenshots

Captured from the running controller interface:

| Home dashboard | LedFx studio |
|---|---|
| ![Home dashboard](assets/screenshots/home-dashboard.jpg) | ![LedFx studio](assets/screenshots/ledfx-studio.jpg) |

| Sound Settings | Custom lighting and WLED palettes |
|---|---|
| ![Sound Settings](assets/screenshots/sound-settings.jpg) | ![Custom lighting and palettes](assets/screenshots/custom-lighting.jpg) |

## Modes

| Mode | What the strip does |
|---|---|
| **Performance** | Shows CPU, RAM and GPU one at a time, rotating every few seconds. Each metric has its own three-colour ramp (0 %, 50 %, 100 % load). |
| **Music** | Captures system audio through WASAPI loopback (or a microphone), runs an FFT, and drives 12 visual renderers with beat detection and WLED palettes. |
| **Sound Settings** | Controls both Windows output endpoints through Core Audio and manages real per-output Equalizer APO profiles, live levels and lighting sensitivities. |
| **Screen** | Mirrors the display using dominant colour, average, vertical bands or edge zones — with white/grey ignored so accent colours stay accurate. |
| **Custom** | Hands control to WLED's own effects, colours and palettes over HTTP, so the ESP32 animates smoothly on its own. |
| **Off** | Fades to black and releases the strip back to WLED. |

## Highlights

- **Three-stop colour ramps.** Every performance metric gets a colour for 0 %,
  50 % and 100 % load. In-between values are blended in **HSV**, not RGB, so
  blue → yellow passes through green instead of grey. Pick the colours in
  **Settings → Performance → Metric colours**; the bars on Home preview them.
- **Accurate screen colours.** Screen mode ignores white, grey and black when
  it looks for the dominant colour, so a green heading on a white page reads
  green rather than washing out to white. Changes are eased in, never snapped.
- **Real music analysis.** Loopback capture, FFT, AGC, silence gate and beat
  detection feed 12 renderers: spectrum, mirror spectrum, bass pulse, VU meter,
  beat pulse, beat flash, beat spectrum, rainbow, mid wave, energy ripple,
  comet and duo tone.
- **Fast output.** DDP streaming at up to 60 fps, with a watchdog that finds
  the ESP32 again after a power cycle or DHCP change.
- **Safe to leave running.** One instance at a time, guarded device access, and
  a crossfade instead of a blink whenever the mode changes.

## Requirements

| | |
|---|---|
| **Controller** | Windows 10 or 11 (WASAPI loopback for music) |
| **Python** | 3.10 or newer (tested on 3.13) |
| **LEDs** | ESP32 running WLED 0.16.x, WS2812B / SK6812 strip |
| **Network** | PC and ESP32 on the same LAN |
| **GPU stats** | NVIDIA GPU with NVML for GPU load; CPU and RAM work on their own |

## Repository structure

```text
ESP-32-LED-Controller/
├── app_v2.py              # current app: modes, control loop, Flask routes
├── app.py                 # original single-mode version (legacy)
├── audio_capture.py       # WASAPI loopback and microphone capture
├── audio_monitor.py       # on-demand Sound page loopback visualizer
├── audio_dsp.py           # Equalizer APO profiles and generated filters
├── windows_audio.py       # Windows Core Audio endpoints, volume and meters
├── audio_analysis.py      # FFT, AGC, beat detection, spectrum bands
├── music_renderers.py     # 12 music visual effects
├── screen_capture.py      # screen grab, colour extraction, easing
├── system_monitor.py      # CPU / RAM / GPU / temperature stats
├── wled_ddp.py            # DDP transport (UDP 4048)
├── wled_api.py            # WLED HTTP JSON helpers
├── wled_palettes.py       # reads WLED palettes for the music renderers
├── launcher.pyw           # starts the app in the background, opens the dashboard
├── create_shortcut.ps1    # desktop + startup shortcuts for Windows
├── requirements.txt
├── config.example.json    # every setting with its default
├── static/                # includes v2.js/v2.css and Sound page assets
├── templates/             # base, home, settings, custom and Sound pages
├── docs/
│   ├── WLED-SETUP.md      # flashing, Wi-Fi and strip configuration
│   ├── TROUBLESHOOTING.md # device, audio, screen and colour fixes
│   └── archive/           # development notes, kept for reference
├── tests/
│   ├── verify_v2.py       # end-to-end check against a running dashboard
│   ├── test_music_behavior.py
│   └── test_sound_control.py # Core Audio, DSP and Sound API tests
├── assets/
│   └── banner.svg
├── .gitattributes         # line endings for Windows scripts
├── .gitignore
├── LICENSE
└── README.md
```

The application modules stay at the repository root on purpose: `app_v2.py`
imports them directly, and `launcher.pyw` expects them next to itself, so a
flat layout keeps the desktop shortcut and `python app_v2.py` working from any
checkout.

## Installation

### 1. Set up WLED

Flash the ESP32, join it to your Wi-Fi and configure the strip. Follow
[docs/WLED-SETUP.md](docs/WLED-SETUP.md) if you are starting from scratch.

### 2. Get the code

```powershell
git clone https://github.com/Asif4517-git/Esp-32-led-controller.git
cd Esp-32-led-controller
```

### 3. Install the dependencies

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 4. Run it

```powershell
python app_v2.py
```

Then open <http://localhost:5000>. The process keeps running in that terminal;
`Ctrl + C` stops it.

For everyday use, start it with no console window:

```powershell
pythonw launcher.pyw
```

Or create desktop and startup shortcuts once:

```powershell
powershell -ExecutionPolicy Bypass -File create_shortcut.ps1
```

The desktop shortcut starts the app, lights the strip and opens the dashboard.
The startup shortcut lights the strip at login without opening a browser.

## Using the dashboard

### Home

- **Power** turns the strip on and off with a fade.
- **Mode cards** switch between Performance, Music, Screen and Custom.
- **Live panels** show CPU, RAM, GPU and memory, plus the colour the strip is
  currently showing.
- **Mode options** under the cards change the settings for the selected mode —
  rotation time, renderer, screen mapping, custom colour and effects. The
  Performance panel also previews all three colour ramps and links straight to
  the editor.

### Sound Settings

**Home → Music → Use LedFx** switches music lighting between LedFx and the
controller. Settings → Music has the same On/Off control. See
[LedFx integration and setup](docs/LEDFX.md). Only one lighting sender runs
at a time; the audio router remains active.
The integrated **LedFx studio** in Music (also available from the LedFx tab)
adds a saved local host, output On/Off and brightness, schema-driven effects
and presets, scenes, audio input/delay/threshold, global pause/brightness and
live polling. It uses a same-origin Flask proxy to avoid browser CORS issues.

Open **Sound** in the top navigation for Windows audio and lighting controls.
**Show Windows volume on lights** briefly fills the controller's 8-LED strip
from left to right in white when the Windows volume keys or website master
slider change: 50% lights four LEDs and 100% lights all eight, then the
previous light mode returns.
The switch is on the Sound page and is on by default. It also works while
LedFx owns the strip: the controller briefly pauses only the LedFx output
mapped to this WLED device, shows the bar, then restores that output. When
lights are off, the bar appears briefly and the strip returns to off.

The existing rear **Speakers (Realtek Audio)** and front **Realtek HD Audio
2nd output** are selected by persistent Windows endpoint IDs. The app never
silently replaces a disconnected amplifier with HDMI or a virtual cable.

**Dual output router** captures CABLE Output once at 48 kHz float32. Each
physical output gets its own digital volume, mute, balance, gain trim, 10-band
EQ, shelves, preamp, mono, delay and optional soft limiter. Lighting uses that
same capture. Windows volume and mute on CABLE Input are the master for both
outputs; the two website output sliders are separate trims on top. The
router applies the Windows level itself because this VB-Cable installation
does not change its recorded signal when CABLE Input volume changes.

1. Install the free [VB-Cable](https://vb-audio.com/Cable/) driver and restart
   if required. No additional hardware is needed.
2. Click **Turn on dual sound** and confirm. The app saves the previous Windows
   defaults, sets CABLE Input as default, disables Stereo Mix Listen, and
   starts both outputs. **Turn off dual sound** restores the saved defaults.
   If Windows changes the default later, **Fix Windows volume** sets it back.
3. Select physical outputs or alternate routing modes under **Advanced**.
   An unapplied selection survives polling.
4. Startup journals endpoint levels, Stereo Mix Listen and APO files before
   disabling the old listener. It opens shared WASAPI streams with format
   conversion, waits for actual progress, then sets physical levels to 100%
   and centers hardware balance. App faders control levels digitally.
5. Failure restores saved state. A safety Speakers default prevents an
   otherwise silent CABLE-only path. Automatic retries use bounded backoff;
   the original error and WASAPI HRESULT, if supplied, remain visible.

**Amplifier only** uses the same cable capture with just the front output.
**Legacy / Speakers** restores the saved Stereo Mix Listen and endpoint state,
and selects Speakers if CABLE was default. If Listen was previously disabled,
Legacy plays the default output alone; it does not invent a new mirror.
Stereo Mix mirroring can couple signal level to the default endpoint even
when Windows exposes two separate endpoint sliders. The 1% slider probe is
explicitly not a signal-independence test.

In Legacy, [Equalizer APO](https://sourceforge.net/projects/equalizerapo/)
must be installed on both physical endpoints using **Device Selector**
(`Configurator` in older versions). Its managed include is backed up before
changes; **Restore APO backup** restores a selected version. A saved file or
registry registration is reported as configured evidence, not proof of live
processing. Direct routing bypasses only this app's include to avoid applying
its EQ twice; unrelated APO configuration and Realtek effects are preserved.

The graph edits the ten band gains; it is not a measured frequency response.
Below it, **Moving sound — left / right** switches a stereo sweep on or off
for the selected output. Speed and strength are saved per output. It starts
off and never raises a channel above its normal level. This is a stereo
effect; Dolby decoding or an Atmos license is not included. **Advanced →
Quiet pauses** gently fades residual signals below -90 dBFS to zero after
750 ms, then fades back in on sound. It is enabled by default in router mode.
Both features are unavailable in Legacy mode. Electrical hiss after the
digital audio output cannot be removed by this safeguard.
The router additionally mutes its physical Windows outputs after a second
without source audio and restores only its own mutes when sound resumes.
This targets pause noise downstream of the digital silence gate. A 120 ms
buffer provides more scheduling reserve after live ring starvation was seen.
Intermittent analogue noise has not been confirmed eliminated by listening.
The saved recovery journal currently records the front amplifier endpoint at
3% volume with left/right balance at -16.7%, and the latest available stream
logs show `AUDCLNT_E_DEVICE_INVALIDATED` during amplifier startup. These can
make output weak or interrupted, but do not establish the cause of audible
random noise. The app is not currently answering its Flask API, so live noise
capture and a safe endpoint recovery could not be performed during this update.
Loudness is a static contour, not track normalization. The soft limiter has
unity small-signal gain and a bounded knee; a look-ahead brickwall limiter and
dynamic loudness normalization are unavailable. Legacy APO disables both
app-only toggles. DSP enable bypasses the profile's filters, mono and delay;
output faders, balance and trim remain active.

Saved routing restores on app launch. **Start controller and tray at Windows
sign-in** is optional and uses a per-user startup entry. Existing startup
shortcuts are detected; changing the switch retains the old shortcut as a
disabled backup. The tray provides audio mute and routing plus lighting
modes. A graceful exit restores the session and selects Speakers if CABLE
would otherwise be silent; the next successful start reclaims CABLE only
when the fallback is still owned by this app. A recovery journal also survives
a forced process exit. Windows restart and physical reconnect still require
real machine verification; no firmware changes are involved.
If a saved physical output is missing, Dual waits and the website master
controls the currently playable Windows default speaker. Startup does not
replay old Legacy slider levels over a volume changed in Windows. Reconnect
the missing output to let the saved Dual route retry.

See [the audio audit and verification guide](docs/AUDIO-CONTROL.md) for control
coverage, root causes, measurements, rollback details and free noise checks.

### Settings

| Tab | What is there |
|---|---|
| **Device** | ESP32 IP, LED count, connection test, device info |
| **Performance** | Rotation time, high-usage warning, metric colour ramps, output brightness |
| **Music** | Source, input device, renderer, palette, frame rate, sensitivity |
| **Screen** | Mapping style, monitor, frame rate, capture status |
| **About** | Version and project credits |

The settings page saves as you change things; there is no Apply button.

## Performance colour ramps in detail

Each of CPU, RAM and GPU has three colours: **0 %**, **50 %** and **100 %**.
For a ramp `A → B → C`:

- 0–50 % load blends `A` toward `B`
- 50–100 % load blends `B` toward `C`
- the blend happens in HSV, taking the shortest hue path

With blue at 0 %, yellow at 50 % and red at 100 %:

| Load | Colour |
|---|---|
| 0 % | blue `(0, 0, 255)` |
| 10 % | `(0, 153, 255)` |
| 25 % | green `(0, 255, 128)` |
| 50 % | yellow `(255, 255, 0)` |
| 75 % | orange `(255, 128, 0)` |
| 100 % | red `(255, 0, 0)` |

At or above the high-usage warning the strip turns solid red. With **Dim
brightness with load** off, the picked colour is shown exactly; turn it on to
also scale brightness between the minimum and maximum sliders.

## Configuration

On first run the app creates `config.json` next to `app_v2.py` and keeps it in
sync with the settings page. It is ignored by git; `config.example.json` shows
every key with its default value.

| Key | Default | Meaning |
|---|---|---|
| `esp32_ip` | `wled.local` | Address of the WLED device |
| `led_count` | `8` | Number of LEDs on the strip |
| `perf_test_cycle_time` | `5.0` | Seconds each metric is shown |
| `high_usage_threshold` | `90` | Load percentage that forces solid red |
| `perf_cpu_colors` / `perf_ram_colors` / `perf_gpu_colors` | green → red / blues / purples | Three RGB stops per metric |
| `music_renderer` | `spectrum` | Music visual effect |
| `music_source` | `system` | `system` loopback or microphone |
| `music_fps` | `60` | Music frame rate |
| `music_sensitivity` | `1.6` | Beat-detection threshold |
| `music_bass_sensitivity` / `music_mid_sensitivity` / `music_treble_sensitivity` | `1.0` | Per-range gain applied to lighting analysis only |
| `music_reaction_speed` | `0.55` | FFT attack/release response used by WLED lighting |
| `volume_light_enabled` | `true` | Brief white LED count for Windows volume in every lighting mode |
| `audio_output_roles` | auto-detected | Core Audio endpoint IDs assigned to speakers and amplifier |
| `audio_dsp_profiles` | `{}` | Persistent Equalizer APO profile keyed by output endpoint ID |
| `screen_mode` | `dominant` | `dominant`, `average`, `bands` or `edges` |
| `screen_monitor` | `1` | Monitor number (1-based) |
| `screen_fps` | `30` | Target capture rate |

Deleting `config.json` and restarting restores every default.

## Tests

With the dashboard running:

```powershell
python tests/verify_v2.py
```

Unit and browser-state regressions (no network dependencies):

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
node --test tests/test_sound_ui.cjs
```

Short real audio verification, with Dual routing already running:

```powershell
python tests/verify_quick_audio.py
```

An optional long stress test is available separately:

```powershell
python tests/verify_audio_path.py --soak 660
python tests/test_music_behavior.py
```

The audio verifier plays quiet tones through VB-Cable, records both physical
endpoint loopbacks, checks per-output EQ/volume/mute, and restores profiles
and source level in `finally`. The 11-minute soak is a synthetic musical
stress signal, not a commercial music recording or a human listening test.
Results appear in local `audio_verification.json` and on Sound. Digital
loopback cannot prove absence of analogue hiss, hum, or acoustic distortion.
The front amplifier's measured gain varied during short comparisons; the
0.5 dB power-matching target is not yet verified on this PC.

The script exercises the routes and mode switches over HTTP and prints a
pass/fail summary. `tests/test_music_behavior.py` plays a test tone and checks
that the strip lights up with sound and goes dark in silence.

## Troubleshooting

- [WLED setup and reconnecting the board](docs/WLED-SETUP.md)
- [Device offline, wrong colours, no audio, screen issues](docs/TROUBLESHOOTING.md)
- Application logs: `controller.log`, `controller_console.log`

## License

MIT — see [LICENSE](LICENSE).

**Made by Asif**
