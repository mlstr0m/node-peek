"""Optional standalone GPU smoke test of the actual fallback GLSL source.

Requires the Python moderngl package and an EGL OpenGL backend (for example,
Mesa software rendering on Linux). This is not a Blender/Metal UI test.
"""
import ast
from pathlib import Path
import struct

import moderngl


def srgb(c):
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def floats(values):
    return struct.pack(f'={len(values)}f', *values)


# Extract the exact two shader literals from the implementation, so this test
# cannot accidentally test a copy of the shader that has drifted from it.
module = ast.parse((Path(__file__).resolve().parents[1] / '__init__.py').read_text())
fn = next(n for n in module.body if isinstance(n, ast.FunctionDef)
          and n.name == '_get_image_shader')
sources = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.walk(fn)
           if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
           and n.targets[0].id in ('vertex', 'fragment')}
ctx = moderngl.create_standalone_context(backend='egl')
print('OpenGL renderer:', ctx.info['GL_RENDERER'])
# Blender injects these resource declarations from GPUShaderCreateInfo. The
# standalone GL driver needs equivalent declarations prepended; the Blender
# regression test validates the actual create-info calls independently.
vertex_declarations = """
uniform vec2 viewport_size;
in vec2 pos;
in vec2 texCoord;
out vec2 texCoord_interp;
"""
fragment_declarations = """
uniform sampler2D image;
in vec2 texCoord_interp;
out vec4 fragColor;
"""
program = ctx.program(vertex_shader='#version 330\n' + vertex_declarations + sources['vertex'],
                      fragment_shader='#version 330\n' + fragment_declarations + sources['fragment'])
print('PASS GLSL compiles and links')

colors = [(0.0, 0.003, 0.0031308, 0.25), (0.18, 0.5, 1.0, 0.5),
          (0.1, 0.25, 0.75, 0.75), (1.0, 0.04045, 0.9, 1.0)]
texture = ctx.texture((2, 2), 4, floats([x for rgba in colors for x in rgba]), dtype='f4')
texture.filter = (moderngl.NEAREST, moderngl.NEAREST)
texture.use(0)
program['image'] = 0
vertices = ctx.buffer(floats([4, 6, 0, 0, 20, 6, 1, 0,
                              4, 22, 0, 1, 20, 22, 1, 1]))
vao = ctx.vertex_array(program, [(vertices, '2f 2f', 'pos', 'texCoord')])
for width, height in ((40, 30), (80, 60)):
    framebuffer = ctx.simple_framebuffer((width, height), components=4, dtype='f4')
    framebuffer.use()
    framebuffer.clear(0, 0, 0, 0)
    ctx.viewport = (0, 0, width, height)
    program['viewport_size'] = (width, height)
    vao.render(moderngl.TRIANGLE_STRIP)
    data = struct.unpack(f'={width * height * 4}f',
                         framebuffer.read(components=4, dtype='f4'))

    def pixel(x, y):
        start = (y * width + x) * 4
        return data[start:start + 4]

    expected = [tuple(srgb(v) for v in rgba[:3]) + (rgba[3],) for rgba in colors]
    actual = [pixel(x, y) for x, y in ((7, 9), (16, 9), (7, 18), (16, 18))]
    err = max(abs(a - b) for A, B in zip(actual, expected) for a, b in zip(A, B))
    assert err < 2e-6, (actual, expected)
    assert all(pixel(x, y) == (0, 0, 0, 0)
               for y in range(height) for x in range(width)
               if not (4 <= x < 20 and 6 <= y < 22)), 'preview extends outside expected bounds'
    print(f'PASS {width}x{height}: RGBA conversion, UV orientation and placement '
          f'(max error {err:.8f})')
    framebuffer.release()
vao.release()
vertices.release()
texture.release()
program.release()
ctx.release()
print('FALLBACK_GLSL_OK')
