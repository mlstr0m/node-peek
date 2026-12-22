# Node Peek — tests

## End-to-end: custom node support (automated, headless)

Simulates an add-on that registers `ShaderNodeCustomGroup` nodes (per-instance
trees, property-driven rebuild, shared trees, a custom node inside a regular
group, a pure-Python unrenderable node), then drives the **real worker** with
two sequential jobs and checks every preview.

```sh
BL=/Applications/Blender.app/Contents/MacOS/Blender   # your blender binary
DIR=$(mktemp -d)
"$BL" --background --factory-startup --python tests/make_real_lib.py -- "$DIR"
python3 tests/e2e_real.py "$BL" worker.py "$DIR"
```

Expected: 12 × `PASS`, ending with `E2E_REAL_OK`. The printed PNG paths can be
inspected by eye (coarse vs fine checker, gradient, sphere).

What it verifies:

- both instances of a custom type get **distinct** thumbnails (per-instance trees);
- a custom node **inside a group** contributes to the group's thumbnail;
- built-in nodes **downstream of a custom node** render correctly;
- pure-Python nodes (no internal tree) are skipped, not given a flat thumbnail;
- a bogus stub idname doesn't break the job;
- a **plain material** in the same worker session takes the unchanged fast path.
- normalization produces a full-frame readable gradient for HDR data, leaves
  an ordinary 0–1 gradient visually unchanged within one 8-bit PNG level, and
  lets a shader preview reuse its existing cache entry. The assertion reads the
  actual PNG pixels, so rendering the wrong Blender scene cannot pass.
- temporary float EXR files are removed after normalization.

## Per-node preview sizing (automated, headless)

```sh
"$BL" --background --factory-startup --python-exit-code 1 \
  --python tests/test_preview_resize.py
```

Expected: every line is `PASS`, ending with `PREVIEW_RESIZE_OK`.

What it verifies:

- one or several selected nodes can be resized from 25% to 300%;
- unselected nodes keep their own size;
- material and group paths keep identically named nodes isolated;
- reset selected and reset all have the expected scope;
- 100% falls back to the default without storing redundant state;
- registering and resizing previews never dirties the `.blend`.

## Manual: live check in your own Blender

Open `tests/manual_test_custom_nodes.py` in Blender's Text Editor and Run,
with an object selected and Node Peek enabled. A "NP Test Checker" custom node
is added to the active material: its thumbnail (and the BSDF's) should show the
checker, and dragging its **Scale** slider should refresh both within ~1 s.

## Preview shader compatibility (automated, headless)

```sh
"$BL" --background --factory-startup --python-exit-code 1 \
  --python tests/test_preview_colorspace.py
```

Expected: `PREVIEW_COLORSPACE_OK`. Uses real Blender nodes with a fake GPU to
verify both the modern built-in shader path and the legacy fallback, including
cache/reset behavior, viewport resize, alpha blend, and overlay/scene toggles.
This catches Python integration regressions; it does not compile a Blender GPU
shader in background mode.

Optional: on a machine with an EGL OpenGL backend (e.g. Mesa software rendering
on Linux), install `moderngl` into a separate test environment and run:

```sh
python3 tests/test_fallback_glsl.py
```

Expected: `FALLBACK_GLSL_OK`. Compiles the actual fallback shader and draws a
small RGBA texture at two viewport sizes, checking sRGB encoding, transparency,
texture orientation and geometry. No runtime dependency is added to Node Peek.

The resize test additionally compares Blender datablock/custom-property and node
graph state before and after each operation, and verifies the saved file hash.
This matters because `bpy.data.is_dirty` can already be true at factory startup
and remain true after save/reopen in Blender's background mode (observed on
4.3.2). The test verifies the flag remains unchanged but does not mistake an
already-dirty starting state for a registration-induced file edit.

A live Blender Shader Editor smoke test is still needed before release: on Mac
(Metal) and Windows/Linux, turn on previews for a selected node, zoom/resize the
editor, compare colors with known sRGB texture, toggle overlays, and disable/
re-enable the add-on. Verify on supported Blender 4.x and 5.x. The headless
and standalone tests do not exercise Blender's actual GPU context on Metal.

