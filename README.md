# Node Peek

**Live rendered thumbnail previews above every node in the Blender Shader Editor.**

Node Peek renders a small thumbnail of each node's output and draws it above the
node, updating as you work — so you can *see* what every node in your shader is
doing without plugging it into the output.

Previews are computed by a separate background Blender process, so your UI stays
responsive. **Your shader graph is never modified.** By default no preview
settings are written into your .blend file; the optional Remember Last Saved
State preference stores only the visibility toggle when you save it.

![Procedural bark material with a preview above every node](screenshots/01-procedural-bark.png)

![Meadow material mixing image textures, previews above each node](screenshots/02-meadow-material.png)

> An independent, clean-room implementation inspired by the idea behind the
> commercial "Node Preview" add-on. It shares none of that product's code.

Requires **Blender 4.2+**. Works on macOS, Linux, and Windows.

> **How this was built:** the idea, the UX design and the testing are mine
> (mlstr0m). The code was written by **Claude** (Anthropic) from my specs, and
> hand-tested in Blender before every release.

## Install

1. Download `node_peek.zip` (or zip the `node_peek/` folder yourself).
2. Blender → Edit → Preferences → Add-ons → **Install from Disk…** → pick the zip.
3. Enable it. Open a Shader Editor and select an object with a node material.

## Usage

- Select a node and its preview appears. Deselect everything and the graph goes
  back to being clean. This is the default (*Show Previews → Selected Nodes*).
- Want a preview on every node instead? Switch *Show Previews* to **All Nodes**.
- Want an on-demand preview instead? Choose **Hover (Hold Shortcut)** and hold
  **Alt+Shift+P** with the pointer over a previewable node in the Shader Editor.
  The preview follows the cursor and disappears on release; pinned previews
  stay visible. Change the **Peek at Node** shortcut under Blender Preferences
  → Keymap → Node Editor. Starting another editing tool ends the peek, so its
  modal handler cannot leave a preview stuck. A lost key-up expires after 30 s
  without key repeats (release and hold again if your OS disables repeats).
  Hover mode requests only missing hovered/pinned nodes, reuses previews from
  the same material/group revision, and does no rendering while idle.
- Previews are an overlay: the Shader Editor's **Overlays** button switches them
  off and suspends the worker if no other eligible editor is visible. Both
  controls live in the **Overlays popover** in the header.
- Sidebar (**N**) → **Node Peek** tab for the same controls plus maintenance
  (Refresh, Clear, resolution).
- To resize previews independently, select one or more nodes and drag
  **Individual Preview Size → Selected** (25–300%). The reset buttons restore
  either the selected nodes or every custom size.
- **Ctrl+Shift+P** — pin the selected nodes' previews so they stay visible after
  you select something else. Useful to watch one node's result while tweaking
  another. *Unpin All* clears them.
- Enter a node group (**Tab**) and its interior nodes get previews too.

Individual sizes only affect the current Blender session. They are deliberately
kept outside the scene, so resizing a preview never modifies or dirties the
`.blend` file.

**Starting disabled:** under Edit → Preferences → Add-ons → Node Peek, choose
**On File Open → Disabled**. The next file you open starts without previews or
a background renderer. Turn on *Node Peek Previews* in the Overlays popover or
the sidebar when needed. Turning it off hides that scene's previews; the
shared worker stops when no visible enabled material Shader Editor remains
in any window. The Shader Editor's own Overlays switch also hides the previews
and suspends background work when no other enabled editor needs it.

Choose **Remember Last Saved State** to opt into storing each local scene's
visibility toggle in its .blend when Blender saves normally. Node Peek never
saves the file itself. A file with no saved toggle starts enabled. On Blender 5 the add-on can read
legacy visibility values via Blender's system-property migration API; no
legacy properties are deleted or changed on file open. The startup
setting applies at the next file open (or add-on enable), not to the toggle of
the currently open file. If you change the preference to Remember and save the
current file, its current toggle is remembered. The two other startup modes
don't write that setting. Save your Blender preferences to retain your choice
across sessions.

| Preference | Meaning |
|---|---|
| Show Previews | *Selected Nodes* (default) previews the selection plus any pinned nodes; *All Nodes* previews everything; *Hover (Hold Shortcut)* previews the hovered node while the shortcut is held, plus pins |
| On File Open | *Enabled* (default), *Disabled* (no background renders), or *Remember Last Saved State* (restore the toggle saved in that file) |
| Thumbnail Resolution | 32–512 px render size per node |
| Update Delay | Debounce after the last edit before re-rendering |
| Render Engine | Cycles (reliable) or EEVEE (experimental — often black in background) |
| Normalize Out-of-Range Data | Normalizes only RGB channels outside 0–1; in-range maps and shader previews stay unchanged |
| Individual Preview Size | Resize the selected nodes' previews from 25% to 300%, without re-rendering |

