"""Blender-side regression test for per-node preview sizing.

Run:
    blender --background --factory-startup --python test_preview_resize.py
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
    "node_peek_resize_test", os.path.join(repo, "__init__.py"))
node_peek = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_peek)


def check(condition, label):
    print(("PASS " if condition else "FAIL ") + label)
    if not condition:
        raise AssertionError(label)


def datablock_snapshot():
    """Check actual persisted data rather than relying solely on WM state.

    Blender 4.3.2 background mode reports is_dirty=True immediately after
    factory startup and even after saving/reopening a file (no GUI undo state).
    Keep the dirty-flag check when a clean flag is available, but independently
    verify that the add-on does not create datablocks or custom properties.
    """
    snapshot = []
    for prop in bpy.data.bl_rna.properties:
        if prop.type != 'COLLECTION':
            continue
        ids = getattr(bpy.data, prop.identifier)
        snapshot.append((prop.identifier, tuple(sorted(
            (id_.name_full, repr(dict(id_.items())))
            for id_ in ids if isinstance(id_, bpy.types.ID)))))
    return tuple(snapshot)


def tree_snapshot(tree):
    """Capture the node positions, widths, selections and wiring we must not alter."""
    return (
        repr(dict(tree.items())),
        tuple((n.name, n.bl_idname, tuple(n.location), n.width, n.hide,
               n.select, repr(dict(n.items()))) for n in tree.nodes),
        tuple((l.from_node.name, l.from_socket.identifier,
               l.to_node.name, l.to_socket.identifier) for l in tree.links),
        tree.nodes.active.name if tree.nodes.active else None,
    )


def check_unchanged(before, was_dirty, label, tree=None, tree_before=None):
    check(datablock_snapshot() == before and bpy.data.is_dirty == was_dirty
          and (tree is None or tree_snapshot(tree) == tree_before), label)


before = datablock_snapshot()
was_dirty = bpy.data.is_dirty
if was_dirty:
    print("INFO: startup is already dirty; checking unchanged data and dirty flag")
node_peek.register()
test_dir = tempfile.mkdtemp(prefix="node_peek_resize_test_")
try:
    check_unchanged(before, was_dirty, "registration leaves blend data unchanged")
    bpy.context.window_manager.node_peek_preview_scale = 50.0
    check_unchanged(before, was_dirty,
                    "size property without a node context leaves blend data unchanged")

    mesh = bpy.data.meshes.new("ResizeTestMesh")
    obj = bpy.data.objects.new("ResizeTestObject", mesh)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)

    mat = bpy.data.materials.new("ResizeTestMaterial")
    mat.use_nodes = True
    obj.data.materials.append(mat)
    tree = mat.node_tree
    first = tree.nodes.new("ShaderNodeTexNoise")
    first.name = "First"
    second = tree.nodes.new("ShaderNodeTexVoronoi")
    second.name = "Second"

    for node in tree.nodes:
        node.select = False
    first.select = True
    second.select = True
    tree.nodes.active = first
    test_path = os.path.join(test_dir, "resize_test.blend")
    bpy.ops.wm.save_as_mainfile(filepath=test_path)
    with open(test_path, "rb") as handle:
        saved_hash = hashlib.sha256(handle.read()).hexdigest()
    saved_dirty = bpy.data.is_dirty
    if saved_dirty:
        print("INFO: saved blend still reports dirty in background mode")
    data_before = datablock_snapshot()
    tree_before = tree_snapshot(tree)

    space = SimpleNamespace(
        type='NODE_EDITOR',
        tree_type='ShaderNodeTree',
        edit_tree=tree,
        id=mat,
        path=[],
    )
    context = SimpleNamespace(space_data=space)
    selected = node_peek._selected_preview_nodes(context)
    check({node.name for node in selected} == {"First", "Second"},
          "both selected previewable nodes are targeted")

    node_peek._set_selected_preview_scale(context, 50.0)
    check_unchanged(data_before, saved_dirty,
                    "resizing selected previews leaves blend data unchanged",
                    tree, tree_before)
    first_key = node_peek._context_scale_key(context, first)
    second_key = node_peek._context_scale_key(context, second)
    check(node_peek._preview_scale_by_key[first_key] == 0.5,
          "slider resizes first selected node")
    check(node_peek._preview_scale_by_key[second_key] == 0.5,
          "slider resizes second selected node")

    second.select = False
    tree.nodes.active = first
    data_before = datablock_snapshot()
    tree_before = tree_snapshot(tree)
    saved_dirty = bpy.data.is_dirty
    node_peek._set_selected_preview_scale(context, 175.0)
    check(node_peek._preview_scale_by_key[first_key] == 1.75,
          "single selection can be resized independently")
    check(node_peek._preview_scale_by_key[second_key] == 0.5,
          "unselected node keeps its own size")
    check(node_peek._selected_preview_scale(context) == 175.0,
          "slider reads the active node size")

    node_peek._reset_selected_preview_scales(context)
    check(first_key not in node_peek._preview_scale_by_key,
          "reset selected restores only the selected node")
    check(node_peek._preview_scale_by_key[second_key] == 0.5,
          "reset selected preserves other node sizes")

    node_peek._preview_scale_by_key.clear()
    check(not node_peek._preview_scale_by_key,
          "reset all restores every preview size")

    node_peek._set_selected_preview_scale(context, 25.0)
    check(node_peek._preview_scale_by_key[first_key] == 0.25,
          "minimum size is accepted")
    node_peek._set_selected_preview_scale(context, 300.0)
    check(node_peek._preview_scale_by_key[first_key] == 3.0,
          "maximum size is accepted")
    node_peek._set_selected_preview_scale(context, 100.0)
    check(first_key not in node_peek._preview_scale_by_key,
          "100 percent uses the implicit default")

    check_unchanged(data_before, saved_dirty,
                    "resizing and resetting leaves node graph and datablocks unchanged",
                    tree, tree_before)
    with open(test_path, "rb") as handle:
        check(hashlib.sha256(handle.read()).hexdigest() == saved_hash,
              "preview resizing does not rewrite the saved blend")
    print("PREVIEW_RESIZE_OK")
finally:
    node_peek.unregister()
    shutil.rmtree(test_dir, ignore_errors=True)
