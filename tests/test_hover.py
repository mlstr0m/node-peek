"""Hover-mode geometry, event lifecycle and on-demand render dispatch.

Uses Blender RNA for a real material and deterministic stand-ins for the UI
region/events; GPU rendering itself still needs an interactive Blender test.
Run: blender -b --factory-startup --python-exit-code 1 --python tests/test_hover.py
"""
import importlib.util
import io
import json
import tempfile
import time
from pathlib import Path
from types import MethodType, SimpleNamespace as NS

import bpy


repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("node_peek_hover_test", repo / "__init__.py")
np = importlib.util.module_from_spec(spec)
spec.loader.exec_module(np)


def check(condition, label):
    if not condition:
        raise AssertionError(label)
    print("PASS", label)


def ptr(**attrs):
    obj = NS(**attrs)
    obj.as_pointer = lambda: id(obj)
    return obj


class Nodes(list):
    active = None

    def get(self, name):
        return next((node for node in self if node.name == name), None)

    def __getitem__(self, value):
        return self.get(value) if isinstance(value, str) else super().__getitem__(value)


def vec(x, y):
    return NS(x=x, y=y)


def node(name, x, y, selected=False, kind='TEX_NOISE', parent=None):
    return NS(name=name, type=kind, hide=False, outputs=[object()],
              select=selected, width=100, dimensions=vec(100, 80),
              location=vec(x, y), parent=parent)


mat = bpy.data.materials.new("HoverTestMaterial")
mat.use_nodes = True
real_bpy = np.bpy
prefs = NS(display_mode='HOVER', resolution=150, engine='CYCLES',
           normalize_data_previews=False, debounce=0.4)
frame = node('Frame', 30, 10, kind='FRAME')
a = node('A', 20, 160, selected=True, parent=frame)
b = node('B', 200, 150)
block = node('Output', 400, 150, kind='OUTPUT_MATERIAL')
tree = ptr(nodes=Nodes([frame, a, b, block]))
tree.nodes.active = a
space = ptr(type='NODE_EDITOR', tree_type='ShaderNodeTree', edit_tree=tree,
            id=mat, path=[], overlay=NS(show_overlays=True))
region = ptr(type='WINDOW', x=100, y=50, width=800, height=600,
             view2d=NS(view_to_region=lambda x, y, clip=False: (x, y)))
redraws = []
area = ptr(type='NODE_EDITOR', spaces=NS(active=space), regions=[region],
           tag_redraw=lambda: redraws.append(True))
scene = NS(node_peek_show=True)
window = ptr(scene=scene, screen=NS(areas=[area]))
wm = NS(windows=[window], modal_handler_add=lambda op: None)
context = NS(space_data=space, region=region, area=area, window=window,
             scene=scene, active_object=NS(active_material=mat),
             preferences=NS(system=NS(ui_scale=1.0)), window_manager=wm)

# Isolate IO; exercise real production dispatch logic and compare JSON.
writes = []
workspace = tempfile.TemporaryDirectory(prefix='node_peek_hover_ui_')
job_dir = Path(workspace.name)
cache_dir = job_dir / 'cache'; cache_dir.mkdir()
def write_lib(path, *args, **kw):
    writes.append(path)
    Path(path).touch()
np.bpy = NS(context=context, types=real_bpy.types,
            data=NS(libraries=NS(write=write_lib),
                    images=NS(load=lambda path, **kw: NS(colorspace_settings=NS()),
                              remove=lambda img: None)))
np.gpu = NS(texture=NS(from_image=lambda img: object()))
np._prefs = lambda: prefs
np._find_shader_editor = lambda mat: (space, np._path_names(space))
fingerprint = NS(value="geometry-hash")
np._material_fingerprint = lambda mat: fingerprint.value
np._custom_node_types = lambda mat: []
np._ensure_worker = lambda: True
np._worker.update(job_dir=str(job_dir), cache_dir=str(cache_dir), proc=NS(stdin=io.StringIO()))


