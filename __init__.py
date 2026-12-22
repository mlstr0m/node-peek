# SPDX-License-Identifier: GPL-3.0-or-later
# Node Peek — live rendered thumbnails above shader nodes.
# Copyright (C) 2026 Aurélien (mlstr0m).
# Idea, UX design and testing: mlstr0m. Code written by Claude (Anthropic).
"""
Node Peek
=================

Renders a small thumbnail above every node in the Shader Editor showing the
output of that node. Previews are computed by a *separate* Blender process
launched in ``--background`` mode, so the UI stays responsive and shaders are
never modified. An opt-in startup preference remembers the visibility setting
when Blender saves the file normally.

This is an independent, clean-room implementation inspired by the commercial
"Node Preview" add-on. It does not contain any of that product's code.
"""

bl_info = {
    "name": "Node Peek",
    "author": "mlstr0m",
    "version": (0, 7, 0),
    "blender": (4, 2, 0),
    "location": "Shader Editor > Overlays popover  /  Sidebar (N) > Node Peek  /  Ctrl+Shift+P",
    "description": "Rendered thumbnail previews above shader nodes, computed in a background process.",
    "category": "Node",
}

import os
import json
import time
import shutil
import hashlib
import tempfile
import subprocess

import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader

# ---------------------------------------------------------------------------
# Runtime state (never persisted to the .blend)
# ---------------------------------------------------------------------------

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER_SCRIPT = os.path.join(ADDON_DIR, "worker.py")

# restart the worker if an in-flight job streams no progress for this long
# (a real render hang; steady progress keeps resetting the clock)
_STUCK_TIMEOUT = 90.0

# separates the group-instance path from the node name in a preview key.
# NUL can't appear in a Blender ID name. Keep in sync with PATH_SEP in worker.py.
PATH_SEP = "\x00"

# GPU textures are shared per png (content-addressed), nodes map onto them.
# The Image datablocks are kept alive on purpose: gpu.texture.from_image()
# does not guarantee the texture survives its source image, so we only free
# an image when its texture is dropped.
_tex_by_path = {}     # png path -> gpu.types.GPUTexture
_img_by_path = {}     # png path -> bpy.types.Image (kept alive, dot-named)
_node_pngpath = {}    # node name -> png path
_textures_material = None  # material name the current previews belong to

# Pinned previews: nodes that keep their preview in SELECTED mode even once
# they are deselected. Keyed like _preview_scale_by_key (material + group path
# + node name) because every material's embedded tree is literally named
# "Shader Nodetree", so a "tree_name/node_name" key collides across materials.
_pinned_nodes = set()

# Per-node draw scale. Keys include material + group-instance path + node name,
# so identically named nodes in different materials/groups never collide.
# Runtime-only by design: resizing previews must never dirty the user's .blend.
_preview_scale_by_key = {}
_PREVIEW_SCALE_MIN = 0.25
_PREVIEW_SCALE_MAX = 3.0

# persistent background worker + IPC state
_worker = {
    "proc": None,        # the long-lived Blender --background process
    "job_dir": None,     # response.json + material.blend live here
    "cache_dir": None,   # <hash>.png render cache (shared across jobs)
}
_retired_workers = []    # don't lose process handles on a rare kill timeout
_req_seq = 0             # last request id we sent
_pending_seq = -1        # request awaiting a *final* (done) response
_consumed_seq = -1       # last final response we already applied
_force_next = False      # next request ignores the cache (Refresh button)
_worker_failures = 0     # consecutive worker deaths; circuit-breaks at 3
_reload_seq = -1         # seq whose freshly-rendered pngs we track
_reloaded = set()        # png names already (re)loaded for _reload_seq
_progress_time = 0.0     # last time the in-flight job showed progress
_last_response_snapshot = None  # last distinct response accepted for the pending seq
_last_path = None        # group-instance path (list of node names) last sent

_dirty = False           # a depsgraph edit happened, re-render is pending
_last_edit_time = 0.0    # for debouncing
_last_material = None    # name of the material we last kicked a render for
_last_fingerprint = None  # tree fingerprint of the last dispatched request
_draw_handle = None      # SpaceNodeEditor draw handler

# The visibility toggle is normally runtime-only. Remember mode opts in to
# persisting just this Boolean in the scene on Blender's normal save.
_show_by_scene = {}      # scene session UID -> current UI state
_startup_mode_at_load = 'ENABLED'
# Hover mode owns exactly one transient session. Never store RNA references
# across events: file loads, workspace changes and split editors invalidate them.
_hover_session = None
_last_hover_targets = None  # desired keys last checked (None for full-tree)
_hover_cache_scope = None   # (material name, group path, render fingerprint)
_hover_cache_ready = False  # false until a possible graph edit is revalidated
_hover_attempted = set()    # includes unrenderable keys, not just textures
_pending_hover_scope = None
_pending_hover_targets = ()
_pending_hover_corrupt = set()
_serialized_material_key = None  # material-only fingerprint and lib location
_HOVER_KEY_TIMEOUT = 30.0   # lost-release fail-safe; repeats renew the hold

# ---------------------------------------------------------------------------
# Custom 2D image shader
# ---------------------------------------------------------------------------

# IMAGE_SCENE_LINEAR_TO_REC709_SRGB was added in Blender 5.0. Keep native
# shader ownership with Blender; cache the missing-builtin result and the
# fallback shader. Never compile in register() without an active GPU context.
_image_builtin_available = None
_custom_image_shader = None
_image_shader_failed = False


def _reset_image_shader():
    """Release the fallback and re-probe on the next actual draw."""
    global _image_builtin_available, _custom_image_shader, _image_shader_failed
    _image_builtin_available = None
    _custom_image_shader = None
    _image_shader_failed = False


def _get_image_shader():
    """Return a 2D image shader that displays scene-linear textures correctly
    on a POST_PIXEL target (which expects Rec.709 sRGB values).

    Blender 5.0+ has IMAGE_SCENE_LINEAR_TO_REC709_SRGB built in. On older
    versions we compile a custom shader doing the same linear→sRGB conversion,
    plus the pixel→NDC transform that builtin 2D shaders handle implicitly.
    """
    global _image_builtin_available, _custom_image_shader, _image_shader_failed
    if _image_shader_failed:
        return None, False
    try:
        if _image_builtin_available is not False:
            try:
                shader = gpu.shader.from_builtin('IMAGE_SCENE_LINEAR_TO_REC709_SRGB')
            except ValueError:
                # Older versions raise on this name. Do not incur an exception
                # again on every draw; the available builtin set is version-fixed.
                _image_builtin_available = False
            else:
                _image_builtin_available = True
                return shader, False

        if _custom_image_shader is None:
            # Declare resources and varyings through Blender's create-info API.
            # Unlike the raw GPUShader GLSL constructor, this is portable to
            # Metal and Vulkan. POST_PIXEL positions are region-local pixels.
            vertex = """
                void main() {
                    vec2 ndc = (pos / viewport_size) * 2.0 - 1.0;
                    gl_Position = vec4(ndc, 0.0, 1.0);
                    texCoord_interp = texCoord;
                }
            """
            fragment = """
                float nodepeek_linear_to_srgb(float c) {
                    if (c <= 0.0031308) {
                        return c * 12.92;
                    }
                    return 1.055 * pow(c, 1.0 / 2.4) - 0.055;
                }

                void main() {
                    vec4 tex = texture(image, texCoord_interp);
                    vec3 srgb = vec3(nodepeek_linear_to_srgb(tex.r),
                                     nodepeek_linear_to_srgb(tex.g),
                                     nodepeek_linear_to_srgb(tex.b));
                    fragColor = vec4(srgb, tex.a);
                }
            """
            interface = gpu.types.GPUStageInterfaceInfo("nodepeek_image_interface")
            interface.smooth('VEC2', "texCoord_interp")
            info = gpu.types.GPUShaderCreateInfo()
            info.push_constant('VEC2', "viewport_size")
            info.vertex_in(0, 'VEC2', "pos")
            info.vertex_in(1, 'VEC2', "texCoord")
            info.vertex_out(interface)
            info.sampler(0, 'FLOAT_2D', "image")
            info.fragment_out(0, 'VEC4', "fragColor")
            info.vertex_source(vertex)
            info.fragment_source(fragment)
            _custom_image_shader = gpu.shader.create_from_info(info)
            if _custom_image_shader is None:
                raise RuntimeError("could not create fallback shader")
        return _custom_image_shader, True
    except Exception as exc:  # noqa: BLE001
        # A failed GPU setup must not retry/log on every editor redraw or
        # silently display incorrect colors. Re-enabling the add-on re-probes.
        _image_shader_failed = True
        print("[Node Peek] preview shader unavailable:", exc)
        return None, False


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------

def _pref_rerender(_self, _context):
    """Changing resolution/engine must trigger a re-render."""
    global _dirty, _last_edit_time, _last_fingerprint, _hover_cache_ready
    _last_fingerprint = None
    _hover_cache_ready = False
    _dirty = True
    _last_edit_time = 0.0


def _pref_redraw(_self, _context):
    _tag_redraw_node_editors()


def _pref_display_mode(_self, _context):
    _end_hover()
    _pref_rerender(_self, _context)
    _tag_redraw_node_editors()


