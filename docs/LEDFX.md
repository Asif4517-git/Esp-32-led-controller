# LedFx music lighting

## Integrated studio

The complete requested control panel is embedded below **Home → Music**.
The **LedFx** navigation tab opens the same panel on its own page at `/ledfx`.
It matches the controller's dark design and adapts to desktop and mobile.
The existing Made by Asif attribution remains in About.

1. Enter the local LedFx address and click **Connect**. The default is
   `http://127.0.0.1:8888`; the browser remembers your selection in localStorage.
   This controller's separate instance uses **8889**. The **Use controller’s
   LedFx · 8889** button starts that instance and connects to it.
2. Pick an output card. Its On/Off and brightness control the real virtual,
   which is how LedFx controls physical devices. The device list shows which
   output controls each device; a separate device power API is not invented.
3. Choose an effect or preset. All effect types reported by LedFx are listed.
   Parameters are generated from `/api/schemas`, with `/api/schema` fallback:
   numeric bounds produce sliders, booleans produce switches, colors provide
   a picker plus text, enums produce selectors, and objects/arrays provide
   JSON editing. Read-only/hidden fields are omitted; unsupported types are
   named explicitly. Advanced effect and output properties are collapsible.
4. Scenes can snapshot the current effects, activate, or delete. Each deletion
   is backed up under `.local-audio-backups/ledfx-scenes`. A Restore button
   restores the most recently deleted scene during that connection session.
5. Audio lists LedFx's actual input devices and exposes its supported delay
   and minimum-volume settings. These change lighting analysis, not the
   Windows master or the physical audio route.
6. Global controls pause/resume virtuals and change global brightness.
   Polling every two seconds keeps state synchronized; focused controls and
   queued edits are protected from old replies. Changing effect waits for
   pending parameter saves. Restarting a controller-owned instance preserves
   the panel's selection and starts that service again.

Lighting mutations first hand the strip to LedFx and stop controller DDP.
An intentional pause or virtual Off keeps LedFx running. Returning to
controller effects stops the managed process, or disables only external
virtuals mapped to this ESP32 before local frames resume. Other external
devices are left alone. If an external service is unreachable, local frames
remain suspended until the handoff can be completed; stop that external
LedFx manually if necessary. It is never killed as an unrelated process.

## Browser connectivity

The panel calls `/api/ledfx-panel/proxy` on the controller's own origin. Its
Python backend talks to loopback LedFx, so the browser makes no cross-origin
requests to port 8888/8889. The proxy accepts only known JSON API paths and
local HTTP origins; it does not import arbitrary server settings or relay
scene callback URLs. Cross-origin requests to the proxy are rejected.

On the tested machine, native LedFx returned HTTP 200 with
`Access-Control-Allow-Origin: http://localhost:5000`. Both the native CORS
response and the actual browser/proxy connection were checked. A blocked
port shows “LedFx not reachable.” An HTTPS-hosted deployment was not tested;
the proxy must run behind the same HTTPS origin as the page to retain the
same-origin design. A static website alone cannot use these local Flask routes.

## Verified and remaining limits

Real LedFx 2.2.0 on port 8889 passed schema/inventory loading, virtual On/Off,
virtual/global brightness readback, Energy numeric/color parameters, preset
listing, global pause/resume without service teardown, scene snapshot/
activation/backed-up deletion, audio input selection, delay/minimum-volume
readback, and a friendly unreachable-port check. Settings were restored
without errors. The report is
`.local-audio-backups/ledfx-panel-test-report.json`. Desktop and a 390 px
mobile viewport were checked in the browser. Positive testing on another
LedFx release or an independently installed instance on 8888 remains manual.

Hardware discovery, segment/matrix mapping, integration plugins, asset uploads,
and LedFx's native live pixel preview remain in **Full LedFx interface**.
This panel does not pretend to reproduce every LedFx administration screen.
For a repeatable real API check (changes lighting, restores settings):

```powershell
python tests/verify_ledfx_panel.py --host http://127.0.0.1:8889
```