## How it works

- A **single** background Blender (`blender --background`, running `worker.py`)
  starts once and stays alive — no per-edit startup cost. Requests are sent over
  the worker's **stdin**: it blocks on read (zero idle CPU) and exits on EOF if
  Blender closes the pipe, on any platform.
- On a change, the add-on writes just the **active material** (`libraries.write`,
  not the whole .blend) and sends a request. A cheap tree fingerprint suppresses
  requests when nothing preview-relevant changed (e.g. selecting a node).
- The worker hashes each node's content — everything upstream, node-group
  internals, and image file mtimes. Only nodes whose hash isn't **already cached**
  are re-rendered; the rest are reused instantly. The cache survives undo/redo
  and reverted tweaks.
- Results are **streamed**: the node you're editing renders first and appears
  immediately, without waiting for the whole job.
- Texture/color/vector nodes render as a flat **map** (orthographic plane +
  emission, 1 sample — noise-free). When normalization is enabled, only RGB
  channels with values outside 0–1 are mapped to their visible range before
  PNG conversion; maps already inside that range remain visually unchanged.
  Real shader nodes render as a shaded **sphere** (adaptive sampling + denoise)
  and always bypass normalization.
- Image texture datablocks are **cached across jobs**; renders land in the cache
  via atomic rename (a killed worker can't corrupt it); GPU textures are
  content-addressed and shared between nodes with identical output.
- **Custom nodes from other add-ons** (`ShaderNodeCustomGroup`) are supported:
  the worker registers lightweight stub types so they render exactly as they do
  in your own scene — including everything downstream of them.

| Situation | Cost |
|---|---|
| First open of a material | Renders every node once (fills the cache) |
| Tweak one node's value | Re-renders that node + downstream only, edited node first |
| Undo / revert a value | Instant — served from cache |
| Switch object / material | Cached nodes instant, new ones rendered |
| Select / move a node | No render (fingerprint unchanged) |
| Idle | Worker blocked on stdin — zero wake-ups |

## Node groups

Entering a group shows per-node previews **inside** it, rendered for the specific
instance you navigated through (its inputs are baked in) by temporarily routing
each node's output through the group interface in the throwaway worker copy —
your file is never touched. Arbitrary nesting depth is supported.

A group used by several instances resolves to **one representative instance**
when you step in (the first found); with a single instance it is exact.

## Known limitations

- Multiple visible Shader Editors at different group depths or with different
  materials: one shared worker serves one editor at a time (the exact held
  Hover editor takes priority, otherwise the invoking eligible editor or the
  first eligible one). Other enabled windows still work when one scene's
  previews are disabled.
- Painting into a **packed** image doesn't invalidate the cache (no file mtime) —
  use **Refresh Previews**.
- Previews render the **Surface** shader only: a material driven by the Material
  Output **Displacement** input shows its bump/normal detail but not the
  displaced silhouette.
- Collapsed (hidden) nodes are skipped.
- Add-on nodes that are **not** custom groups (pure-Python nodes, nodes from
  other render engines) can't be rendered by Cycles — in your own render
  either — so they get no thumbnail rather than a misleading flat one.
- View transform is forced to **Standard**, so previews won't match an
  AgX/Filmic look.
- **Normalize Out-of-Range Data** is an inspection aid, not colour-accurate:
  channels outside 0–1 are rescaled independently and can change colour
  relationships.
- World and Geometry Nodes trees are not handled (Shader Editor only).

## Troubleshooting

The background worker logs to `worker.log` (its path is printed to Blender's
console — Window → Toggle System Console — on the first render). If previews
don't appear, that log shows whether renders are failing and why. **Refresh
Previews** re-renders everything ignoring the cache.

## Credits

Built by **mlstr0m**.

The idea, the UX design and the testing are mine. The code itself was written by
**Claude** (Anthropic), working from my specs and iterating on my feedback. Every
release was tested by hand in Blender before shipping.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). (Blender add-ons must be GPL-compatible
because they link against Blender's Python API.)

## Contributing

Issues and pull requests welcome. The whole add-on is two files: `__init__.py`
(the Blender-side UI, drawing, and IPC) and `worker.py` (the background renderer).