class NODEPEEK_Preferences(bpy.types.AddonPreferences):
    # extensions are imported as bl_ext.<repo>.<id>; __package__ resolves to
    # that full path (and stays correct if code moves to a submodule), whereas
    # __name__ would not. See the Blender extensions add-on docs.
    bl_idname = __package__

    resolution: bpy.props.IntProperty(
        name="Thumbnail Resolution",
        description="Pixel size of each rendered preview (higher = sharper but slower)",
        default=150, min=32, max=512,
        update=_pref_rerender,
    )
    display_mode: bpy.props.EnumProperty(
        name="Show Previews",
        description="Which nodes get a preview thumbnail",
        items=[
            ('SELECTED', "Selected Nodes",
             "Preview the selected nodes only, plus any pinned ones. Keeps "
             "dense node trees readable"),
            ('ALL', "All Nodes",
             "Preview every compatible node in the tree"),
            ('HOVER', "Hover (Hold Shortcut)",
             "Hold the Peek at Node shortcut over a node to preview it near "
             "the cursor. Pinned previews remain visible"),
        ],
        default='SELECTED',
        update=_pref_display_mode,
    )
    startup_mode: bpy.props.EnumProperty(
        name="On File Open",
        description="Initial state when opening a blend file (or enabling "
                    "the add-on). Only Remember Last Saved State stores "
                    "the visibility setting when you save a file.",
        items=[
            ('ENABLED', "Enabled", "Start each file with previews enabled"),
            ('DISABLED', "Disabled",
             "Start each file with previews disabled; no background renders"),
            ('REMEMBER', "Remember Last Saved State",
             "Restore the state saved in this blend file; enable if absent"),
        ],
        default='ENABLED',
    )
    debounce: bpy.props.FloatProperty(
        name="Update Delay (s)",
        description="Wait this long after the last edit before re-rendering",
        default=0.4, min=0.0, max=3.0,
    )
    engine: bpy.props.EnumProperty(
        name="Render Engine",
        items=[
            ('CYCLES', "Cycles (recommended)",
             "Renders reliably in the background process"),
            ('EEVEE', "EEVEE (experimental)",
             "Faster, but often renders black in background mode"),
        ],
        default='CYCLES',
        update=_pref_rerender,
    )
    normalize_data_previews: bpy.props.BoolProperty(
        name="Normalize Out-of-Range Data",
        description="Automatically normalize only RGB channels whose preview "
                    "values fall outside the 0 to 1 range. In-range maps and "
                    "shader previews remain unchanged",
        default=False,
        update=_pref_rerender,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "display_mode")
        layout.prop(self, "startup_mode")
        layout.prop(self, "resolution")
        layout.prop(self, "debounce")
        layout.prop(self, "engine")
        layout.prop(self, "normalize_data_previews")
        layout.label(text="Pin previews on selected nodes: Ctrl+Shift+P",
                     icon='INFO')
        if self.display_mode == 'HOVER':
            layout.label(text="Peek at Node: hold Alt+Shift+P (editable in Keymap)",
                         icon='INFO')
        layout.label(text="Previews follow the Shader Editor Overlays toggle",
                     icon='OVERLAY')


def _prefs():
    return bpy.context.preferences.addons[__package__].preferences


def _current_startup_mode():
    try:
        # Keep import/register usable in headless tests and during reload, when
        # Blender may not yet have populated the add-on preferences.
        return getattr(_prefs(), "startup_mode", 'ENABLED')
    except KeyError:
        return 'ENABLED'


def _reset_preview_visibility():
    global _startup_mode_at_load
    _startup_mode_at_load = _current_startup_mode()
    _show_by_scene.clear()


def _scene_key(scene):
    # ID.session_uid is stable across renames and undo in supported releases.
    return scene.session_uid


def _saved_preview_visibility(scene):
    # Our opt-in save handler writes a user Custom Property (not RNA storage).
    value = scene.get("node_peek_show", None)
    if value is not None:
        return bool(value)
    # Blender 5 separates the old runtime-defined BoolProperty's system
    # storage from user custom properties. Read the old value via Blender's
    # documented migration API; don't write or delete the legacy data.
    try:
        system_properties_get = getattr(scene, "bl_system_properties_get", None)
        if system_properties_get is not None:
            props = system_properties_get()
            if props is not None:
                return bool(props.get("node_peek_show", True))
    except (AttributeError, KeyError, TypeError, RuntimeError, ReferenceError):
        pass
    return True


def _get_preview_visibility(scene):
    key = _scene_key(scene)
    if key not in _show_by_scene:
        # Cache the loaded setting in runtime state, never in the scene.
        _show_by_scene[key] = (_saved_preview_visibility(scene)
                               if _startup_mode_at_load == 'REMEMBER'
                               else _startup_mode_at_load != 'DISABLED')
    return _show_by_scene[key]


def _set_preview_visibility(scene, value):
    _show_by_scene[_scene_key(scene)] = bool(value)


def _previews_enabled(context):
    scene = getattr(context, "scene", None)
    return scene is not None and bool(getattr(scene, "node_peek_show", True))


def _on_preview_visibility_changed(scene, context):
    # The timer's context may refer to a different window. Pause the shared
    # worker only when no enabled, visible Shader Editor remains.
    if not getattr(scene, "node_peek_show", True):
        if _select_render_view(context) is None:
            _suspend_rendering()
    _tag_redraw_node_editors()


@persistent
def _on_save_pre(_dummy):
    """Only opt-in remember mode stores the visibility with a normal save."""
    if _current_startup_mode() != 'REMEMBER':
        return
    for scene in bpy.data.scenes:
        if scene.library is not None or not getattr(scene, 'is_editable', True):
            continue  # never write linked/read-only scene datablocks
        value = _get_preview_visibility(scene)
        # Missing values imply True unless migrating a legacy False. Store
        # even an explicit True in that case so the older False can't override
        # the user's new choice on the next open.
        stored = scene.get("node_peek_show", None)
        if ((stored is None and (not value or not _saved_preview_visibility(scene)))
                or (stored is not None and bool(stored) != value)):
            scene["node_peek_show"] = value


# ---------------------------------------------------------------------------
# Node geometry helpers
# ---------------------------------------------------------------------------

def _absolute_location(node):
    """Node location accumulated through parent frames (view space)."""
    x, y = node.location.x, node.location.y
    p = node.parent
    while p is not None:
        x += p.location.x
        y += p.location.y
        p = p.parent
    return x, y


def _previewable(node):
    """Type-level eligibility, independent of the display mode."""
    if node.type in {'FRAME', 'REROUTE', 'GROUP_INPUT', 'GROUP_OUTPUT'}:
        return False
    if node.type in {'OUTPUT_MATERIAL', 'OUTPUT_WORLD', 'OUTPUT_LIGHT'}:
        return False
    if not node.outputs:
        return False
    if node.hide:
        # previews on collapsed nodes look odd; skip for now
        return False
    return True


def _should_preview(tree, node, mode, pinned=()):
    """``pinned`` is the set of node NAMES pinned for the material/group path
    currently being drawn (see _pinned_names)."""
    if not _previewable(node):
        return False
    if mode == 'ALL':
        return True
    if mode == 'HOVER':
        return node.name in pinned
    # SELECTED: what the user is working on right now, plus explicit pins.
    # Pinning matters because clicking a slider inside another node steals the
    # selection, which would otherwise hide the preview you are watching.
    return node.select or node.name in pinned


def _pinned_names(material_name, path):
    """Node names pinned in this material at this group-instance path."""
    want = tuple(path)
    return {name for (mat, p, name) in _pinned_nodes
            if mat == material_name and p == want}


def _preview_scale_key(material_name, path, node_name):
    """Stable runtime key for one preview in one material/group instance."""
    return material_name, tuple(path), node_name


def _preview_bounds(x0, x1, y0, pad, scale):
    """Return a square preview rect, centered horizontally above its node."""
    base_width = x1 - x0
    width = base_width * scale
    center = (x0 + x1) * 0.5
    left = center - width * 0.5
    bottom = y0 + pad
    return left, bottom, left + width, bottom + width


def _node_at_cursor(tree, v2d, x, y, ui_scale):
    """Find the top eligible node under a region-pixel cursor. Frames are
    backgrounds, and selected nodes are drawn above unselected ones."""
    nodes = list(tree.nodes)
    active = tree.nodes.active
    draw_order = sorted(reversed(nodes), key=lambda n: (
        n == active, bool(n.select)), reverse=True)
    for node in draw_order:
        if node.type in {'FRAME', 'REROUTE'}:
            continue
        width, height = node.dimensions.x, node.dimensions.y
        if width <= 0 or height <= 0:
            continue  # freshly created nodes may not have been laid out yet
        factor = width / node.width if node.width > 0 else ui_scale
        loc_x, loc_y = _absolute_location(node)
        left, top = v2d.view_to_region(loc_x * factor, loc_y * factor,
                                       clip=False)
        right, bottom = v2d.view_to_region(loc_x * factor + width,
                                          loc_y * factor - height, clip=False)
        if left <= x <= right and bottom <= y <= top:
            return node if _previewable(node) else None
    return None


