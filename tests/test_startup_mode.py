"""Issue #6: startup policy, per-file persistence, and worker suspension.

Run in real Blender:
    blender --background --factory-startup --python-exit-code 1 \
        --python tests/test_startup_mode.py
All saved files, worker IPC/cache and scenes are throwaway test data.
"""

import hashlib
import importlib.util
import os
import shutil
import tempfile
from types import SimpleNamespace

import bpy

repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "node_peek_startup_test", os.path.join(repo, "__init__.py"))
node_peek = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_peek)

prefs = SimpleNamespace(startup_mode='ENABLED', resolution=32,
                        engine='CYCLES', normalize_data_previews=False,
                        debounce=0.0, display_mode='SELECTED')
node_peek._prefs = lambda: prefs


def check(condition, label):
    print(("PASS " if condition else "FAIL ") + label)
    if not condition:
        raise AssertionError(label)


def save(path):
    bpy.ops.wm.save_as_mainfile(filepath=path, check_existing=False)


def open_file(path):
    bpy.ops.wm.open_mainfile(filepath=path, load_ui=False)


test_dir = tempfile.mkdtemp(prefix="node_peek_startup_test_")
node_peek._worker["cache_dir"] = os.path.join(test_dir, "cache")
node_peek.register()
try:
    scene = bpy.context.scene
    # Create an actual node material so a dispatch would have real work to do.
    obj = bpy.context.active_object
    if obj is None:
        mesh = bpy.data.meshes.new("StartupMesh")
        obj = bpy.data.objects.new("StartupObject", mesh)
        scene.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
    mat = bpy.data.materials.new("StartupMaterial")
    mat.use_nodes = True
    obj.data.materials.append(mat)
    other_scene = bpy.data.scenes.new("SecondScene")

    default_file = os.path.join(test_dir, "default.blend")
    remembered_file = os.path.join(test_dir, "remembered.blend")
    check(scene.node_peek_show, "legacy/default startup enabled")
    check(scene.get("node_peek_show") is None,
          "register does not create persistent scene properties")
    check(other_scene.node_peek_show, "new scenes follow startup policy")
    scene.node_peek_show = False
    check(not scene.node_peek_show and other_scene.node_peek_show,
          "visibility toggle stays isolated per scene")
    check(scene.get("node_peek_show") is None,
          "default toggle does not write scene properties")
    save(default_file)
    saved_hash = hashlib.sha256(open(default_file, 'rb').read()).digest()
    check(scene.get("node_peek_show") is None,
          "default saving does not write visibility")

    open_file(default_file)
    scene = bpy.context.scene
    check(scene.node_peek_show, "enabled startup overrides old runtime state")
    prefs.startup_mode = 'DISABLED'
    check(scene.node_peek_show, "startup preference does not flip current file")
    check(node_peek._request_render(bpy.context),
          "enabled scene starts a real job before opening another file")
    old_proc = node_peek._worker["proc"]
    check('--disable-autoexec' in old_proc.args,
          "worker explicitly disables automatic file script execution")
    open_file(default_file)
    check(old_proc.poll() is not None and node_peek._worker["proc"] is None,
          "disabled file startup stops previous file's in-flight worker")
    check(hashlib.sha256(open(default_file, 'rb').read()).digest() == saved_hash,
          "opening and visibility changes never write the blend")
    scene = bpy.context.scene
    check(not scene.node_peek_show and
          not bpy.data.scenes["SecondScene"].node_peek_show,
          "disabled startup applies to all loaded scenes")
    check(scene.get("node_peek_show") is None,
          "disabled startup does not write into the scene")

    # Disabled path must not render, poll results or launch the worker, even
    # if dirty/forced refresh/watchdog state was left pending.
    check(not node_peek._request_render(bpy.context),
          "direct renderer entry point refuses disabled scene")
    node_peek._dirty = node_peek._force_next = True
    original_ensure = node_peek._ensure_worker
    original_collect = node_peek._collect_results
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled timer tried to launch or collect")
    node_peek._ensure_worker = node_peek._collect_results = forbidden
    try:
        node_peek._poll_timer()
    finally:
        node_peek._ensure_worker = original_ensure
        node_peek._collect_results = original_collect
    check(not node_peek._dirty and not node_peek._force_next and
          node_peek._worker["proc"] is None,
          "disabled timer cancels dispatch without launching process")

    # Even if no target/worker was created, the disabled timer clears hover.
    node_peek._hover_session = {"token": object()}
    node_peek._poll_timer()
    check(node_peek._hover_session is None and node_peek._worker["proc"] is None,
          "disabled idle timer clears a held session without launching work")

    scene.node_peek_show = True
    check(node_peek._request_render(bpy.context),
          "enabling current scene starts actual worker and dispatch")
    proc, job_dir = node_peek._worker["proc"], node_peek._worker["job_dir"]
    check(proc is not None and node_peek._pending_seq != node_peek._consumed_seq,
          "real Blender worker job in flight")
    node_peek._hover_session = {"token": object()}
    node_peek._last_hover_targets = ('Principled BSDF',)
    scene.node_peek_show = False
    check(node_peek._hover_session is None and
          node_peek._last_hover_targets is None,
          "disabling previews cancels a held session and resets requested targets")
    check(node_peek._worker["proc"] is None and proc.poll() is not None and
          not os.path.exists(job_dir),
          "disabling stops in-flight worker and isolates stale responses")
    check(node_peek._pending_seq == node_peek._consumed_seq and
          node_peek._last_fingerprint is None,
          "suspension resets state for fresh request when reenabled")

    prefs.startup_mode = 'REMEMBER'
    # Current disabled state is saved, another scene explicitly enabled.
    bpy.data.scenes["SecondScene"].node_peek_show = True
    save(remembered_file)
    check(scene.get("node_peek_show") == False,
          "opt-in save persists disabled visibility")
    check(bpy.data.scenes["SecondScene"].get("node_peek_show", True),
          "opt-in saves each scene independently")
    scene.node_peek_show = True
    open_file(remembered_file)
    scene = bpy.context.scene
    check(not scene.node_peek_show and
          bpy.data.scenes["SecondScene"].node_peek_show,
          "remember mode loads each saved scene state")
    check(not node_peek._request_render(bpy.context),
          "remembered disabled state prevents rendering")

    scene.node_peek_show = True
    check(scene.get("node_peek_show") == False,
          "remember mode does not change saved value until normal save")
    save(remembered_file)
    open_file(remembered_file)
    scene = bpy.context.scene
    check(scene.node_peek_show, "remember mode restores enabled saved state")
    open_file(default_file)
    check(bpy.context.scene.node_peek_show,
          "remember mode safely defaults enabled for files without state")

    # Legacy property produced by older releases is also recognized.
    scene = bpy.context.scene
    scene["node_peek_show"] = False
    legacy_file = os.path.join(test_dir, "legacy.blend")
    prefs.startup_mode = 'ENABLED'
    save(legacy_file)
    open_file(legacy_file)
    check(bpy.context.scene.node_peek_show,
          "enabled startup ignores saved state when opted out")
    prefs.startup_mode = 'REMEMBER'
    open_file(legacy_file)
    check(not bpy.context.scene.node_peek_show,
          "remember mode recognizes old releases' saved checkbox")

    print("STARTUP_MODE_OK")
finally:
    node_peek.unregister()
    check(node_peek._on_save_pre not in bpy.app.handlers.save_pre,
          "unregister removes save handler")
    shutil.rmtree(test_dir, ignore_errors=True)