## Existing On/Off integration

Home → Music and Settings → Music both offer **Use LedFx**, with On and Off.
On selects Music, launches the local LedFx instance and gives it the strip.
Off stops that instance before the controller resumes its own effects.
Other lighting modes and the power button stop LedFx as well. The selection
is saved; selecting Music again can start LedFx automatically. Open LedFx
effects at http://127.0.0.1:8889 to change effects. Existing choices survive
Off/On. The controller's pixel preview is hidden while LedFx owns the strip;
use LedFx's preview for its actual animation.

The supplied source is LedFx 2.2.0 in `LedFx-main/LedFx-main`. Its own audio
analysis, beat detection and effects feed DDP to the existing WLED strip.
In **Follow Windows playback**, it reads CABLE Output when Windows plays into
VB-Cable and listens to the current playback output directly when Windows uses
a physical device. The managed runner loads the loopback library from the
supplied LedFx source. It resolves audio inputs by name and checks for Windows
output changes while running. The **Audio input** menu also supports manual
selection. The audio router still controls both speakers in Dual mode.
The runner exits if its owning controller dies, preventing orphaned senders.
An unexpected LedFx exit returns lighting to the controller and shows an error.

LedFx runs in `.ledfx-runtime`, with a separate configuration/log directory
`.ledfx-controller`, bound to localhost port 8889. `--offline --no-tray` keeps
its automatic update/crash reporting and second tray disabled. Its settings
are separate from any independently installed LedFx instance. No firmware
or WLED settings need changing. No paid software or hardware is required.

To reproduce the free installation using uv:

```powershell
uv venv .ledfx-runtime --python 3.11
uv pip install --python .ledfx-runtime\Scripts\python.exe .\LedFx-main\LedFx-main
```

Python 3.11 avoids the optional FLAC/Sendspin build dependencies that required
an absent C++ compiler in the Python 3.13 install attempt. The controller's
existing Python environment and requirements are separate.

Verified here: real LedFx startup, CABLE Output selection, an eight-pixel
Spectrum virtual, WLED reporting live DDP, unchanged controller frame count
while LedFx owns the strip, and Off returning frames to the controller.
Audio stayed muted; a real music listening/reactivity check remains manual.

Colour palettes: the effect workspace reuses every palette returned by the existing WLED /api/palettes catalogue, with previews, search, a solid colour picker and Default colours. Gradient-capable LedFx effects receive the full gradient; effects such as Energy and Scroll receive sampled low/mid/high colours. Fixed-colour effects (such as Rainbow, and Spectrum on an unextended external LedFx instance) keep their selected effect and show a clear unavailable message instead of palette controls. Palette and solid-colour changes never select a different effect; they only patch supported colour settings. Dynamic WLED palettes are labelled snapshots: their current colours are copied, not their WLED animation. Changes are saved as ordinary per-output LedFx effect settings; selection is recovered from these values after reload. No WLED palette IDs are sent to LedFx.


### Spectrum palettes in the managed instance

The controller-owned LedFx on port 8889 loads `ledfx_spectrum.py` through
`ledfx_runner.py` before reading effects and schemas. It extends the existing
Spectrum class with a validated `gradient` and `palette_enabled` setting, using
its original frequency, transient and decay filters. Palette colours span the
strip; each pixel retains the original Spectrum peak envelope. Values are bounded
and silence remains zero. The original RGB rendering is unchanged while
**Use palette colours** is off (the default for old configurations).

Selecting any palette or solid colour enables palette rendering automatically;
**Default colours** or switching **Use palette colours** off restores original
RGB rendering. Spectrum remains selected, and these settings persist in LedFx.
The extension changes neither installed package files nor ESP32 firmware. It was
tested against the isolated LedFx 2.2.0 runtime. Separately launched LedFx instances
do not load this extension; their actual schema determines available controls.

Focused renderer tests (no audio playback):
`.ledfx-runtime\Scripts\python.exe -m unittest discover -s tests -p test_ledfx_spectrum.py -v`
