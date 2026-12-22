"""Regression test for color-managed preview drawing.

Uses Blender's actual material and shader node tree, with a fake GPU because
Blender prohibits GPU drawing in background mode. The two shader availability
paths can be tested independently of the installed Blender version.

Run:
    blender --background --factory-startup --python-exit-code 1 \
        --python tests/test_preview_colorspace.py
"""
import contextlib
import importlib.util
import io
import os
from types import SimpleNamespace

import bpy


repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "node_peek_colorspace_test", os.path.join(repo, "__init__.py"))
node_peek = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_peek)


BUILTIN = 'IMAGE_SCENE_LINEAR_TO_REC709_SRGB'


def check(condition, label):
    print(("PASS " if condition else "FAIL ") + label)
    if not condition:
        raise AssertionError(label)


class FakeShader:
    def __init__(self, kind):
        self.kind = kind
        self.bound = 0
        self.uniforms = []
        self.samplers = []

    def bind(self):
        self.bound += 1

    def uniform_float(self, name, value):
        self.uniforms.append((name, value))

    def uniform_sampler(self, name, texture):
        self.samplers.append((name, texture))


class FakeBatch:
    def __init__(self, gpu):
        self.gpu = gpu

    def draw(self, shader):
        self.gpu.draws.append(shader)


class RecordingInfo:
    """Record declarations while exercising Blender's actual create-info API."""
    def __init__(self):
        self.real = real_gpu.types.GPUShaderCreateInfo()
        self.calls = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, args))
            return getattr(self.real, name)(*args)
        return record


class FakeGPU:
    def __init__(self, builtin, fail_compile=False):
        self.builtin = builtin
        self.fail_compile = fail_compile
        self.lookups = []
        self.compiles = []
        self.draws = []
        self.batches = []
        self.blends = []
        self.blend = 'NONE'
        self.shader = SimpleNamespace(from_builtin=self.from_builtin,
                                      create_from_info=self.compile)
        self.types = SimpleNamespace(
            GPUShaderCreateInfo=RecordingInfo,
            GPUStageInterfaceInfo=real_gpu.types.GPUStageInterfaceInfo)
        self.state = SimpleNamespace(blend_get=lambda: self.blend,
                                     blend_set=self.blend_set)

    def from_builtin(self, name):
        self.lookups.append(name)
        if not self.builtin:
            raise ValueError("unsupported built-in shader")
        return FakeShader('builtin')

    def compile(self, info):
        self.compiles.append(info.calls)
        if self.fail_compile:
            raise RuntimeError("simulated shader compile error")
        return FakeShader('fallback')

    def blend_set(self, mode):
        self.blend = mode
        self.blends.append(mode)

    def batch(self, shader, primitive, data):
        self.batches.append((shader, primitive, data))
        return FakeBatch(self)


material = bpy.data.materials.new("PreviewColorspaceTestMaterial")
material.use_nodes = True
node = material.node_tree.nodes.new("ShaderNodeTexNoise")
node.name = "Preview"
node.width = 140
node.location = (25, 50)
node.select = True