def _cursor_preview_bounds(x, y, region_width, region_height, size, gap):
    """Place the square near the cursor and flip/clamp at region edges."""
    size = max(0, min(size, region_width, region_height))
    left = x + gap if x + gap + size <= region_width else x - gap - size
    bottom = y + gap if y + gap + size <= region_height else y - gap - size
    left = max(0, min(left, region_width - size))
    bottom = max(0, min(bottom, region_height - size))
    return left, bottom, left + size, bottom + size


def _selected_preview_nodes(context):
    space = getattr(context, "space_data", None)
    if (space is None or space.type != 'NODE_EDITOR'
            or space.tree_type != 'ShaderNodeTree'
            or space.edit_tree is None):
        return []
    tree = space.edit_tree
    return [node for node in tree.nodes
            if node.select and _previewable(node)]


def _context_scale_key(context, node):
    space = getattr(context, "space_data", None)
    material = getattr(space, "id", None)
    if not isinstance(material, bpy.types.Material):
        return None
    return _preview_scale_key(
        material.name_full, _path_names(space), node.name)


def _selected_preview_scale(context):
    nodes = _selected_preview_nodes(context)
    if not nodes:
        return 100.0
    active = context.space_data.edit_tree.nodes.active
    node = active if active in nodes else nodes[0]
    key = _context_scale_key(context, node)
    scale = _preview_scale_by_key.get(key, 1.0) if key else 1.0
    return scale * 100.0


def _set_selected_preview_scale(context, value):
    scale = max(_PREVIEW_SCALE_MIN,
                min(_PREVIEW_SCALE_MAX, float(value) / 100.0))
    for node in _selected_preview_nodes(context):
        key = _context_scale_key(context, node)
        if key is None:
            continue
        if abs(scale - 1.0) < 1.0e-6:
            _preview_scale_by_key.pop(key, None)
        else:
            _preview_scale_by_key[key] = scale


def _selected_preview_scale_get(_window_manager):
    return _selected_preview_scale(bpy.context)


def _selected_preview_scale_set(_window_manager, value):
    _set_selected_preview_scale(bpy.context, value)
    _tag_redraw_node_editors()


def _reset_selected_preview_scales(context):
    for node in _selected_preview_nodes(context):
        key = _context_scale_key(context, node)
        if key is not None:
            _preview_scale_by_key.pop(key, None)


# ---------------------------------------------------------------------------
# Transient hover session (one editor/region, never changes node selection)
# ---------------------------------------------------------------------------

def _hover_editor_key(window, area, region, space):
    if not all((window, area, region, space, space.edit_tree)):
        return None
    return (window.as_pointer(), area.as_pointer(), region.as_pointer(),
            space.as_pointer(), space.edit_tree.as_pointer(),
            getattr(space.id, "name_full", None), tuple(_path_names(space)))


def _hover_context_key(context):
    space = context.space_data
    region = context.region
    if (space is None or space.type != 'NODE_EDITOR' or
            space.tree_type != 'ShaderNodeTree' or region is None or
            region.type != 'WINDOW'):
        return None
    if not isinstance(space.id, bpy.types.Material) or space.id.node_tree is None:
        return None
    overlay = getattr(space, "overlay", None)
    if (overlay is not None and not getattr(overlay, "show_overlays", True)):
        return None
    if not getattr(context.scene, "node_peek_show", True):
        return None
    return _hover_editor_key(context.window, context.area, region, space)


def _end_hover(token=None):
    global _hover_session
    if _hover_session is not None and (token is None or
            _hover_session["token"] is token):
        _hover_session = None
        _tag_redraw_node_editors()


def _hover_expired(session):
    return time.monotonic() >= session.get("key_deadline", float('inf'))


def _hovered_node(context):
    session = _hover_session
    if (session is None or _hover_expired(session) or
            _hover_context_key(context) != session["editor"]):
        return None
    # Re-check after every redraw while held; zooming/panning can change the
    # node below an unmoving cursor. This only touches runtime state.
    return _update_hover_target(context, *session["cursor"])


def _update_hover_target(context, x, y):
    global _dirty, _last_edit_time
    node = _node_at_cursor(context.space_data.edit_tree, context.region.view2d,
                           x, y, context.preferences.system.ui_scale)
    name = node.name if node is not None else None
    if name != _hover_session["node"]:
        _dirty = True
        _last_edit_time = time.time()
    _hover_session["node"] = name
    _hover_session["cursor"] = (x, y)
    return name


def _enabled_shader_views(context):
    """Enumerate visible, enabled material editor regions across all windows.

    Don't inspect inactive Space instances retained by Blender after switching
    an area's editor type. References are short-lived within one UI/timer call.
    """
    wm = getattr(context, "window_manager", None)
    if wm is None:
        wm = getattr(bpy.context, "window_manager", None)
    for window in getattr(wm, "windows", ()):
        try:
            if not _previews_enabled(window):
                continue
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type != 'NODE_EDITOR':
                    continue
                space = area.spaces.active
                if (space is None or space.type != 'NODE_EDITOR'
                        or space.tree_type != 'ShaderNodeTree'
                        or not isinstance(space.id, bpy.types.Material)
                        or space.id.node_tree is None or space.edit_tree is None
                        or not getattr(getattr(space, "overlay", None),
                                       "show_overlays", True)):
                    continue
                for region in area.regions:
                    if region.type == 'WINDOW':
                        yield window, area, region, space
                        break
        except ReferenceError:
            continue  # window/area was just closed or replaced


def _resolve_hover_view(views):
    """Find the exact live hover editor; never validate against timer window."""
    session = _hover_session
    if session is not None:
        if _hover_expired(session):
            _end_hover(session["token"])
            return None
        key = session.get("editor")
        for view in views:
            if _hover_editor_key(*view) == key:
                return view
        _end_hover(session["token"])
    return None


def _select_render_view(context):
    """Choose one eligible view for the shared worker.

    Prefer a held hover session regardless of which window owns the timer
    context. Next prefer a concrete calling editor, if any, then the first
    visible editor showing its window's active material (then any visible
    enabled editor). Hover mode prioritizes views with pins when idle.
    """
    views = list(_enabled_shader_views(context))
    mode = _prefs().display_mode if views else None
    if _hover_session is not None:
        if mode == 'HOVER':
            hover = _resolve_hover_view(views)
            if hover is not None:
                return hover
        else:
            _end_hover()
    if not views:
        return None
    window = getattr(context, "window", None)
    area = getattr(context, "area", None)
    current = next((view for view in views
                    if view[0] == window and view[1] == area), None)
    if mode == 'HOVER':
        pinned_views = [view for view in views
                        if _pinned_names(view[3].id.name_full,
                                         _path_names(view[3]))]
        if current in pinned_views:
            return current
        if pinned_views:
            return pinned_views[0]
    if current is not None:
        return current
    # A pinned editor may show a different material than the active object.
    # Do not let its ordering in the screen starve the normal active editor.
    for view in views:
        try:
            window = view[0]
            layer = getattr(window, "view_layer", None)
            if layer is not None:
                obj = getattr(layer.objects, "active", None)
            elif window == getattr(context, "window", None):
                obj = getattr(context, "active_object", None)
            else:
                continue
            if obj is not None and getattr(obj, "active_material", None) == view[3].id:
                return view
        except ReferenceError:
            continue
    return views[0]


def _hover_view(mat):
    view = _resolve_hover_view(list(_enabled_shader_views(bpy.context)))
    # An unrelated caller's material is not evidence that the actual hover
    # editor disappeared (e.g. another Blender window).
    return view[3] if view is not None and view[3].id == mat else None


def _hover_request_selection(mat, preferred_space=None):
    """Return current view, group path, and exact preview keys in Hover mode.

    None means a regular full-tree request; an empty tuple means do no work.
    """
    if preferred_space is None:
        space, path = _find_shader_editor(mat)
    else:
        space, path = preferred_space, _path_names(preferred_space)
    if _prefs().display_mode != 'HOVER':
        return space, path, None
    if mat is None:
        return space, path, ()
    hovered_space = _hover_view(mat) if _hover_session is not None else None
    if hovered_space is not None:
        space = hovered_space
        path = _path_names(space)
    if space is None or not getattr(getattr(space, "overlay", None),
                                    "show_overlays", True):
        return space, path, ()
    nodes = space.edit_tree.nodes
    names = _pinned_names(mat.name_full, path)
    if hovered_space is not None and _hover_session["node"] is not None:
        names.add(_hover_session["node"])
    prefix = PATH_SEP.join(path) + PATH_SEP if path else ""
    return space, path, tuple(sorted(prefix + name for name in names
                                     if nodes.get(name) is not None and
                                     _previewable(nodes[name])))


# ---------------------------------------------------------------------------
# GPU drawing
# ---------------------------------------------------------------------------