def event(kind='P', value='PRESS', x=60, y=120, alt=True, shift=True):
    return NS(type=kind, value=value, mouse_x=x + region.x,
              mouse_y=y + region.y, alt=alt, shift=shift, ctrl=False,
              oskey=False, is_repeat=False)


def op():
    fake = NS()
    fake._update_cursor = MethodType(np.NODEPEEK_OT_hover_preview._update_cursor, fake)
    return fake


def invoke(fake, e):
    return np.NODEPEEK_OT_hover_preview.invoke(fake, context, e)


def modal(fake, e):
    return np.NODEPEEK_OT_hover_preview.modal(fake, context, e)


def requests():
    return np._worker["proc"].stdin.getvalue().splitlines()


def latest_request():
    return json.loads(requests()[-1])


def response(previews, done=True):
    # Exercise production main-process result collection with simulated GPU
    # textures and actual IPC JSON/PNG paths (the worker has a separate E2E).
    for png in previews.values():
        (cache_dir / png).touch()
    (job_dir / 'response.json').write_text(json.dumps({
        'seq': np._pending_seq, 'material': mat.name, 'previews': previews,
        'fresh': list(previews.values()), 'done': done}))
    np._collect_results()


try:
    check(np._node_at_cursor(tree, region.view2d, 60, 120, 1) == a,
          'frame-relative hit testing identifies node A')
    check(np._node_at_cursor(tree, region.view2d, 210, 100, 1) == b,
          'hover can target an unselected node')
    check(np._node_at_cursor(tree, region.view2d, 410, 100, 1) is None,
          'output nodes are not previewed')
    check(np._cursor_preview_bounds(795, 590, 800, 600, 150, 16) ==
          (629, 424, 779, 574), 'edge placement flips toward the viewport')
    check(np._cursor_preview_bounds(2, 2, 50, 20, 150, 16) ==
          (18, 0, 38, 20), 'preview fits a tiny viewport')
    check(np._should_preview(tree, a, 'SELECTED') and
          not np._should_preview(tree, b, 'SELECTED') and
          np._should_preview(tree, b, 'ALL'), 'existing modes unchanged')
    check(not np._should_preview(tree, a, 'HOVER') and
          np._should_preview(tree, b, 'HOVER', {'B'}),
          'Hover mode shows only explicitly pinned non-hover nodes')
    check(np._hover_request_selection(mat)[2] == () and
          not np._request_render(context) and not writes,
          'idle Hover performs no material serialization or worker request')

    instance = op()
    check(np.NODEPEEK_OT_hover_preview.poll(context), 'Hover mode operator enabled')
    check(invoke(instance, event()) == {'RUNNING_MODAL'} and
          np._hovered_node(context) == 'A', 'holding shortcut starts hover')
    check(np._request_render(context) and latest_request()['targets'] == ['A'] and
          latest_request()['priority'][0] == 'A' and len(writes) == 1,
          'worker gets only hovered target, prioritized')
    response({'A': 'a.png'})
    a_texture = np._tex_by_path[np._node_pngpath['A']]
    check(modal(instance, event('MOUSEMOVE', 'NOTHING', 80, 110)) ==
          {'RUNNING_MODAL', 'PASS_THROUGH'} and
          np._hover_session['cursor'] == (80, 110), 'cursor follows mouse')
    check(np._request_render(context) and len(writes) == 1 and len(requests()) == 1,
          'moving inside the same node is a cache hit without worker request')
    np._pinned_nodes.add(np._preview_scale_key(mat.name_full, [], 'A'))
    modal(instance, event('MOUSEMOVE', 'NOTHING', 210, 100))
    check(np._hovered_node(context) == 'B' and a.select and not b.select,
          'hover changes target without touching selection')
    check(np._request_render(context) and latest_request()['targets'] == ['B'] and
          len(writes) == 1 and latest_request()['priority'][0] == 'B',
          'new target reuses library and requests only missing hover/pin keys')
    response({'B': 'b.png'})
    check(set(np._node_pngpath) == {'A', 'B'} and
          np._tex_by_path[np._node_pngpath['A']] is a_texture,
          'same-scope streamed result preserves previously loaded texture')
    modal(instance, event('MOUSEMOVE', 'NOTHING', 80, 110))
    check(np._hovered_node(context) == 'A' and np._hover_cache_ready and
          np._request_render(context) and len(requests()) == 2 and len(writes) == 1,
          'return to A is immediately drawable and causes no worker wake-up')
    pin_b = np._preview_scale_key(mat.name_full, [], 'B')
    np._pinned_nodes.add(pin_b)
    samplers = []
    mock_shader = NS(bind=lambda: None, uniform_sampler=lambda name, tex: samplers.append(tex))
    np._get_image_shader = lambda: (mock_shader, False)
    np.gpu.state = NS(blend_get=lambda: 'NONE', blend_set=lambda value: None)
    np.batch_for_shader = lambda *args, **kw: NS(draw=lambda shader: None)
    np._draw_callback()
    check(samplers == [np._tex_by_path[np._node_pngpath['B']], a_texture],
          'cursor thumbnail draws after pinned preview, on top')
    np._pinned_nodes.remove(pin_b)
    # A possible material update hides the old cursor preview but preserves
    # same-scope pins until validation; actual changes discard the old scope.
    np._on_depsgraph_update(scene, NS(updates=[NS(id=mat)]))
    check(not np._hover_cache_ready, 'possible edit invalidates cached cursor before revalidation')
    samplers.clear(); np._draw_callback()
    check(samplers == [a_texture], 'same-scope pinned texture remains visible before validation')
    # A pin on a different group/material may share a node name; neither
    # should borrow the old texture.
    saved_scope = np._hover_cache_scope
    np._hover_cache_scope = (mat.name_full, ('Other Group',), saved_scope[2])
    samplers.clear(); np._draw_callback()
    check(not samplers, 'stale pin does not leak from another group scope')
    np._hover_cache_scope = ('Other Material', (), saved_scope[2])
    np._draw_callback()
    check(not samplers, 'stale pin does not leak from another material scope')
    np._hover_cache_scope = saved_scope
    np._pinned_nodes.clear()
    np._draw_callback()
    check(not samplers, 'un-pinned hovered stale texture remains hidden before validation')
    np._pinned_nodes.add(np._preview_scale_key(mat.name_full, [], 'A'))
    check(np._request_render(context) and np._hover_cache_ready and len(requests()) == 2,
          'same fingerprint revalidation does not discard or re-render')
    np._on_depsgraph_update(scene, NS(updates=[NS(id=mat)]))
    fingerprint.value = 'changed-geometry-hash'
    check(np._request_render(context) and len(writes) == 2 and not np._node_pngpath and
          latest_request()['targets'] == ['A'], 'graph revision drops all previous scope textures')
    response({})
    check(np._request_render(context) and len(requests()) == 3,
          'completed unrenderable target does not spin')
    check(modal(instance, event(value='RELEASE')) == {'FINISHED'} and
          np._hover_session is None and np._hover_request_selection(mat)[2] == ('A',),
          'key release clears hover, preserves pinned target')
    np._pinned_nodes.clear()
    check(not np._request_render(context), 'release returns to zero idle work')

    for cancel_event, label in [
        (event('WINDOW_DEACTIVATE', 'NOTHING'), 'focus loss'),
        (event('ESC'), 'escape'),
        (event('MOUSEMOVE', 'NOTHING', -1, 150), 'leaving region'),
        (event('LEFT_SHIFT', 'RELEASE', shift=False), 'releasing a held modifier'),
        (event('G'), 'starting a different modal tool'),
        (event('MIDDLEMOUSE'), 'starting a pan tool'),
    ]:
        instance = op(); invoke(instance, event())
        modal(instance, cancel_event)
        check(np._hover_session is None, label + ' clears hover')

    # User-rebound single key: lost release can be recovered from previous
    # event fields, a subsequent fresh press, or the timeout (no repeats).
    instance = op(); invoke(instance, event('Q', alt=False, shift=False))
    missed_up = event('MOUSEMOVE', 'NOTHING', alt=False, shift=False)
    missed_up.type_prev = 'Q'; missed_up.value_prev = 'RELEASE'
    check(modal(instance, missed_up) == {'FINISHED', 'PASS_THROUGH'} and
          np._hover_session is None, 'single-key previous release terminates peek')
    instance = op(); invoke(instance, event('Q', alt=False, shift=False))
    check(modal(instance, event('Q', alt=False, shift=False)) ==
          {'FINISHED', 'PASS_THROUGH'} and np._hover_session is None,
          'subsequent fresh press can start a new peek after missed release')
    instance = op(); invoke(instance, event('Q', alt=False, shift=False))
    np._hover_session['key_deadline'] = time.monotonic() + 1
    repeat = event('Q', alt=False, shift=False); repeat.is_repeat = True
    modal(instance, repeat)
    check(np._hover_session['key_deadline'] > time.monotonic() + 2,
          'actual key repeat renews the hold timeout')
    np._hover_session['key_deadline'] = time.monotonic() - 1
    check(np._hovered_node(context) is None and np._hover_view(mat) is None and
          np._hover_session is None, 'lost single-key release expires without mouse activity')

    instance = op(); invoke(instance, event())
    space.overlay.show_overlays = False
    check(np._hovered_node(context) is None and np._hover_view(mat) is None and
          np._hover_session is None, 'overlay disabled cancels hover')
    check(not np.NODEPEEK_OT_hover_preview.poll(context), 'disabled overlay blocks invoke')
    space.overlay.show_overlays = True
    instance = op(); invoke(instance, event()); scene.node_peek_show = False
    check(np._hover_view(mat) is None and np._hover_session is None,
          'disabled previews cancel hover')
    scene.node_peek_show = True
    instance = op(); invoke(instance, event()); area.type = 'VIEW_3D'
    check(np._hover_view(mat) is None and np._hover_session is None,
          'editor changes invalidate session')
    area.type = 'NODE_EDITOR'

    instance = op(); invoke(instance, event()); np._on_load_post(None)
    check(np._hover_session is None, 'file load clears transient hover')
    prefs.display_mode = 'ALL'
    check(not np.NODEPEEK_OT_hover_preview.poll(context) and
          np._hover_request_selection(mat)[2] is None,
          'ALL/SELECTED cannot invoke hover and retain full-tree requests')
    np._request_render(context)
    check('targets' not in latest_request(), 'regular-mode request protocol unchanged')
    response({'A': 'regular.png'})

    # A group's node may share a name with one at top level; scope requests to
    # full instance path, without accidentally rendering the top-level node.
    group_tree = bpy.data.node_groups.new('HoverGroup', 'ShaderNodeTree')
    group = mat.node_tree.nodes.new('ShaderNodeGroup')
    group.name = 'GroupInstance'; group.node_tree = group_tree
    space.path = [NS(node_tree=mat.node_tree), NS(node_tree=group_tree)]
    prefs.display_mode = 'HOVER'
    instance = op(); invoke(instance, event())
    np._request_render(context)
    check(latest_request()['targets'] == ['GroupInstance\x00A'] and
          latest_request()['path'] == ['GroupInstance'], 'group hover key is namespaced')
    check(not np._node_pngpath, 'path change invalidates previous scope map')
    response({'GroupInstance\x00A': 'group.png'})
    # Clearing while a scoped request is outstanding cannot resurrect it.
    modal(instance, event('MOUSEMOVE', 'NOTHING', 210, 100))
    np._request_render(context)
    np._drop_all_previews(remove_datablocks=True)
    response({'GroupInstance\x00B': 'late.png'})
    check(not np._node_pngpath, 'discard late response after clear')
    np._end_hover()
    print('HOVER_UI_LOGIC_OK')
finally:
    workspace.cleanup()
    np.bpy = real_bpy
    bpy.data.materials.remove(mat)