## Startup mode and visibility (automated, headless)

```sh
"$BL" --background --factory-startup --python-exit-code 1 \
  --python tests/test_startup_mode.py
```

Expected: `STARTUP_MODE_OK`. Runs with real Blender RNA, creates and reopens
throwaway blend files in a temporary directory, verifies the three startup
modes and legacy state restoration, proves that default/disabled startup
do not modify scene visibility properties, and starts/stops a real worker
job to ensure disabled mode neither dispatches nor processes stale responses.
No user's .blend, add-on preferences, or existing cache is touched.

## Hold-to-peek mode (issue #5)

```sh
"$BL" --background --factory-startup --python-exit-code 1 \
  --python tests/test_hover.py
python3 tests/test_hover_worker.py "$BL"
```

Expected: `HOVER_UI_LOGIC_OK` and `HOVER_WORKER_OK`. The first test exercises
cursor geometry, input lifecycle, pinned previews, exact group-path targeting,
unchanged existing modes and no idle dispatch, with deterministic UI-event
stand-ins and real Blender material RNA. The second runs the real worker and
checks scoped renders, PNG cache reuse and the regular full-tree request.

Interactive smoke test (not covered by the headless UI test):

1. Open a Shader Editor, choose *Show Previews → Hover (Hold Shortcut)* and
   hover a texture node; hold Alt+Shift+P until its preview appears.
2. Move within/across nodes, zoom or pan, and check that the preview follows
   the cursor, stays on-screen and does not change selection. Wheel zoom is
   allowed; starting another editing tool (including MMB pan) ends the peek.
3. Release the key or a modifier, leave the editor/window, switch workspace,
   turn off overlays/Node Peek, and load another file. Verify no lingering
   preview and no new render jobs with no pins after release. Rebind to a
   single key, start a transform or pan during a peek, and release the key;
   verify the preview does not stick. Lost key-up also has a 30 s fail-safe.
4. Pin a node and verify it persists after release; enter a group to ensure
   same-named nodes at different hierarchy levels have different previews.
   Peek at A, then B, then return to A; the existing texture should appear
   immediately, without a new worker request. Edit A and verify its outdated
   thumbnail is hidden until the revised material renders.
5. Change the *Peek at Node* shortcut in Blender's Keymap and test it again.
   Verify Selected Nodes / All Nodes are unchanged. Test on Blender 4.2/4.5
   (macOS Metal) and 5.x as well as other supported platforms before release.

## Worker response identity and watchdog (automated, headless)

```sh
"$BL" --background --factory-startup --python-exit-code 1 \
  --python tests/test_worker_response.py
```

Expected: `WORKER_RESPONSE_OK`. Uses a deterministic clock and temporary JSON
files to verify unchanged partial snapshots do not refresh the timeout; the
watchdog detects a stalled job; replies to unrelated sequences are ignored even
after consecutive file loads; and a late stale response cannot erase a newly
replaced, valid response. The color regression additionally exercises real
`GPUShaderCreateInfo` declarations in Blender, a simulated compile failure,
and lazy retry only after reset. The standalone EGL test validates the GLSL
body with equivalent resource declarations, not actual Metal/Vulkan compilation.

Optional denoise-enabled official Blender: `python3 tests/test_hover_worker.py "$BL" --include-bsdf` verifies scoped Principled BSDF thumbnail rendering, actual sphere pixels (colored center, neutral corner), and cache reuse/full-tree fallback. The default flat-only fixture works even on Linux distributions without the Cycles denoiser.

## Multiwindow startup/hover view selection

```sh
"$BL" -b --factory-startup --python-exit-code 1 --python tests/test_multiwindow_startup.py
```

This test exercises enabled/disabled scenes, overlays, an inactive shader editor, second-window hover priority, and file state migration using deterministic window/area stand-ins and Blender's real datablocks.
