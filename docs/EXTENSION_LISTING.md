# Node Peek — extensions.blender.org listing

> Paste the body below into the **Description** field on extensions.blender.org.
> Fill the short fields from the table first.

## Store fields

| Field | Value |
|---|---|
| Name | Node Peek |
| Tagline | Live rendered thumbnail previews above shader nodes |
| Tags | Node, Material |
| License | GPL-3.0-or-later |
| Website | https://github.com/mlstr0m/node-peek |
| Support / Bug tracker | https://github.com/mlstr0m/node-peek/issues |

---

## Description (Markdown body)

**See what every node does — without plugging it into the output.**

Node Peek renders a small thumbnail above each node in the Shader Editor,
showing that node's actual output. Textures, ramps, math, mixes, and full BSDFs
all get a live preview, so you can read a material at a glance instead of
rewiring it to the Material Output over and over.

### Features

- **Previews follow your selection** — select a node to see its result, deselect
  to get a clean graph back. Dense node trees stay readable instead of being
  buried under thumbnails. Prefer a preview on everything? One click switches to
  *All Nodes*.
- **Hold to peek** — choose *Hover (Hold Shortcut)* and hold `Alt+Shift+P` over
  a node to preview it beside the cursor. The shortcut is customizable.
- **A real overlay** — the controls sit in the Shader Editor's Overlays popover
  and obey the Overlays toggle, like every other overlay in Blender.
- **A preview on (almost) every node** — texture, colour and vector nodes show a
  flat 2D map; shader nodes show a lit sphere.
- **Pin what you're watching** — `Ctrl+Shift+P` keeps a preview on screen while
  you tweak a different node.
- **Live updates** — tweak a value and the affected previews refresh on their own.
- **Never blocks Blender** — previews are rendered in a separate background
  process, so the interface stays responsive even on heavy graphs.
- **Non-destructive** — your shaders are never modified. The optional
  Remember Last Saved State setting stores only the visibility toggle when
  Blender saves your .blend normally; otherwise visibility is session-only.
- **Start disabled** — keep the background renderer off until you need it.
- **Smart caching** — only nodes that actually changed re-render; results are
  reused across undo/redo and reverted tweaks.
- **Node-group aware** — step into a group and its interior gets previews too,
  evaluated with that instance's real inputs.
- **Light on resources** — thumbnails render at 1 sample where possible, on a
  capped number of threads, at low process priority.

### How it works

When your material changes, Node Peek hands a copy of just that material to a
persistent background Blender running in `--background` mode. It renders each
changed node's output to a small image, which the add-on then draws above the
node with the GPU. Your actual scene is never modified and never re-rendered.

### Usage

1. Open a **Shader Editor** and select an object with a node-based material.
2. Select a node: its preview appears above it. Deselect: the graph is clean again.
3. Header → **Overlays** popover for the display mode, or the **N-panel → Node
   Peek** for the same controls plus resolution, refresh and clear.
4. Want previews on every node at once? Set *Show Previews* to **All Nodes**.
5. Press **Ctrl+Shift+P** to pin a preview so it survives changing the selection.

### Requirements

- Blender **4.2 or newer**.
- Previews render with **Cycles** in the background process (this is reliable
  headless; EEVEE is available as an experimental option but often renders black
  without a GPU context).

### Good to know

- Previews render the **surface** shader. A material driven by the Material
  Output **Displacement** input shows its bump/normal detail but not the
  displaced silhouette.
- Repainting a **packed** image doesn't auto-invalidate its preview — use
  *Refresh Previews*.
- The view transform is fixed to **Standard**, so previews don't match an
  AgX/Filmic look.

### Open source

GPL-3.0-or-later. Source, issues and contributions:
**https://github.com/mlstr0m/node-peek**

Built by **mlstr0m**.
The idea, the UX design and the testing are mine; the code was written by
**Claude** (Anthropic) from my specs, and hand-tested in Blender before each release.

*Independent, clean-room implementation inspired by the idea behind the
commercial "Node Preview" add-on. It shares none of that product's code.*