def _draw_callback():
    context = bpy.context
    space = context.space_data
    if not space or space.type != 'NODE_EDITOR':
        return
    if space.tree_type != 'ShaderNodeTree':
        return

    # Previews ARE an overlay: the editor's Overlays button must switch them
    # off, like every other overlay. This is per-space, so a second editor with
    # overlays enabled keeps drawing them.
    overlay = getattr(space, "overlay", None)
    if overlay is not None and not getattr(overlay, "show_overlays", True):
        return
    scene = context.scene
    if scene is not None and not getattr(scene, "node_peek_show", True):
        return

    tree = space.edit_tree
    if tree is None:
        return
    mode = _prefs().display_mode
    hovered = _hovered_node(context) if mode == 'HOVER' else None
    if not _node_pngpath:
        return

    # The previews belong to ONE material. Don't draw them on another material
    # (pinned editors, other windows). Node groups ARE drawn: the key prefix
    # below namespaces them so same-named nodes don't pick up wrong thumbnails.
    id_ = space.id
    if not isinstance(id_, bpy.types.Material):
        return
    if _textures_material and id_.name != _textures_material:
        return

    # previews are keyed by the group-instance path they were rendered for,
    # so nodes inside a group don't collide with same-named top-level nodes
    names = _path_names(space)
    key_prefix = (PATH_SEP.join(names) + PATH_SEP) if names else ""
    material_name = id_.name_full
    # Scoped thumbnails belong only to this material/group. During a possible
    # graph edit, keep same-scope pinned thumbnails at the node while hiding
    # the stale cursor preview until fingerprint validation.
    if mode == 'HOVER':
        if (_hover_cache_scope is None or
                _hover_cache_scope[:2] != (id_.name_full, tuple(names))):
            return
        if not _hover_cache_ready:
            hovered = None

    region = context.region
    v2d = region.view2d

    # gpu.texture.from_image() exposes image colors in scene-linear space.
    # POST_PIXEL targets use Rec.709 sRGB, so the plain IMAGE shader would
    # display those values as if they were already sRGB and make previews
    # visibly too dark.
    shader, is_custom = _get_image_shader()
    if shader is None:
        return
    previous_blend = gpu.state.blend_get()
    gpu.state.blend_set('ALPHA')
    try:
        pad = 4  # pixels between node top and preview
        pinned = _pinned_names(material_name, names) if mode != 'ALL' else ()

        # Node locations are stored in unscaled "node units"; the editor draws them
        # multiplied by the UI scale factor (DPI). We must apply the same factor
        # before converting to region pixels, or previews drift with distance from
        # the origin (very visible on Retina/HiDPI screens).
        ui_scale = bpy.context.preferences.system.ui_scale

        # Draw the cursor preview last so a pinned thumbnail cannot cover it.
        hovered_node = tree.nodes.get(hovered) if hovered is not None else None
        nodes = tree.nodes
        if hovered_node is not None:
            nodes = [node for node in nodes if node != hovered_node] + [hovered_node]
        for node in nodes:
            is_hovered = node.name == hovered and _previewable(node)
            if not is_hovered and not _should_preview(tree, node, mode, pinned):
                continue
            tex = _tex_by_path.get(_node_pngpath.get(key_prefix + node.name))
            if tex is None:
                continue

            scale_key = _preview_scale_key(material_name, names, node.name)
            preview_scale = _preview_scale_by_key.get(scale_key, 1.0)
            if is_hovered:
                # Keep cursor previews legible regardless of node zoom, while
                # respecting custom per-node preview sizes and viewport edges.
                x, y = _hover_session["cursor"]
                left, bottom, right, top = _cursor_preview_bounds(
                    x, y, region.width, region.height,
                    _prefs().resolution * ui_scale * preview_scale, 16 * ui_scale)
            else:
                # self-calibrate the scale from the node itself when possible;
                # this is exact and independent of the DPI preference reading.
                factor = ui_scale
                if node.width > 0 and node.dimensions.x > 0:
                    factor = node.dimensions.x / node.width

                loc_x, loc_y = _absolute_location(node)
                # top-left corner of the node in region pixels
                x0, y0 = v2d.view_to_region(loc_x * factor, loc_y * factor, clip=False)
                x1, _ = v2d.view_to_region((loc_x + node.width) * factor,
                                           loc_y * factor, clip=False)
                if x1 - x0 < 8:  # too zoomed out to bother
                    continue
                left, bottom, right, top = _preview_bounds(
                    x0, x1, y0, pad, preview_scale)

            # TRI_STRIP (not TRI_FAN) — TRI_FAN is unsupported on the Metal backend
            # used on macOS, which would make previews silently not draw.
            batch = batch_for_shader(
                shader, 'TRI_STRIP',
                {
                    "pos": ((left, bottom), (right, bottom),
                            (left, top), (right, top)),
                    "texCoord": ((0, 0), (1, 0), (0, 1), (1, 1)),
                },
            )
            shader.bind()
            if is_custom:
                # custom shader needs the viewport in pixels to map to NDC; the
                # builtin IMAGE_SCENE_LINEAR_TO_REC709_SRGB does this internally
                shader.uniform_float("viewport_size",
                                     (float(region.width), float(region.height)))
            shader.uniform_sampler("image", tex)
            batch.draw(shader)
    finally:
        gpu.state.blend_set(previous_blend)


def _tag_redraw_node_editors():
    wm = bpy.context.window_manager
    if wm is None:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == 'NODE_EDITOR':
                area.tag_redraw()


# ---------------------------------------------------------------------------
# Material fingerprint (main-process side)
#
# A cheap hash of the node tree used to SKIP dispatching when a depsgraph
# event didn't actually change anything previews depend on (e.g. selecting a
# node). Kept intentionally aligned with the worker's node hashing — see
# _HASH_SKIP_PROPS in worker.py.
# ---------------------------------------------------------------------------

_FP_SKIP_PROPS = {"rna_type", "name", "label", "location", "width",
                  "height", "width_hidden", "select", "show_options",
                  "show_preview", "show_texture", "dimensions",
                  "internal_links", "hide", "color", "use_custom_color"}


def _socket_value(sock):
    try:
        v = sock.default_value
        if hasattr(v, "__len__"):
            return tuple(round(float(x), 5) for x in v)
        if isinstance(v, float):
            return round(v, 5)
        return v
    except Exception:
        return None


def _material_fingerprint(mat):
    h = hashlib.md5()

    def add(s):
        h.update(s.encode("utf-8", "replace"))
        h.update(b"|")

    seen = set()

    def walk(tree):
        if tree is None or tree.name_full in seen:
            return
        seen.add(tree.name_full)
        for node in tree.nodes:
            add(node.name)  # node names key the response, renames must re-send
            add(node.bl_idname)
            add(str(node.mute))
            for prop in node.bl_rna.properties:
                pid = prop.identifier
                if pid in _FP_SKIP_PROPS:
                    continue
                if prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'ENUM', 'STRING'} \
                        and not prop.is_readonly:
                    try:
                        val = getattr(node, pid)
                        if getattr(prop, "is_array", False):
                            val = tuple(val)
                        add(f"{pid}={val}")
                    except Exception:
                        pass
            ramp = getattr(node, "color_ramp", None)
            if ramp is not None:
                add(f"{ramp.color_mode}:{ramp.interpolation}")
                for e in ramp.elements:
                    add(f"{e.position:.5f}{tuple(e.color)}")
            mapping = getattr(node, "mapping", None)
            if mapping is not None and hasattr(mapping, "curves"):
                for curve in mapping.curves:
                    for pt in curve.points:
                        add(f"{tuple(pt.location)}{pt.handle_type}")
            image = getattr(node, "image", None)
            if image is not None:
                add(f"{image.name}:{image.source}:{image.filepath}")
            for inp in node.inputs:
                if not inp.is_linked:
                    add(repr(_socket_value(inp)))
            subtree = getattr(node, "node_tree", None)
            if subtree is not None:
                walk(subtree)
        for link in tree.links:
            try:
                add(f"{link.from_node.name}.{link.from_socket.identifier}"
                    f">{link.to_node.name}.{link.to_socket.identifier}"
                    f":{link.is_muted}")
            except Exception:
                pass

    add(mat.name)
    walk(mat.node_tree)
    return h.hexdigest()


def _custom_node_types(mat):
    """bl_idnames of add-on-defined group nodes (ShaderNodeCustomGroup
    subclasses) anywhere in the material, nested groups included. The worker
    runs --factory-startup, so it registers stub types for these — otherwise
    they load as NodeUndefined and everything downstream renders flat."""
    found = set()
    seen = set()

    def walk(tree):
        if tree is None or tree.name_full in seen:
            return
        seen.add(tree.name_full)
        for node in tree.nodes:
            subtree = getattr(node, "node_tree", None)
            if subtree is not None:
                if node.bl_idname != 'ShaderNodeGroup':
                    found.add(node.bl_idname)
                walk(subtree)

    walk(mat.node_tree)
    return sorted(found)


# ---------------------------------------------------------------------------
# Background rendering
# ---------------------------------------------------------------------------

def _active_material(context):
    obj = context.active_object
    if obj is None:
        return None
    mat = obj.active_material
    if mat is None or mat.node_tree is None:
        return None
    return mat


def _path_names(space):
    """The stack of group-node names you have navigated into, from the material
    tree inward. Empty at the top level. Each level resolves the (first) group
    node in the parent tree whose node_tree is the child — so a group instanced
    many times resolves to a single representative instance."""
    path = getattr(space, "path", None)
    if not path or len(path) <= 1:
        return []
    names = []
    for i in range(1, len(path)):
        parent = path[i - 1].node_tree
        child = path[i].node_tree
        if parent is None or child is None:
            break
        gn = next((n for n in parent.nodes
                   if getattr(n, "node_tree", None) == child), None)
        if gn is None:
            break
        names.append(gn.name)
    return names


