"""Issue #6: disabled window does not suppress enabled second window.

Uses actual Blender Material IDs/tree data and deterministic fake
windows/areas/regions. Simulates timer context stuck on first window.
Run: blender -b --factory-startup --python-exit-code 1 --python tests/test_multiwindow_startup.py
"""

import importlib.util
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import bpy

repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('multiwindow_test', repo / '__init__.py')
np = importlib.util.module_from_spec(spec)
spec.loader.exec_module(np)

def check(value, label):
    print(('PASS ' if value else 'FAIL ') + label)
    assert value, label

def ptr(**kw):
    obj = NS(**kw)
    obj.as_pointer = lambda: id(obj)
    return obj

prefs = NS(display_mode='SELECTED', startup_mode='ENABLED', resolution=32,
           engine='CYCLES', normalize_data_previews=False, debounce=0.0)

def material(name):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    return m

def fake_editor(mat, enabled):
    scene = NS(node_peek_show=enabled)
    space = ptr(type='NODE_EDITOR', tree_type='ShaderNodeTree',
                id=mat, edit_tree=mat.node_tree, path=[],
                overlay=NS(show_overlays=True))
    region = ptr(type='WINDOW', width=800, height=800)
    area = ptr(type='NODE_EDITOR', spaces=NS(active=space), regions=[region],
               tag_redraw=lambda: None)
    window = ptr(scene=scene, screen=NS(areas=[area]))
    return window, area, region, space

a = material('Window A')
b = material('Window B')
v1 = fake_editor(a, False)
v2 = fake_editor(b, True)
w1, a1, r1, s1 = v1
w2, a2, r2, s2 = v2
wm = NS(windows=[w1, w2])
timer_context = NS(window=w1, scene=w1.scene, area=None,
                   active_object=NS(active_material=a), window_manager=wm)
second_context = NS(window=w2, scene=w2.scene, area=a2,
                    space_data=s2, region=r2, active_object=NS(active_material=b),
                    window_manager=wm)
real_bpy = np.bpy
writes = []
np.bpy = NS(context=timer_context, types=real_bpy.types,
            data=NS(libraries=NS(write=lambda *args, **kw: writes.append(args))))
np._prefs = lambda: prefs
np._material_fingerprint = lambda mat: mat.name
np._custom_node_types = lambda mat: []
np._ensure_worker = lambda: True
np._collect_results = lambda: None
np._is_worker_alive = lambda: True
np._worker.update(job_dir='/test', proc=NS(stdin=io.StringIO()))

