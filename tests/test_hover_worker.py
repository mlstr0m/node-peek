"""Real worker target filtering, group-path isolation and cache regression.

Run: python3 tests/test_hover_worker.py /path/to/blender [--include-bsdf]
The optional BSDF check requires a Blender build with Cycles denoising.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def make_lib(path, include_bsdf=False):
    import bpy
    mat = bpy.data.materials.new('HoverWorkerTest')
    mat.use_nodes = True
    tree = mat.node_tree
    # Flat-only fixture also runs on Blender builds without denoising. For the
    # denoise-enabled official build, add a known colored shader sphere.
    shader = next(n for n in tree.nodes if n.type == 'BSDF_PRINCIPLED')
    if include_bsdf:
        shader.name = 'PeekShader'
        shader.inputs['Base Color'].default_value = (0.6, 0.07, 0.02, 1.0)
        shader.inputs['Roughness'].default_value = 0.4
    else:
        tree.nodes.remove(shader)
    node = tree.nodes.new('ShaderNodeTexChecker')
    node.name = 'PeekTarget'
    other = tree.nodes.new('ShaderNodeTexNoise')
    other.name = 'OtherNode'
    group_tree = bpy.data.node_groups.new('HoverWorkerGroup', 'ShaderNodeTree')
    group_tree.interface.new_socket('Color', in_out='OUTPUT', socket_type='NodeSocketColor')
    inside = group_tree.nodes.new('ShaderNodeTexNoise')
    inside.name = 'PeekTarget'  # same name as a different top-level node
    output = group_tree.nodes.new('NodeGroupOutput')
    group_tree.links.new(inside.outputs['Color'], output.inputs[0])
    group = tree.nodes.new('ShaderNodeGroup')
    group.name = 'GroupInstance'
    group.node_tree = group_tree
    bpy.data.libraries.write(str(path), {mat}, fake_user=True)


def verify_sphere(path):
    import bpy
    from array import array
    image = bpy.data.images.load(str(path), check_existing=False)
    width, height = image.size
    assert (width, height) == (32, 32), (width, height)
    rgba = array('f', [0.0]) * (width * height * 4)
    image.pixels.foreach_get(rgba)
    def pixel(x, y):
        i = 4 * (y * width + x)
        return rgba[i:i + 3]
    def average(pixels):
        return tuple(sum(p[c] for p in pixels) / len(pixels) for c in range(3))
    center = average([pixel(x, y) for x in range(13, 19) for y in range(13, 19)])
    corner = average([pixel(x, y) for x in range(3) for y in range(3)])
    assert center[0] - center[2] > 0.1, ('expected warm shader center', center)
    assert max(corner) - min(corner) < 0.05, ('expected neutral backdrop corner', corner)
    assert abs(center[0] - corner[0]) > 0.05, ('shader sphere missing', center, corner)
    print('BSDF_SPHERE_PIXELS_OK center=', center, 'corner=', corner, flush=True)
    bpy.data.images.remove(image)


def run(blender, include_bsdf=False):
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='node_peek_hover_worker_') as directory:
        d = Path(directory)
        lib = d / 'material.blend'
        subprocess.run([blender, '-b', '--factory-startup', '--python-exit-code', '1',
                        '--python', str(Path(__file__).resolve()), '--', '--make-lib', str(lib)] +
                       (['--include-bsdf'] if include_bsdf else []), check=True, timeout=60, stdout=subprocess.DEVNULL)
        job, cache = d / 'job', d / 'cache'
        job.mkdir(); cache.mkdir()
        response = job / 'response.json'
        with open(d / 'blender.log', 'w') as log:
            proc = subprocess.Popen([blender, '-b', '--factory-startup', '--python',
                                     str(repo / 'worker.py'), '--', '--job', str(job),
                                     '--cache', str(cache), '--log', str(d / 'worker.log')],
                                    stdin=subprocess.PIPE, stdout=log, stderr=log,
                                    encoding='utf-8', text=True)
            seq = 0

            def request(**extra):
                nonlocal seq
                seq += 1
                req = dict(seq=seq, job=str(job), lib=str(lib), material='HoverWorkerTest',
                           res=32, engine='CYCLES', path=[], custom_types=[], priority=[])
                req.update(extra)
                proc.stdin.write(json.dumps(req) + '\n'); proc.stdin.flush()
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline and proc.poll() is None:
                    try:
                        result = json.loads(response.read_text())
                        if result.get('seq') == seq and result.get('done'):
                            return result
                    except (OSError, json.JSONDecodeError):
                        pass
                    time.sleep(0.1)
                raise AssertionError(f'Worker did not complete request {seq}')

            def check(result, keys, label):
                assert set(result['previews']) == set(keys), result
                assert all((cache / png).is_file() for png in result['previews'].values()), result
                print('PASS', label, flush=True)

            try:
                top = request(targets=['PeekTarget'], priority=['PeekTarget'])
                check(top, ['PeekTarget'], 'only hovered top-level node renders')
                pin = request(targets=['PeekTarget', 'OtherNode'], priority=['OtherNode'])
                check(pin, ['PeekTarget', 'OtherNode'], 'hover and pin targets render')
                check(request(targets=[]), [], 'empty scoped request renders nothing')
                key = 'GroupInstance\x00PeekTarget'
                inner = request(path=['GroupInstance'], targets=[key])
                check(inner, [key], 'group instance target is isolated from same-named top node')
                assert top['previews']['PeekTarget'] != inner['previews'][key]
                repeat = request(targets=['PeekTarget'])
                check(repeat, ['PeekTarget'], 're-entering node uses its cached thumbnail')
                assert repeat['previews'] == top['previews'] and not repeat.get('fresh')
                if include_bsdf:
                    sphere = request(targets=['PeekShader'], priority=['PeekShader'])
                    check(sphere, ['PeekShader'], 'scoped Principled BSDF renders alone')
                    png = sphere['previews']['PeekShader']
                    assert png in sphere.get('fresh', []), 'expected a freshly rendered shader'
                    subprocess.run([blender, '-b', '--factory-startup', '--python-exit-code', '1',
                                    '--python', str(Path(__file__).resolve()), '--',
                                    '--verify-sphere', str(cache / png)], check=True, timeout=60)
                    repeat_sphere = request(targets=['PeekShader'])
                    assert repeat_sphere['previews'] == sphere['previews'] and not repeat_sphere.get('fresh')
                    print('PASS BSDF hover returns cached sphere', flush=True)
                full = request()
                expected = ['PeekTarget', 'OtherNode', 'GroupInstance']
                if include_bsdf:
                    expected.append('PeekShader')
                check(full, expected, 'regular full-tree request is unchanged')
                print('HOVER_WORKER_OK', flush=True)
            except BaseException:
                for name in ('worker.log', 'blender.log'):
                    print(name, (d / name).read_text()[-4000:] if (d / name).exists() else '(missing)')
                raise
            finally:
                try:
                    proc.stdin.write(json.dumps({'stop': True}) + '\n')
                    proc.stdin.flush(); proc.stdin.close()
                    proc.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    proc.kill(); proc.wait()


if __name__ == '__main__':
    if '--make-lib' in sys.argv:
        make_lib(Path(sys.argv[sys.argv.index('--make-lib') + 1]),
                 include_bsdf='--include-bsdf' in sys.argv)
    elif '--verify-sphere' in sys.argv:
        verify_sphere(Path(sys.argv[sys.argv.index('--verify-sphere') + 1]))
    else:
        run(sys.argv[1], include_bsdf='--include-bsdf' in sys.argv)