def _find_shader_editor(mat):
    """Find a visible enabled editor for this material, for direct callers."""
    if mat is not None:
        for _, _, _, space in _enabled_shader_views(bpy.context):
            if space.id == mat:
                return space, _path_names(space)
    return None, []


def _is_worker_alive():
    proc = _worker.get("proc")
    return proc is not None and proc.poll() is None


def _prune_cache(cache_dir):
    """Startup hygiene: drop leftover temp renders and very old thumbnails."""
    now = time.time()
    try:
        entries = os.listdir(cache_dir)
    except OSError:
        return
    for fn in entries:
        path = os.path.join(cache_dir, fn)
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            continue
        stale_tmp = (fn.endswith(".tmp.png") or fn.endswith(".linear.exr")) \
            and age > 3600
        expired = fn.endswith(".png") and not fn.endswith(".tmp.png") \
            and age > 14 * 86400
        if stale_tmp or expired:
            try:
                os.remove(path)
            except OSError:
                pass


def _reap_retired_workers():
    """Retry a timed-out termination without waiting on the UI thread."""
    for proc in _retired_workers[:]:
        try:
            if proc.poll() is None:
                proc.kill()
            if proc.poll() is not None:
                _retired_workers.remove(proc)
        except OSError:
            # Keep the handle if still running, try again on the next timer.
            if proc.poll() is not None:
                _retired_workers.remove(proc)


def _ensure_worker():
    """Start the persistent background Blender once; reuse it thereafter."""
    global _pending_seq, _consumed_seq, _dirty, _last_edit_time

    _reap_retired_workers()
    if _retired_workers:
        _dirty = True
        _last_edit_time = 0.0
        return False  # never spawn another worker while termination is pending
    if _is_worker_alive():
        return True

    job_dir = _worker.get("job_dir") or tempfile.mkdtemp(prefix="node_peek_job_")
    cache_dir = _worker.get("cache_dir") or os.path.join(
        tempfile.gettempdir(), "node_peek_cache")
    os.makedirs(cache_dir, exist_ok=True)
    _prune_cache(cache_dir)
    # start clean so a stale response isn't mistaken for a fresh one
    try:
        os.remove(os.path.join(job_dir, "response.json"))
    except OSError:
        pass

    log_path = os.path.join(job_dir, "worker.log")
    args = [
        bpy.app.binary_path,
        "--background",
        "--factory-startup",
        # Explicitly keep imported file drivers/startup scripts from executing.
        "--disable-autoexec",
        "--python", WORKER_SCRIPT,
        "--",
        "--job", job_dir,
        "--cache", cache_dir,
        "--log", log_path,
    ]
    try:
        # requests go through stdin (the worker blocks on readline: zero idle
        # wake-ups, and it exits on EOF if we crash). stdout to DEVNULL:
        # Blender spams render progress; the worker logs to log_path instead.
        proc = subprocess.Popen(args, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print("[Node Peek] failed to launch worker:", exc)
        return False

    _worker.update({"proc": proc, "job_dir": job_dir, "cache_dir": cache_dir})
    _pending_seq = -1
    _consumed_seq = -1
    print("[Node Peek] worker started, log:", log_path)
    return True


def _request_render(context, view=None):
    """Write the active material to a small lib and ask the worker to render.
    Cheap: only the material datablock is serialised, not the whole scene."""
    global _req_seq, _pending_seq, _last_material, _force_next, \
        _last_fingerprint, _progress_time, _last_path, _last_hover_targets, \
        _last_response_snapshot, _hover_cache_scope, _hover_cache_ready, \
        _pending_hover_scope, _pending_hover_targets, _serialized_material_key

    # Timer requests are targeted to a concrete visible editor, not the
    # active object in the timer's (possibly unrelated) first window.
    preferred_space = None
    if view is not None:
        window, _, _, preferred_space = view
        if not _previews_enabled(window):
            return False
        mat = preferred_space.id
    else:
        # Direct callers (including headless tests) still use their context.
        if not _previews_enabled(context):
            return False
        mat = _active_material(context)
    if mat is None:
        return False

    # The exact group's path matters when several windows show the same tree.
    space, path, targets = _hover_request_selection(mat, preferred_space)
    if targets == ():
        return False  # Hover idle: no jobs, no worker wake-ups
    if _pending_seq != _consumed_seq:
        return False  # never rewrite the material library during an in-flight job
    prefs = _prefs()
    material_fp = _material_fingerprint(mat)
    fp = (material_fp + f"|r{prefs.resolution}|e{prefs.engine}"
          + f"|n{int(prefs.normalize_data_previews)}"
          + "|p" + PATH_SEP.join(path))
    scope = None
    desired = targets
    if targets is not None:
        scope = (mat.name_full, tuple(path), fp)
        if _hover_cache_scope != scope or _force_next:
            _drop_all_previews(remove_datablocks=True)
            _hover_cache_scope = scope
        was_ready = _hover_cache_ready
        _hover_cache_ready = True
        if not was_ready:
            _tag_redraw_node_editors()
        # A completed empty/unrenderable result is an attempt too. Do not
        # render again until the graph changes or the user explicitly refreshes.
        targets = tuple(key for key in targets if key not in _hover_attempted)
        if not targets:
            _last_material, _last_fingerprint, _last_path = mat.name, fp, path
            _last_hover_targets = desired
            return True
    elif not _force_next and fp == _last_fingerprint and _last_hover_targets is None:
        # depsgraph fired but nothing preview-relevant changed (e.g. node
        # selection): skip the lib write and the worker wake-up entirely
        return True

    if not _ensure_worker():
        return False

    job_dir = _worker["job_dir"]
    lib_path = os.path.join(job_dir, "material.blend")
    # The binary library represents the graph, not the current hover target
    # or group view. Reuse it for a new target in the same graph revision.
    lib_key = (mat.name_full, material_fp, lib_path)
    try:
        if (scope is None or _force_next or _serialized_material_key != lib_key
                or not os.path.isfile(lib_path)):
            # ABSOLUTE path remap keeps relative image paths resolvable.
            bpy.data.libraries.write(lib_path, {mat}, path_remap='ABSOLUTE',
                                     fake_user=True, compress=False)
            _serialized_material_key = lib_key
    except Exception as exc:  # noqa: BLE001
        _serialized_material_key = None
        print("[Node Peek] libraries.write failed:", exc)
        return False
    if scope is None:
        # A full-tree response replaces the resident scoped mapping.
        _hover_cache_scope = None
        _hover_cache_ready = False
        _hover_attempted.clear()

    # nodes the user is working on (in the tree they're viewing) render first
    priority = []
    view_tree = space.edit_tree if space is not None else mat.node_tree
    active = view_tree.nodes.active if view_tree else None
    if targets is not None and _hover_session is not None:
        hovered = _hover_session["node"]
        if hovered is not None:
            priority.append(hovered)
    if active is not None and active.name not in priority:
        priority.append(active.name)
    if view_tree:
        for n in view_tree.nodes:
            if len(priority) >= 8:
                break
            if n.select and n.name not in priority:
                priority.append(n.name)

    _req_seq += 1
    request = {
        "seq": _req_seq,
        "job": job_dir,
        "lib": lib_path,
        "material": mat.name,
        "res": prefs.resolution,
        "engine": prefs.engine,
        "normalize_data_previews": prefs.normalize_data_previews,
        "force": _force_next,
        "priority": priority,
        "path": path,
        "custom_types": _custom_node_types(mat),
    }
    if targets is not None:
        request["targets"] = targets
    proc = _worker["proc"]
    try:
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
    except Exception as exc:  # noqa: BLE001
        # broken pipe: the worker died between the alive check and the write.
        # Terminate it so the watchdog path relaunches cleanly.
        print("[Node Peek] could not send request:", exc)
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        return False

    _pending_seq = _req_seq
    _force_next = False
    _last_material = mat.name
    _last_fingerprint = fp
    _last_path = path
    _last_hover_targets = desired
    _pending_hover_scope = scope
    _pending_hover_targets = targets if scope is not None else ()
    _pending_hover_corrupt.clear()
    _last_response_snapshot = None
    _progress_time = time.time()
    return True


def _stop_worker(graceful=True):
    proc = _worker.get("proc")
    if graceful and _is_worker_alive():
        # stop request + EOF: readline returns immediately, worker exits
        try:
            proc.stdin.write(json.dumps({"stop": True}) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        deadline = time.time() + 0.5
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.05)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=0.25)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass
    if proc is not None:
        # EOF also gives a live worker a way to exit after its current job.
        try:
            proc.stdin.close()
        except (AttributeError, OSError, ValueError):
            pass
        if proc.poll() is None:
            _retired_workers.append(proc)
    _worker["proc"] = None