try:
    check(np._select_render_view(timer_context) == v2,
          'disabled first window does not mask enabled second window')
    np._poll_timer()
    latest = json.loads(np._worker['proc'].stdin.getvalue().splitlines()[-1])
    check(latest['material'] == b.name and writes[0][1] == {b},
          'timer dispatches second visible material despite first disabled context')
    w1.scene.node_peek_show = True
    w2.scene.node_peek_show = False
    suspended = []
    np._suspend_rendering = lambda: suspended.append(True)
    np._on_preview_visibility_changed(w2.scene, second_context)
    check(not suspended and np._select_render_view(timer_context) == v1,
          'disabling second window preserves eligible first window worker')
    w1.scene.node_peek_show = False
    np._on_preview_visibility_changed(w1.scene, timer_context)
    check(suspended == [True] and np._select_render_view(timer_context) is None,
          'both disabled suspends worker')
    w1.scene.node_peek_show = w2.scene.node_peek_show = True
    s1.overlay.show_overlays = False
    check(np._select_render_view(timer_context) == v2,
          'hidden editor does not mask visible editor')
    s1.overlay.show_overlays = True
    check(np._select_render_view(second_context) == v2,
          'invoking editor preferred when eligible')
    a1.type = 'VIEW_3D'
    check(np._select_render_view(timer_context) == v2,
          'inactive retained shader space ignored')
    a1.type = 'NODE_EDITOR'

    # Pinned B precedes active A within a single window.
    w1.view_layer = NS(objects=NS(active=NS(active_material=a)))
    pinned_editor = fake_editor(b, True)[1]
    pinned_editor.spaces.active.pin = True
    w1.screen.areas.insert(0, pinned_editor)
    check(np._select_render_view(timer_context) == v1,
          'normal timer selects active material A instead of first pinned B')
    w1.screen.areas.remove(pinned_editor)

    prefs.display_mode = 'HOVER'
    normalized = np._hover_editor_key(*v2)
    np._hover_session = dict(token=object(), editor=normalized,
                             node='Principled BSDF', cursor=(0, 0))
    check(np._hover_view(a) is None and np._hover_session is not None,
          'unrelated material lookup does not cancel live second-window hover')
    check(np._select_render_view(timer_context) == v2,
          'held hover in second window takes priority over enabled first')
    np._last_fingerprint = None
    np._pending_seq = np._consumed_seq
    np._dirty = True
    np._last_edit_time = 0.0
    np._poll_timer()
    latest = json.loads(np._worker['proc'].stdin.getvalue().splitlines()[-1])
    check(latest['material'] == b.name and
          latest['targets'] == ['Principled BSDF'],
          'timer targets exact second-window hover material')
    w2.scene.node_peek_show = False
    np._on_preview_visibility_changed(w2.scene, second_context)
    check(np._hover_session is None and np._select_render_view(timer_context) == v1,
          'disabling hovered scene cancels only invalid session')
    check(suspended == [True], 'disabled hover does not stop other enabled worker')

    w2.scene.node_peek_show = True
    np._pinned_nodes.add(np._preview_scale_key(b.name_full, [], 'Principled BSDF'))
    check(np._select_render_view(timer_context) == v2,
          'idle Hover selects a visible pinned material instead of empty first')
    s1.overlay.show_overlays = s2.overlay.show_overlays = False
    check(np._select_render_view(timer_context) is None,
          'all editor overlays hidden leaves no eligible rendering target')

    class LegacyScene(dict):
        session_uid = 99
        library = None
        is_editable = True
        def bl_system_properties_get(self):
            return {'node_peek_show': False}
    legacy = LegacyScene()
    check(not np._saved_preview_visibility(legacy), 'legacy 5.x system False read')
    np.bpy.data.scenes = [legacy]
    np._startup_mode_at_load = 'REMEMBER'
    np._show_by_scene.clear()
    check(not np._get_preview_visibility(legacy) and not legacy,
          'reading legacy state never creates custom data')
    np._set_preview_visibility(legacy, True)
    prefs.startup_mode = 'ENABLED'
    np._on_save_pre(None)
    check(not legacy, 'enabled startup does not migrate at save')
    prefs.startup_mode = 'REMEMBER'
    np._on_save_pre(None)
    check(legacy.get('node_peek_show') is True and
          np._saved_preview_visibility(legacy),
          'opt-in save stores new True over legacy system False')
    class SlowStop:
        def __init__(self):
            self.stdin = io.StringIO()
            self.kills = 0
        def poll(self):
            return 0 if self.kills >= 2 else None
        def terminate(self):
            pass
        def wait(self, timeout):
            if self.poll() is None:
                raise subprocess.TimeoutExpired('worker', timeout)
            return 0
        def kill(self):
            self.kills += 1
    slow = SlowStop()
    np._worker['proc'] = slow
    np._stop_worker(graceful=False)
    check(np._worker['proc'] is None and slow in np._retired_workers and
          slow.stdin.closed,
          'timed-out process handle retained and stdin closed on disable')
    np._reap_retired_workers()
    check(not np._retired_workers and slow.poll() is not None,
          'subsequent timer kills and reaps delayed process')
    print('MULTIWINDOW_STARTUP_OK')
finally:
    np.bpy = real_bpy
