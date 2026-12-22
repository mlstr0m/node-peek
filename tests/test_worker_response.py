"""Verify watchdog and response identity with a deterministic clock and real JSON IPC.

Run: blender -b --factory-startup --python-exit-code 1 --python tests/test_worker_response.py
The worker is simulated; files are temporary and no user data is touched.
"""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS

repo = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('node_peek_response_test', repo / '__init__.py')
np = importlib.util.module_from_spec(spec)
spec.loader.exec_module(np)


def check(value, label):
    print(('PASS ' if value else 'FAIL ') + label)
    if not value:
        raise AssertionError(label)


with tempfile.TemporaryDirectory(prefix='node_peek_response_test_') as root:
    directory = Path(root)
    response = directory / 'response.json'
    cache = directory / 'cache'
    cache.mkdir()
    np._worker.update(job_dir=str(directory), cache_dir=str(cache), proc=object())
    np._prefs = lambda: NS(display_mode='SELECTED', startup_mode='ENABLED', debounce=0.0)
    np._tag_redraw_node_editors = lambda: None
    np._select_render_view = lambda context: (None, None, None, NS(id=None))
    np.bpy = NS(context=NS(scene=NS(node_peek_show=True)))
    clock = NS(now=100.0)
    np.time = NS(time=lambda: clock.now)
    np._pending_seq = 1
    np._consumed_seq = 0
    np._progress_time = 100.0

    def write(seq, previews=None, fresh=None, done=False, material='Current'):
        data = dict(seq=seq, previews=previews or {}, fresh=fresh or [],
                    done=done, material=material)
        tmp = response.with_suffix('.tmp')
        tmp.write_text(json.dumps(data))
        tmp.replace(response)
        return data

    write(1)
    clock.now = 110.0
    np._collect_results()
    check(np._progress_time == 110.0, 'first accepted partial response advances progress')
    clock.now = 120.0
    np._collect_results()
    check(np._progress_time == 110.0, 're-reading unchanged partial is not progress')
    write(1)
    clock.now = 130.0
    np._collect_results()
    check(np._progress_time == 110.0, 'identical atomic rewrite is not progress')

    existing_png = str(cache / 'same.png')
    texture = object()
    np._tex_by_path[existing_png] = texture
    np._img_by_path[existing_png] = None
    write(1, {'A': 'same.png'})
    clock.now = 140.0
    np._collect_results()
    check(np._progress_time == 140.0 and np._node_pngpath == {'A': existing_png},
          'a changed accepted partial advances progress and applies thumbnails')
    stalled = []
    np._is_worker_alive = lambda: True
    np._stop_worker = lambda *args, **kwargs: stalled.append('stop')
    np._request_render = lambda context, **kwargs: False
    clock.now = 140.0 + np._STUCK_TIMEOUT + 1
    np._poll_timer()
    check(stalled == ['stop'] and np._consumed_seq == np._pending_seq,
          'watchdog detects stalled worker despite a stale partial response')

    np._pending_seq = 2
    np._on_load_post(None)
    np._pending_seq = 3
    np._on_load_post(None)
    np._pending_seq = 4
    np._textures_material = 'Current'
    np._tex_by_path[existing_png] = texture
    np._img_by_path[existing_png] = None
    np._node_pngpath['A'] = existing_png
    np._progress_time = clock.now
    baseline = np._progress_time
    for seq in (2, 3, 5):
        write(seq, {'A': 'wrong.png'}, done=True, material='Previous')
        clock.now += 1
        np._collect_results()
        check(np._consumed_seq == 3 and np._progress_time == baseline and
              np._node_pngpath == {'A': existing_png} and np._textures_material == 'Current'
              and response.exists(), f'ignored unrelated seq {seq} without deleting file')

    write(2, {'A': 'wrong.png'}, done=True, material='Previous')
    real_json = np.json
    def load_then_replace(handle):
        stale = real_json.load(handle)
        write(4, {'A': 'same.png'}, done=True)
        return stale
    np.json = NS(load=load_then_replace)
    try:
        np._collect_results()
    finally:
        np.json = real_json
    check(response.exists() and json.loads(response.read_text())['seq'] == 4,
          'stale reader does not erase a newly replaced current response')
    np._collect_results()
    check(np._consumed_seq == 4 and np._node_pngpath == {'A': existing_png} and
          np._tex_by_path[existing_png] is texture and not response.exists(),
          'current final response consumed with correct thumbnails and cleanup')
    write(3, done=True)
    np._collect_results()
    check(response.exists() and np._consumed_seq == 4,
          'idle timer leaves late discarded response alone')
    print('WORKER_RESPONSE_OK')