def _suspend_rendering():
    """Cancel any old job and make the next enable request a fresh render."""
    global _dirty, _last_edit_time, _pending_seq, _consumed_seq, _reload_seq, \
        _last_fingerprint, _last_material, _last_path, _textures_material, \
        _force_next, _worker_failures, _last_hover_targets, _last_response_snapshot, \
        _hover_cache_scope, _hover_cache_ready, _pending_hover_scope, \
        _pending_hover_targets, _serialized_material_key
    _end_hover()
    _last_hover_targets = None
    _hover_cache_scope = _pending_hover_scope = _serialized_material_key = None
    _hover_cache_ready = False
    _pending_hover_targets = ()
    _pending_hover_corrupt.clear()
    _hover_attempted.clear()
    _last_response_snapshot = None
    # A busy worker cannot consume its stop message until its render ends.
    # Skip the graceful dwell for this UI toggle and use bounded termination.
    _stop_worker(graceful=False)
    # Do not keep a previous worker's response in circulation. Use a new job
    # directory if we re-enable; a late response from a terminated process
    # cannot be mistaken for a request from the new session.
    job_dir = _worker.get("job_dir")
    if job_dir:
        shutil.rmtree(job_dir, ignore_errors=True)
        _worker["job_dir"] = None
    _pending_seq = _consumed_seq = _reload_seq = -1
    _reloaded.clear()
    _last_fingerprint = _last_material = _last_path = _textures_material = None
    _force_next = _dirty = False
    _last_edit_time = 0.0
    _worker_failures = 0
    # Keep resident shared GPU textures for the next cache hit, but don't
    # display stale thumbnails immediately upon re-enabling.
    _node_pngpath.clear()


def _drop_all_previews(remove_datablocks):
    """Forget every texture. With remove_datablocks=False the Image datablock
    references are simply dropped (used after file load, when they are dead)."""
    global _hover_cache_scope, _hover_cache_ready, _last_hover_targets
    _hover_cache_scope = None
    _hover_cache_ready = False
    _last_hover_targets = None
    _hover_attempted.clear()
    if remove_datablocks:
        for img in _img_by_path.values():
            if img is None:
                continue
            try:
                bpy.data.images.remove(img)
            except Exception:  # noqa: BLE001
                pass
    _tex_by_path.clear()
    _img_by_path.clear()
    _node_pngpath.clear()


def _collect_results():
    """Read response.json and load any new pngs into GPU textures.

    The worker STREAMS: it rewrites the response after every render with the
    full node->png mapping, the list of pngs freshly rendered this job, and a
    ``done`` flag. Partial responses are applied as they come (the edited node
    pops in immediately); the request is only marked consumed on ``done``."""
    global _consumed_seq, _textures_material, _worker_failures, \
        _dirty, _last_edit_time, _last_fingerprint, _reload_seq, _progress_time, \
        _last_response_snapshot, _pending_hover_scope, _pending_hover_targets

    # No active request: worker may still be finishing a discarded job. Do
    # not re-read or delete its response. A new accepted request replaces it.
    if _pending_seq == _consumed_seq:
        return

    job_dir = _worker.get("job_dir")
    cache_dir = _worker.get("cache_dir")
    if not job_dir or not cache_dir:
        return
    resp_path = os.path.join(job_dir, "response.json")
    if not os.path.exists(resp_path):
        return
    try:
        with open(resp_path) as fh:
            resp = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return

    seq = resp.get("seq", -1)
    # Only the single outstanding request can update textures or timeouts.
    # A previous file's worker response may be arriving after several loads.
    # Do NOT unlink mismatching responses: the worker can atomically replace
    # response.json with the current reply between our read and an unlink.
    if seq != _pending_seq or seq == _consumed_seq:
        return
    if resp == _last_response_snapshot:
        return  # polling an unchanged partial response is not progress
    _last_response_snapshot = resp
    _progress_time = time.time()
    done = bool(resp.get("done", True))

    if _reload_seq != seq:  # new job: reset the per-job reload bookkeeping
        _reload_seq = seq
        _reloaded.clear()

    previews = resp.get("previews", {})
    fresh = set(resp.get("fresh", ()))

    scoped = _pending_hover_scope is not None
    merge_scope = scoped and _pending_hover_scope == _hover_cache_scope
    if scoped and not merge_scope:
        # Clear/disable or mode switch invalidated this scoped job. A late
        # response must not repopulate its previous material revision.
        if done:
            _consumed_seq = seq
            _pending_hover_scope = None
            _pending_hover_targets = ()
            _pending_hover_corrupt.clear()
        return

    # Retain previously rendered nodes from this exact scope when a new
    # subset streams in. Never keep results from a different graph/path.
    new_map = ({key: path for key, path in _node_pngpath.items()
                if key not in _pending_hover_targets and path in _tex_by_path}
               if merge_scope else {})
    new_tex = {path: _tex_by_path[path] for path in new_map.values()}
    new_img = {path: _img_by_path.get(path) for path in new_map.values()}
    changed = False
    corrupt = False
    # keys are node names at top level, or "<group path>\x00<node name>" inside
    # a group; they are opaque strings here — only the draw callback decodes them
    for key, png_name in previews.items():
        if merge_scope and key not in _pending_hover_targets:
            continue
        png_path = os.path.join(cache_dir, png_name)
        # freshly (re)rendered this job -> must be (re)loaded from disk once,
        # even if we already had a texture for that same path (force refresh)
        needs_reload = png_name in fresh and png_name not in _reloaded
        if not needs_reload and png_path in new_tex:
            new_map[key] = png_path  # shared thumbnail (same hash)
            continue
        if not needs_reload and png_path in _tex_by_path:
            new_map[key] = png_path
            new_tex[png_path] = _tex_by_path[png_path]
            new_img[png_path] = _img_by_path.get(png_path)
            continue
        if not os.path.exists(png_path):
            # not rendered yet (streaming): keep the previous thumbnail so the
            # node doesn't flicker to blank while its update is in the queue
            # A different material may have a same-named node; that is never
            # a valid fallback for the new material.
            old_path = (_node_pngpath.get(key) if
                        resp.get("material") == _textures_material else None)
            if old_path and old_path in _tex_by_path:
                new_map[key] = old_path
                new_tex[old_path] = _tex_by_path[old_path]
                new_img[old_path] = _img_by_path.get(old_path)
            continue
        img = None
        try:
            img = bpy.data.images.load(png_path, check_existing=False)
            img.name = "." + png_name  # dot prefix hides it from UI lists
            try:
                img.colorspace_settings.name = 'sRGB'
            except (TypeError, ValueError):
                # custom OCIO config without an 'sRGB' space: keep the default.
                # Must NOT fall through to the corrupt-file path, which would
                # delete + re-render this png in an endless loop.
                pass
            new_tex[png_path] = gpu.texture.from_image(img)
            new_img[png_path] = img
            new_map[key] = png_path
            _reloaded.add(png_name)
            _pending_hover_corrupt.discard(key)
            changed = True
        except Exception as exc:  # noqa: BLE001
            print("[Node Peek] could not load", png_path, exc)
            corrupt = True
            if merge_scope:
                _pending_hover_corrupt.add(key)
            if img is not None:  # loaded but texture creation failed
                try:
                    bpy.data.images.remove(img)
                except Exception:  # noqa: BLE001
                    pass
            # unreadable file would be a permanent cache hit: drop it so the
            # worker re-renders it on the next pass
            try:
                os.remove(png_path)
            except OSError:
                pass

    # free the Image datablocks whose texture was dropped or replaced
    for path, img in _img_by_path.items():
        if img is not None and new_img.get(path) is not img:
            try:
                bpy.data.images.remove(img)
            except Exception:  # noqa: BLE001
                pass

    _tex_by_path.clear()
    _tex_by_path.update(new_tex)
    _img_by_path.clear()
    _img_by_path.update(new_img)
    _node_pngpath.clear()
    _node_pngpath.update(new_map)
    _textures_material = resp.get("material") or _textures_material

    if done:
        if merge_scope:
            _hover_attempted.update(set(_pending_hover_targets) - _pending_hover_corrupt)
            corrupt = corrupt or bool(_pending_hover_corrupt)
        _pending_hover_scope = None
        _pending_hover_targets = ()
        _pending_hover_corrupt.clear()
        _consumed_seq = seq
        _worker_failures = 0
        # consumed: delete the file so idle ticks stop re-parsing it forever
        try:
            os.remove(resp_path)
        except OSError:
            pass

    if corrupt:
        _last_fingerprint = None
        _dirty = True
        _last_edit_time = 0.0
    if changed or done:
        _tag_redraw_node_editors()


# ---------------------------------------------------------------------------
# Timer + handlers (live updates)
# ---------------------------------------------------------------------------