real_bpy = node_peek.bpy
real_gpu = node_peek.gpu
real_batch_for_shader = node_peek.batch_for_shader
real_prefs = node_peek._prefs
try:
    fake_space = SimpleNamespace(
        type='NODE_EDITOR',
        tree_type='ShaderNodeTree',
        edit_tree=material.node_tree,
        id=material,
        path=[],
        overlay=SimpleNamespace(show_overlays=True),
    )
    fake_context = SimpleNamespace(
        space_data=fake_space,
        scene=SimpleNamespace(node_peek_show=True),
        region=SimpleNamespace(
            width=800, height=600,
            view2d=SimpleNamespace(
                view_to_region=lambda x, y, clip=False: (int(x), int(y)))),
        preferences=SimpleNamespace(system=SimpleNamespace(ui_scale=1.0)),
    )
    node_peek.bpy = SimpleNamespace(context=fake_context, types=real_bpy.types)
    node_peek._prefs = lambda: SimpleNamespace(display_mode='SELECTED')
    node_peek._textures_material = material.name
    node_peek._node_pngpath[node.name] = "preview.png"
    texture = object()
    node_peek._tex_by_path["preview.png"] = texture

    def use_gpu(gpu):
        node_peek._reset_image_shader()
        node_peek.gpu = gpu
        node_peek.batch_for_shader = gpu.batch

    modern = FakeGPU(builtin=True)
    use_gpu(modern)
    node_peek._draw_callback()
    check(modern.lookups == [BUILTIN] and not modern.compiles,
          "modern Blender uses native display conversion shader")
    check(len(modern.draws) == 1 and modern.draws[0].kind == 'builtin',
          "modern shader draws exactly one selected node")
    check(not modern.draws[0].uniforms and
          modern.draws[0].samplers == [('image', texture)],
          "native shader receives image and no custom viewport uniform")

    legacy = FakeGPU(builtin=False)
    use_gpu(legacy)
    node_peek._draw_callback()
    node_peek._draw_callback()
    check(legacy.lookups == [BUILTIN] and len(legacy.compiles) == 1,
          "missing native shader is probed once; fallback is compiled once")
    calls = legacy.compiles[0]
    by_name = dict(calls)
    vertex, = by_name['vertex_source']
    fragment, = by_name['fragment_source']
    check('viewport_size' in vertex and 'linear_to_srgb' in fragment,
          "fallback shader includes viewport and color conversion")
    check(('push_constant', ('VEC2', 'viewport_size')) in calls and
          ('vertex_in', (0, 'VEC2', 'pos')) in calls and
          ('vertex_in', (1, 'VEC2', 'texCoord')) in calls and
          'vertex_out' in by_name and
          ('sampler', (0, 'FLOAT_2D', 'image')) in calls and
          ('fragment_out', (0, 'VEC4', 'fragColor')) in calls,
          "create-info API declares viewport, attributes, varying, sampler and output")
    check(len(legacy.draws) == 2 and legacy.draws[0] is legacy.draws[1] and
          legacy.draws[0].kind == 'fallback',
          "both draws reuse the same fallback shader")
    shader = legacy.draws[0]
    check(shader.uniforms == [('viewport_size', (800.0, 600.0))] * 2 and
          shader.samplers == [('image', texture)] * 2,
          "fallback gets current viewport and the image on each draw")
    check(legacy.blends == ['ALPHA', 'NONE'] * 2,
          "blending restored after both preview draws")
    check(legacy.batches[0][1] == 'TRI_STRIP' and
          legacy.batches[0][2]['texCoord'] == ((0, 0), (1, 0), (0, 1), (1, 1)),
          "triangle strip preserves orientation and Metal-compatible topology")

    fake_context.region.width = 1600
    fake_context.region.height = 1200
    node_peek._draw_callback()
    check(shader.uniforms[-1] == ('viewport_size', (1600.0, 1200.0)) and
          len(legacy.lookups) == 1 and len(legacy.compiles) == 1,
          "resizing updates transform without a repeated lookup or compilation")

    fake_space.overlay.show_overlays = False
    node_peek._draw_callback()
    check(len(legacy.draws) == 3, "editor overlay toggle suppresses preview draws")
    fake_space.overlay.show_overlays = True
    fake_context.scene.node_peek_show = False
    node_peek._draw_callback()
    check(len(legacy.draws) == 3, "scene preview toggle suppresses preview draws")
    fake_context.scene.node_peek_show = True

    node_peek._reset_image_shader()
    node_peek._draw_callback()
    check(len(legacy.lookups) == 2 and len(legacy.compiles) == 2 and
          legacy.draws[-1] is not shader,
          "shader reset re-probes support and recompiles on next draw")

    class FailingBatch:
        def draw(self, _shader):
            raise RuntimeError("simulated GPU error")

    legacy.blend = 'ADDITIVE'
    node_peek.batch_for_shader = lambda *a, **k: FailingBatch()
    try:
        node_peek._draw_callback()
    except RuntimeError as exc:
        check(str(exc) == "simulated GPU error", "test exercised draw failure")
    else:
        raise AssertionError("expected simulated GPU error")
    check(legacy.blend == 'ADDITIVE' and legacy.blends[-2:] == ['ALPHA', 'ADDITIVE'],
          "failed drawing restores the actual previous blend state")

    broken = FakeGPU(builtin=False, fail_compile=True)
    use_gpu(broken)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        node_peek._draw_callback()
        node_peek._draw_callback()
    check(len(broken.compiles) == 1 and len(broken.lookups) == 1 and
          log.getvalue().count("preview shader unavailable") == 1 and
          not broken.draws and not broken.blends,
          "compile failure logs once, caches failure and avoids an incorrect draw")
    broken.fail_compile = False
    node_peek._reset_image_shader()
    node_peek._draw_callback()
    check(len(broken.compiles) == 2 and len(broken.draws) == 1,
          "reset allows one fresh shader compilation after failure")
finally:
    node_peek._reset_image_shader()
    node_peek.bpy = real_bpy
    node_peek.gpu = real_gpu
    node_peek.batch_for_shader = real_batch_for_shader
    node_peek._prefs = real_prefs
    node_peek._node_pngpath.clear()
    node_peek._tex_by_path.clear()
    bpy.data.materials.remove(material)

# Register/unregister through Blender's real add-on hooks to verify that the
# fallback is not retained after disabling and re-enabling the add-on.
node_peek.register()
try:
    node_peek._image_builtin_available = False
    node_peek._custom_image_shader = object()
finally:
    node_peek.unregister()
check(node_peek._image_builtin_available is None and
      node_peek._custom_image_shader is None and not node_peek._image_shader_failed,
      "unregister releases fallback shader and cached feature detection")
print("PREVIEW_COLORSPACE_OK")