def _poll_timer():
    """Drives the debounced request dispatch and result collection. The worker
    stays alive between calls, so this only shuffles small json files."""
    global _dirty, _last_edit_time, _pending_seq, _worker_failures, \
        _last_fingerprint

    _reap_retired_workers()
    view = _select_render_view(bpy.context)
    if view is None:
        # No worker launch, result collection, render, or watchdog retry
        # when there is no visible enabled material editor in any window.
        if (_worker.get("proc") is not None or _worker.get("job_dir")
                or _pending_seq != _consumed_seq or _dirty or _hover_session is not None):
            _suspend_rendering()
        return 0.3

    # always try to pick up a fresh response
    _collect_results()

    waiting = _pending_seq != _consumed_seq  # a request is still in flight

    # watchdog: recover if the worker died mid-job, OR if a job is stuck with
    # no streamed progress for too long (a genuine render hang — steady
    # progress keeps _progress_time fresh, so slow-but-advancing jobs are safe)
    dead = waiting and not _is_worker_alive()
    stuck = waiting and not dead and (time.time() - _progress_time) > _STUCK_TIMEOUT
    if dead or stuck:
        if stuck:
            print("[Node Peek] job stalled, restarting worker")
            _stop_worker()  # kill the hung process; next dispatch relaunches
        _worker_failures += 1
        _pending_seq = _consumed_seq
        _last_fingerprint = None  # make the retry actually dispatch
        waiting = False
        if _worker_failures < 3:
            if dead:
                print("[Node Peek] worker died, restarting"
                      f" (attempt {_worker_failures})")
            _dirty = True
            _last_edit_time = 0.0
        else:
            print("[Node Peek] worker keeps failing — check worker.log; "
                  "use Refresh Previews to retry")

    # auto-kick when the active material changes (incl. first sight) or when
    # the user steps into / out of a node group (so its interior gets rendered)
    if not _dirty and not waiting:
        mat = view[3].id
        if mat is not None:
            _, path, targets = _hover_request_selection(mat, view[3])
            if targets != () and (mat.name != _last_material or
                    path != _last_path or targets != _last_hover_targets):
                _dirty = True
                _last_edit_time = 0.0

    # debounced dispatch; don't pile requests while one is in flight
    if _dirty and not waiting:
        if _worker_failures >= 3 and not _force_next:
            _dirty = False  # circuit open: only a manual Refresh retries
        elif time.time() - _last_edit_time >= _prefs().debounce:
            _dirty = False
            _request_render(bpy.context, view=view)

    # fast tick while waiting for a render, relaxed tick when idle
    return 0.15 if (_pending_seq != _consumed_seq) else 0.3


@persistent  # without this, Blender clears the handler on File > Open
def _on_depsgraph_update(scene, depsgraph):
    global _dirty, _last_edit_time, _hover_cache_ready
    if scene is None or not getattr(scene, "node_peek_show", True):
        return
    # only care if a material / node tree actually changed; the fingerprint
    # check at dispatch time filters out no-op events (selection etc.)
    for update in depsgraph.updates:
        id_ = update.id
        if isinstance(id_, (bpy.types.Material, bpy.types.ShaderNodeTree)):
            _dirty = True
            _last_edit_time = time.time()
            _hover_cache_ready = False  # revalidate before displaying scoped textures
            return


@persistent
def _on_load_post(_dummy):
    """A new file was loaded: every Image datablock we held is dead, and the
    previews belong to the previous file. Reset; the timer re-kicks naturally."""
    global _last_material, _dirty, _last_fingerprint, _consumed_seq, \
        _textures_material, _reload_seq, _last_path, _last_hover_targets, \
        _last_response_snapshot, _pending_hover_scope, _pending_hover_targets, \
        _serialized_material_key
    _last_response_snapshot = None
    _pending_hover_scope = _serialized_material_key = None
    _pending_hover_targets = ()
    _pending_hover_corrupt.clear()
    _end_hover()
    _drop_all_previews(remove_datablocks=False)  # refs are dangling, don't touch
    _pinned_nodes.clear()
    _preview_scale_by_key.clear()
    _reloaded.clear()
    _reload_seq = -1
    # mark any in-flight request as already consumed: its response belongs to
    # the PREVIOUS file and must be discarded, not applied, when it arrives
    _consumed_seq = _pending_seq
    _last_material = None
    _last_fingerprint = None
    _last_path = None
    _last_hover_targets = None
    _textures_material = None
    _dirty = False
    _reset_preview_visibility()
    if _select_render_view(bpy.context) is None:
        _suspend_rendering()


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

class NODEPEEK_OT_hover_preview(bpy.types.Operator):
    bl_idname = "node.node_peek_hover_preview"
    bl_label = "Peek at Node"
    bl_description = "In Hover mode, hold the shortcut over a shader node"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return (_prefs().display_mode == 'HOVER' and
                _hover_context_key(context) is not None)

    def _update_cursor(self, context, event):
        region = context.region
        x, y = event.mouse_x - region.x, event.mouse_y - region.y
        if not (0 <= x < region.width and 0 <= y < region.height):
            return False
        _update_hover_target(context, x, y)
        context.area.tag_redraw()
        return True

    def invoke(self, context, event):
        global _hover_session
        if event.value != 'PRESS' or getattr(event, 'is_repeat', False):
            return {'CANCELLED'}
        editor = _hover_context_key(context)
        if editor is None:
            return {'CANCELLED'}
        _end_hover()
        self._token = object()
        self._key = event.type
        self._modifiers = tuple(name for name in ('alt', 'shift', 'ctrl', 'oskey')
                                if getattr(event, name, False))
        _hover_session = {"token": self._token, "editor": editor,
                          "node": None, "cursor": (0, 0),
                          "key_deadline": time.monotonic() + _HOVER_KEY_TIMEOUT}
        if not self._update_cursor(context, event):
            _end_hover(self._token)
            return {'CANCELLED'}
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        session = _hover_session
        if (session is None or session["token"] is not self._token or
                _hover_expired(session) or _prefs().display_mode != 'HOVER' or
                _hover_context_key(context) != session["editor"]):
            _end_hover(self._token)
            return {'CANCELLED', 'PASS_THROUGH'}
        released = (event.type == self._key and event.value == 'RELEASE')
        previous_release = (getattr(event, 'type_prev', None) == self._key and
                            getattr(event, 'value_prev', None) == 'RELEASE')
        if (released or previous_release or
                event.type in {'ESC', 'WINDOW_DEACTIVATE'} or
                any(not getattr(event, name, False) for name in self._modifiers)):
            _end_hover(self._token)
            return {'FINISHED'} if released else {'FINISHED', 'PASS_THROUGH'}
        if event.type == self._key:
            # A fresh non-repeated press means the earlier release was lost.
            # Let the keymap invoke a new session instead of perpetuating it.
            if event.value == 'PRESS' and not getattr(event, 'is_repeat', False):
                _end_hover(self._token)
                return {'FINISHED', 'PASS_THROUGH'}
            if event.value == 'PRESS':
                session["key_deadline"] = time.monotonic() + _HOVER_KEY_TIMEOUT
            return {'RUNNING_MODAL'}
        # Another tool (e.g. G transform or MMB pan) can install a blocking
        # modal handler and consume our key-up. Yield before it starts; wheel
        # zoom and ordinary modifier presses remain usable while peeking.
        if event.value == 'PRESS' and event.type not in {
                'LEFT_SHIFT', 'RIGHT_SHIFT', 'LEFT_CTRL', 'RIGHT_CTRL',
                'LEFT_ALT', 'RIGHT_ALT', 'OSKEY', 'WHEELUPMOUSE',
                'WHEELDOWNMOUSE', 'WHEELINMOUSE', 'WHEELOUTMOUSE'}:
            _end_hover(self._token)
            return {'FINISHED', 'PASS_THROUGH'}
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            if not self._update_cursor(context, event):
                _end_hover(self._token)
                return {'CANCELLED', 'PASS_THROUGH'}
        return {'RUNNING_MODAL', 'PASS_THROUGH'}

    def cancel(self, _context):
        _end_hover(getattr(self, '_token', None))


class NODEPEEK_OT_pin_selected(bpy.types.Operator):
    bl_idname = "node.node_peek_pin_selected"
    bl_label = "Pin Preview"
    bl_description = ("Keep the preview visible on the selected nodes even "
                      "after they are deselected")
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return (space and space.type == 'NODE_EDITOR'
                and space.tree_type == 'ShaderNodeTree'
                and space.edit_tree is not None)

    def execute(self, context):
        nodes = _selected_preview_nodes(context)
        if not nodes:
            self.report({'WARNING'}, "No previewable node selected")
            return {'CANCELLED'}
        pinned = unpinned = 0
        for node in nodes:
            key = _context_scale_key(context, node)  # material + path + name
            if key is None:
                continue
            if key in _pinned_nodes:
                _pinned_nodes.discard(key)
                unpinned += 1
            else:
                _pinned_nodes.add(key)
                pinned += 1
        global _dirty, _last_edit_time
        _dirty = True  # ensures textures exist if nothing rendered yet
        _last_edit_time = time.time()
        _tag_redraw_node_editors()
        self.report({'INFO'}, f"Pinned {pinned}, unpinned {unpinned}")
        return {'FINISHED'}


class NODEPEEK_OT_unpin_all(bpy.types.Operator):
    bl_idname = "node.node_peek_unpin_all"
    bl_label = "Unpin All Previews"
    bl_description = "Remove every pinned preview"

    @classmethod
    def poll(cls, _context):
        return bool(_pinned_nodes)

    def execute(self, _context):
        _pinned_nodes.clear()
        _tag_redraw_node_editors()
        return {'FINISHED'}


class NODEPEEK_OT_refresh(bpy.types.Operator):
    bl_idname = "node.node_peek_refresh"
    bl_label = "Refresh Previews"
    bl_description = "Force a re-render of the requested node previews, ignoring the cache"

    def execute(self, context):
        global _force_next, _dirty, _last_edit_time, _worker_failures, _hover_cache_ready
        if not _previews_enabled(context):
            self.report({'WARNING'}, "Enable Node Peek previews first")
            return {'CANCELLED'}
        if _select_render_view(context) is None:
            self.report({'WARNING'}, "No enabled material Shader Editor")
            return {'CANCELLED'}
        _worker_failures = 0  # manual retry resets the circuit breaker
        _force_next = True
        _dirty = True
        _hover_cache_ready = False
        _last_edit_time = 0.0
        if (_prefs().display_mode == 'HOVER' and
                _hover_request_selection(_active_material(context))[2] == ()):
            self.report({'INFO'}, "The next peek will refresh its preview")
        else:
            self.report({'INFO'}, "Re-rendering previews...")
        return {'FINISHED'}


class NODEPEEK_OT_clear(bpy.types.Operator):
    bl_idname = "node.node_peek_clear"
    bl_label = "Clear Previews"
    bl_description = ("Remove all thumbnails and empty the render cache. "
                      "Previews rebuild on the next edit or Refresh")

    def execute(self, context):
        global _last_fingerprint
        _drop_all_previews(remove_datablocks=True)
        cache_dir = _worker.get("cache_dir")
        if cache_dir and os.path.isdir(cache_dir):
            for fn in os.listdir(cache_dir):
                if fn.endswith(".png"):
                    try:
                        os.remove(os.path.join(cache_dir, fn))
                    except OSError:
                        pass
        _last_fingerprint = None  # next edit re-dispatches even if unchanged
        _tag_redraw_node_editors()
        return {'FINISHED'}


class NODEPEEK_OT_reset_selected_sizes(bpy.types.Operator):
    bl_idname = "node.node_peek_reset_selected_sizes"
    bl_label = "Reset Selected Preview Sizes"
    bl_description = "Restore selected nodes to the default preview size"

    @classmethod
    def poll(cls, context):
        return bool(_selected_preview_nodes(context))

    def execute(self, context):
        _reset_selected_preview_scales(context)
        _tag_redraw_node_editors()
        return {'FINISHED'}


class NODEPEEK_OT_reset_all_sizes(bpy.types.Operator):
    bl_idname = "node.node_peek_reset_all_sizes"
    bl_label = "Reset All Preview Sizes"
    bl_description = "Restore every individually resized preview to its default size"

    def execute(self, _context):
        _preview_scale_by_key.clear()
        _tag_redraw_node_editors()
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# UI panel
# ---------------------------------------------------------------------------

class NODEPEEK_PT_panel(bpy.types.Panel):
    bl_label = "Node Peek"
    bl_idname = "NODE_PT_node_peek"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "Node Peek"

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return space and space.tree_type == 'ShaderNodeTree'

    def draw(self, context):
        layout = self.layout
        prefs = _prefs()

        # display controls live in the Overlays popover now; mirrored here so
        # the panel is not a dead end for anyone who looks for them
        disp = layout.column()
        disp.prop(context.scene, "node_peek_show", text="Show Previews")
        sub = disp.column()
        sub.active = context.scene.node_peek_show
        sub.prop(prefs, "display_mode", text="")
        space = context.space_data
        overlay = getattr(space, "overlay", None)
        if overlay is not None and not getattr(overlay, "show_overlays", True):
            layout.label(text="Editor overlays are off", icon='OVERLAY')
        elif prefs.display_mode == 'HOVER':
            layout.label(text="Hold Peek at Node over a node", icon='INFO')
        elif (prefs.display_mode == 'SELECTED'
                and not _selected_preview_nodes(context)
                and not _pinned_nodes):
            layout.label(text="Select a node to preview it", icon='INFO')

        layout.separator()
        layout.prop(prefs, "resolution")
        layout.prop(prefs, "normalize_data_previews")
        size_box = layout.box()
        size_box.label(text="Individual Preview Size")
        selected = _selected_preview_nodes(context)
        if selected:
            row = size_box.row(align=True)
            row.prop(context.window_manager, "node_peek_preview_scale",
                     text="Selected", slider=True)
            row.operator("node.node_peek_reset_selected_sizes",
                         text="", icon='LOOP_BACK')
            if len(selected) > 1:
                size_box.label(
                    text=f"Applies to {len(selected)} selected nodes",
                    icon='INFO')
        else:
            size_box.label(text="Select one or more nodes", icon='INFO')
        reset_row = size_box.row()
        reset_row.enabled = bool(_preview_scale_by_key)
        reset_row.operator("node.node_peek_reset_all_sizes", text="Reset All")
        layout.separator()
        pin_row = layout.row(align=True)
        pin_row.operator("node.node_peek_pin_selected", icon='PINNED')
        pin_row.operator("node.node_peek_unpin_all", text="",
                         icon='UNPINNED')
        if _pinned_nodes:
            layout.label(text=f"{len(_pinned_nodes)} pinned", icon='PINNED')
        refresh_row = layout.row()
        refresh_row.enabled = context.scene.node_peek_show
        refresh_row.operator("node.node_peek_refresh", icon='FILE_REFRESH')
        layout.operator("node.node_peek_clear", icon='TRASH')
        if _worker_failures >= 3:
            layout.label(text="Worker keeps crashing — see worker.log",
                         icon='ERROR')
        elif _pending_seq != _consumed_seq:
            layout.label(text="Rendering...", icon='SORTTIME')


# ---------------------------------------------------------------------------
# Overlays popover
# ---------------------------------------------------------------------------

def _draw_overlay_entry(self, context):
    """Appended to the Shader Editor's Overlays popover (NODE_PT_overlay).

    The parent draw() sets layout.active from overlay.show_overlays, and that
    state is inherited here, so the section greys out with the rest."""
    space = context.space_data
    if space is None or space.tree_type != 'ShaderNodeTree':
        return
    layout = self.layout
    layout.separator()
    col = layout.column()
    col.prop(context.scene, "node_peek_show", text="Node Peek Previews")
    sub = col.column()
    sub.active = context.scene.node_peek_show
    sub.prop(_prefs(), "display_mode", text="")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_classes = (
    NODEPEEK_Preferences,
    NODEPEEK_OT_hover_preview,
    NODEPEEK_OT_pin_selected,
    NODEPEEK_OT_unpin_all,
    NODEPEEK_OT_refresh,
    NODEPEEK_OT_clear,
    NODEPEEK_OT_reset_selected_sizes,
    NODEPEEK_OT_reset_all_sizes,
    NODEPEEK_PT_panel,
)

_keymaps = []


def register():
    global _draw_handle
    for cls in _classes:
        bpy.utils.register_class(cls)

    bpy.types.WindowManager.node_peek_preview_scale = bpy.props.FloatProperty(
        name="Selected Preview Size",
        description="Resize previews for the selected nodes only",
        default=100.0,
        min=_PREVIEW_SCALE_MIN * 100.0,
        max=_PREVIEW_SCALE_MAX * 100.0,
        precision=0,
        subtype='PERCENTAGE',
        options={'SKIP_SAVE'},
        get=_selected_preview_scale_get,
        set=_selected_preview_scale_set,
    )

    bpy.types.Scene.node_peek_show = bpy.props.BoolProperty(
        name="Node Peek Previews",
        description="Enable rendering and draw preview thumbnails in the "
                    "Shader Editor. Also follows the editor's Overlays toggle",
        default=True,
        options={'SKIP_SAVE'},
        get=_get_preview_visibility,
        set=_set_preview_visibility,
        update=_on_preview_visibility_changed,
    )
    _reset_preview_visibility()

    # previews are an overlay, so they belong in the Overlays popover.
    # Guarded: the panel is provided by Blender's own UI scripts.
    if hasattr(bpy.types, "NODE_PT_overlay"):
        bpy.types.NODE_PT_overlay.append(_draw_overlay_entry)

    _draw_handle = bpy.types.SpaceNodeEditor.draw_handler_add(
        _draw_callback, (), 'WINDOW', 'POST_PIXEL')

    if _on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    if _on_save_pre not in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.append(_on_save_pre)

    if not bpy.app.timers.is_registered(_poll_timer):
        bpy.app.timers.register(_poll_timer, first_interval=1.0, persistent=True)

    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name="Node Editor", space_type='NODE_EDITOR')
        kmi = km.keymap_items.new(
            "node.node_peek_pin_selected", 'P', 'PRESS',
            ctrl=True, shift=True)
        _keymaps.append((km, kmi))
        kmi = km.keymap_items.new(
            "node.node_peek_hover_preview", 'P', 'PRESS', alt=True, shift=True)
        _keymaps.append((km, kmi))


def unregister():
    global _draw_handle

    _end_hover()
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()

    if bpy.app.timers.is_registered(_poll_timer):
        bpy.app.timers.unregister(_poll_timer)

    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if _on_save_pre in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(_on_save_pre)

    if hasattr(bpy.types, "NODE_PT_overlay"):
        try:
            bpy.types.NODE_PT_overlay.remove(_draw_overlay_entry)
        except Exception:  # noqa: BLE001  (never appended, or already gone)
            pass

    if _draw_handle is not None:
        bpy.types.SpaceNodeEditor.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    _reset_image_shader()

    _stop_worker()
    _reap_retired_workers()
    job_dir = _worker.get("job_dir")
    if job_dir:
        shutil.rmtree(job_dir, ignore_errors=True)
        _worker["job_dir"] = None
    _drop_all_previews(remove_datablocks=True)
    _preview_scale_by_key.clear()
    _pinned_nodes.clear()

    if hasattr(bpy.types.WindowManager, "node_peek_preview_scale"):
        del bpy.types.WindowManager.node_peek_preview_scale
    if hasattr(bpy.types.Scene, "node_peek_show"):
        del bpy.types.Scene.node_peek_show
    _show_by_scene.clear()

    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
