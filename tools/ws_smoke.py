#!/usr/bin/env python3
"""Websocket smoke tests for fluxghost. No hardware, no external deps.

Usage:
    uv run python tools/ws_smoke.py

Spawns `ghost.py -d --port 0` (the -d flag registers the simulated device,
uuid 00000000000000000000000000000000), discovers the port from the
`{"type": "ready", "port": N}` stdout line — the same contract Beam Studio's
backend-manager.ts relies on — then exercises every endpoint that works
without a machine:

    ver        version push on connect
    discover   simulated device announcement
    touch      uuid=0 auth shortcut
    control    RSA handshake, `file ls SD`, `play report`
    camera     binary PNG frame streaming
    toolpath   upload_plain_svg + divide_svg  (skipped if fluxsvg missing —
               a SKIP is NOT a pass when you changed toolpath code)
    opencv     image_contour, solve_galvo_coupon on a synthetic coupon, galvo_probe_* on a real frame
               (the camera `require_frame d<dpmm>` remap path needs a fisheye
               model + params the simulator does not have; see
               tests/usage/test_camera_dpmm.py)

Exit code 0 = all executed checks passed. Any FAIL = exit 1.
"""

import base64
import contextlib
import io
import json
import os
import platform
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIM_UUID = '0' * 32
RESULTS = []  # (name, 'PASS' | 'FAIL' | 'SKIP', detail)


def record(name, ok, detail=''):
    RESULTS.append((name, 'PASS' if ok else 'FAIL', detail))
    print('%-4s %s %s' % ('PASS' if ok else 'FAIL', name, detail))


def skip(name, reason):
    RESULTS.append((name, 'SKIP', reason))
    print('SKIP %s (%s)' % (name, reason))


class WS:
    """Minimal RFC 6455 client, stdlib only."""

    def __init__(self, port, path, timeout=15):
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                'GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n'
                'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n'
                'Origin: http://127.0.0.1\r\n\r\n' % (path, port, key)
            ).encode()
        )
        buf = b''
        while b'\r\n\r\n' not in buf:
            buf += self.sock.recv(4096)
        status = buf.split(b'\r\n', 1)[0]
        if b'101' not in status:
            raise AssertionError('handshake failed for %s: %r' % (path, status))
        self.buf = buf.split(b'\r\n\r\n', 1)[1]

    def _fill(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError('connection closed')
            self.buf += chunk

    def frame(self):
        """Return (opcode, payload) of the next frame (server frames are unmasked)."""
        self._fill(2)
        opcode = self.buf[0] & 0x0F
        length = self.buf[1] & 0x7F
        off = 2
        if length == 126:
            self._fill(4)
            length = int.from_bytes(self.buf[2:4], 'big')
            off = 4
        elif length == 127:
            self._fill(10)
            length = int.from_bytes(self.buf[2:10], 'big')
            off = 10
        self._fill(off + length)
        payload = self.buf[off : off + length]
        self.buf = self.buf[off + length :]
        return opcode, payload

    def send(self, payload, opcode=1):
        if isinstance(payload, str):
            payload = payload.encode()
        header = bytes([0x80 | opcode])
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + n.to_bytes(2, 'big')
        else:
            header += bytes([0x80 | 127]) + n.to_bytes(8, 'big')
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def json_until(self, pred, max_frames=40):
        for _ in range(max_frames):
            op, payload = self.frame()
            if op != 1:
                continue
            msg = json.loads(payload)
            if pred(msg):
                return msg
        raise AssertionError('expected message not received within %d frames' % max_frames)

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.close()


def start_server():
    env = dict(os.environ)
    if sys.platform == 'darwin' and 'DYLD_FALLBACK_LIBRARY_PATH' not in env:
        # lib/mac dylibs are x86_64-only; use the Homebrew cairo for this arch:
        # /opt/homebrew (arm64) vs /usr/local (x86_64).
        env['DYLD_FALLBACK_LIBRARY_PATH'] = '/opt/homebrew/lib' if platform.machine() == 'arm64' else '/usr/local/lib'
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, 'ghost.py'), '-d', '--port', '0'],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=ROOT,
        env=env,
    )
    deadline = time.time() + 20
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get('type') == 'ready':
            return proc, msg['port']
    proc.terminate()
    raise RuntimeError('server did not print the {"type": "ready"} line within 20s')


def make_rsa_pem():
    try:
        from Crypto.PublicKey import RSA
    except ImportError:
        return None
    return RSA.generate(1024).export_key().decode()


def check_ver(port):
    ws = WS(port, '/ws/ver')
    op, payload = ws.frame()
    msg = json.loads(payload)
    record('ver', 'fluxghost' in msg and 'fluxclient' in msg, json.dumps(msg))
    ws.close()


def check_discover(port):
    ws = WS(port, '/ws/discover')
    dev = ws.json_until(lambda m: m.get('uuid') == SIM_UUID)
    record('discover', dev.get('alive') is True and dev.get('model') == 'simulate', 'name=%r' % dev.get('name'))
    ws.close()


def check_touch(port, pem):
    ws = WS(port, '/ws/touch')
    ws.send(json.dumps({'key': pem, 'uuid': SIM_UUID, 'password': ''}))
    op, payload = ws.frame()
    msg = json.loads(payload)
    record('touch', msg.get('auth') is True and msg.get('serial') == 'SIMULATE00', json.dumps(msg))
    ws.close()


def check_control(port, pem):
    ws = WS(port, '/ws/control/' + SIM_UUID)
    ws.send(pem)
    msg = ws.json_until(lambda m: m.get('status') in ('connected', 'error', 'fatal'))
    record('control.connect', msg.get('status') == 'connected', json.dumps(msg))

    ws.send('file ls SD')
    files = None
    for _ in range(10):
        op, payload = ws.frame()
        msg = json.loads(payload)
        if 'files' in msg:
            files = msg['files']
        if msg.get('status') == 'ok':
            break
    record('control.file_ls', files is not None, 'files=%s' % files)

    ws.send('play report')
    msg = ws.json_until(lambda m: m.get('status') == 'ok')
    record('control.play_report', msg.get('device_status', {}).get('st_label') == 'IDLE', json.dumps(msg))

    ws.send('kick')
    ws.close()


def check_camera(port, pem):
    ws = WS(port, '/ws/camera/' + SIM_UUID)
    ws.send(pem)
    ws.json_until(lambda m: m.get('status') == 'connected')
    frame = None
    for _ in range(20):
        op, payload = ws.frame()
        if op == 2 and payload:
            frame = payload
            break
    record('camera.frame', frame is not None and frame[:4] == b'\x89PNG', 'len=%s' % (len(frame) if frame else 0))
    # camera pose check needs v4 extrinsics; the simulated device has none, so the command must say so
    ws.send('set_pose_check {"enabled": true}')
    reply = ws.json_until(lambda m: m.get('status') in ('ok', 'error'))
    record('camera.pose_check_without_params', reply.get('error') == ['No fisheye params'], 'reply=%r' % (reply,))
    ws.close()


def check_camera_calibration(port):
    # device-free: automatic solve-PnP needs k/d first, and a match with no blobs is a fail with a reason
    ws = WS(port, '/ws/camera-calibration')
    done = lambda m: m.get('status') in ('ok', 'fail', 'error', 'continue')  # noqa: E731
    ws.send('auto_pnp_detect 10')
    record('camera_calibration.auto_pnp_detect_without_data', ws.json_until(done).get('info') == 'NO_DATA')
    ws.send('auto_pnp_tags 10')
    record('camera_calibration.auto_pnp_tags_without_data', ws.json_until(done).get('info') == 'NO_DATA')
    ws.send('auto_pnp_match ' + json.dumps({'ref_points': [[0, 0], [10, 0], [0, 10], [10, 10]], 'blobs': [[]]}))
    reply = ws.json_until(done)
    record(
        'camera_calibration.auto_pnp_match_no_blobs',
        reply.get('status') == 'fail' and reply.get('reason') == 'NOT_ENOUGH_MARKS',
        'reply=%r' % (reply,),
    )
    ws.close()


def check_camera_transform(port):
    # device-free fisheye endpoint: the manual offset keys must be accepted by v3 + grid and by v4
    # all floats: cv2.fisheye.projectPoints rejects integer arrays, real params are floats anyway
    k = [[1000.0, 0.0, 640.0], [0.0, 1000.0, 480.0], [0.0, 0.0, 1.0]]
    d = [[0.0], [0.0], [0.0], [0.0]]
    ws = WS(port, '/ws/camera-transform')
    v3 = {'v': 3, 'k': k, 'd': d, 'rvec': [[0.0], [0.0], [0.0]], 'tvec': [[0.0], [0.0], [300.0]], 'offset': [1, -0.5]}
    ws.send('set_fisheye_matrix ' + json.dumps(v3))
    ok3 = ws.json_until(lambda m: m.get('status') in ('ok', 'error')).get('status') == 'ok'
    ws.send('set_fisheye_grid {"x": [0, 30, 10], "y": [0, 30, 10]}')
    ok_grid = ws.json_until(lambda m: m.get('status') in ('ok', 'error')).get('status') == 'ok'
    record('camera_transform.v3_offset', ok3 and ok_grid)

    regions = ['topLeft', 'top', 'topRight', 'left', 'center', 'right', 'bottomLeft', 'bottom', 'bottomRight']
    v4 = {
        'v': 4,
        'k': k,
        'd': d,
        'rvec_polyfits': {r: [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]] for r in regions},
        'tvec_polyfits': {r: [[0.0, 0.0, 0.0], [0.0, 0.0, 300.0]] for r in regions},
        'grids': {'x': [0, 30, 10], 'y': [0, 30, 10]},
        'offset': [0.5, 0],
        'region_offsets': {'topLeft': [1, 0]},
    }
    ws.send('set_fisheye_matrix ' + json.dumps(v4))
    ok4 = ws.json_until(lambda m: m.get('status') in ('ok', 'error')).get('status') == 'ok'
    record('camera_transform.v4_region_offsets', ok4)
    # the blend flag must be accepted both ways; the geometry is asserted in tests/test_fisheye_offset.py
    ws.send('set_fisheye_matrix ' + json.dumps({**v4, 'region_offsets': {'topLeft': [1, 0], 'blend': False}}))
    ok4_step = ws.json_until(lambda m: m.get('status') in ('ok', 'error')).get('status') == 'ok'
    record('camera_transform.v4_region_offsets_step', ok4_step)
    ws.close()


def check_toolpath(port):
    svg = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
        b'<rect x="10" y="10" width="50" height="30" fill="none" stroke="#000000"/>'
        b'</svg>'
    )
    try:
        ws = WS(port, '/ws/svgeditor-laser-parser')
    except (AssertionError, EOFError, OSError) as e:
        skip('toolpath', 'route unavailable — fluxsvg/beamify/cairo missing on server (%s)' % e)
        return
    ws.send('upload_plain_svg smoke.svg %d' % len(svg))
    ws.json_until(lambda m: m.get('status') == 'continue')
    ws.send(svg, opcode=2)
    ws.json_until(lambda m: m.get('status') == 'ok')

    ws.send('divide_svg')
    parts = []
    ok = False
    for _ in range(20):
        op, payload = ws.frame()
        if op == 1:
            msg = json.loads(payload)
            if 'name' in msg:
                parts.append(msg['name'])
            if msg.get('status') == 'ok':
                ok = True
                break
            if msg.get('status') in ('Error', 'error', 'fatal'):
                break
    record('toolpath.divide_svg', ok and 'strokes' in parts, 'parts=%s' % parts)
    ws.close()


def check_opencv(port):
    # opaque dark square on white, plus a translucent bottom row (a real-world
    # resize/export artifact) that must NOT flip the handler into alpha mode,
    # plus a 1px dark line on the right edge (0 px² polygon area) that must be kept
    try:
        from PIL import Image
    except ImportError:
        skip('opencv.image_contour', 'Pillow not installed')
        return
    img = Image.new('RGBA', (60, 60), (255, 255, 255, 255))
    for x in range(20, 40):
        for y in range(20, 40):
            img.putpixel((x, y), (0, 0, 0, 255))
    for x in range(60):
        img.putpixel((x, 59), (255, 255, 255, 128))
    for y in range(50):
        img.putpixel((59, y), (0, 0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    png = buf.getvalue()

    ws = WS(port, '/ws/opencv')
    ws.send('image_contour %d {"min_area": 30}' % len(png))
    ws.json_until(lambda m: m.get('status') == 'continue')
    ws.send(png, opcode=2)
    msg = ws.json_until(lambda m: m.get('status') in ('ok', 'error', 'fatal'))
    contours = msg.get('contours') or []

    def bbox(c):
        xs = [p[0] for p in c]
        ys = [p[1] for p in c]
        return (min(xs), min(ys), max(xs), max(ys))

    bboxes = sorted(bbox(c) for c in contours)
    ok = bboxes == [(20.0, 20.0, 39.0, 39.0), (59.0, 0.0, 59.0, 49.0)]
    record('opencv.image_contour', ok, 'contours=%d bboxes=%s' % (len(contours), bboxes))

    # detect_tags: printed ArUco tags 0-3, 60 px wide, one per corner of a white sheet
    try:
        import cv2
        import numpy as np
    except ImportError:
        skip('opencv.detect_tags', 'opencv not installed')
        ws.close()
        return
    sheet = np.full((300, 400), 255, np.uint8)
    origins = [(20, 20), (320, 20), (20, 220), (320, 220)]
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    for tag_id, (x, y) in enumerate(origins):
        sheet[y : y + 60, x : x + 60] = cv2.aruco.generateImageMarker(dictionary, tag_id, 60)
    png = cv2.imencode('.png', sheet)[1].tobytes()
    ws.send('detect_tags %d {"tag_size": 60}' % len(png))
    ws.json_until(lambda m: m.get('status') == 'continue')
    ws.send(png, opcode=2)
    msg = ws.json_until(lambda m: m.get('status') in ('ok', 'Error', 'error', 'fatal'))
    tags = sorted(msg.get('tags') or [], key=lambda tag: tag['id'])
    # top-left corner of each tag, as drawn (the last px of a 60 px tag is at +59)
    found = [(tag['id'], round(tag['corners'][0][0]), round(tag['corners'][0][1])) for tag in tags]
    expected = [(tag_id, x, y) for tag_id, (x, y) in enumerate(origins)]
    record('opencv.detect_tags', found == expected, 'tags=%s' % found)
    ws.close()


def check_galvo_coupon(port):
    # solve_galvo_coupon: synthetic 20 px/mm coupon with a known affine (scale 1.02/0.98,
    # skew 0.3 deg, rotation 5 deg) must come back within 0.1 % / 0.02 deg, then a
    # frame with only 4 L vertices must fail with RULER_INVALID
    try:
        import cv2

        sys.path.insert(0, ROOT)
        from tests.usage.galvo_coupon_synth import render_coupon
    except ImportError as e:
        skip('opencv.solve_galvo_coupon', 'numpy/opencv missing (%s)' % e)
        return
    truth = dict(scale_x=1.02, scale_y=0.98, skew_deg=0.3, rot_deg=5.0, offset_mm=(3.2, -1.7))
    params = {'px_per_mm': 20, 'expected_center_px': [1800, 1800], 'invert': [True, True], 'annotate': True}

    def solve(img):
        ok, png = cv2.imencode('.png', img)
        png = png.tobytes()
        ws = WS(port, '/ws/opencv', timeout=60)
        ws.send('solve_galvo_coupon %d %s' % (len(png), json.dumps(params)))
        ws.json_until(lambda m: m.get('status') == 'continue')
        for start in range(0, len(png), 1000000):
            ws.send(png[start : start + 1000000], opcode=2)
        msg = ws.json_until(lambda m: m.get('status') in ('ok', 'fail', 'error', 'fatal', 'Error'))
        jpeg = None
        if msg.get('status') == 'ok':
            op, payload = ws.frame()
            jpeg = payload if op == 2 else None
        ws.close()
        return msg, jpeg

    msg, jpeg = solve(render_coupon(**truth))
    ok = (
        msg.get('status') == 'ok'
        and msg.get('nodes_found') == 81
        and abs(msg.get('scale_x', 0) - 1.02) < 0.00102
        and abs(msg.get('scale_y', 0) - 0.98) < 0.00098
        and abs(msg.get('skew_deg', 9) - 0.3) < 0.02
        and jpeg is not None
        and jpeg[:3] == b'\xff\xd8\xff'
    )
    record(
        'opencv.solve_galvo_coupon',
        ok,
        'status=%s nodes=%s scale=(%s, %s) skew=%s annotated=%s'
        % (
            msg.get('status'),
            msg.get('nodes_found'),
            msg.get('scale_x'),
            msg.get('scale_y'),
            msg.get('skew_deg'),
            len(jpeg) if jpeg else None,
        ),
    )

    msg, _ = solve(render_coupon(drop_l=(0, 1, 2, 3), **truth))
    ok = msg.get('status') == 'fail' and msg.get('info') == 'RULER_INVALID'
    record('opencv.solve_galvo_coupon.ruler_invalid', ok, json.dumps(msg))


def check_galvo_probe(port):
    # galvo_probe_*: the layout as plain data, one real head-camera frame of the 2026-12-11 sheet read
    # through the upload path, and the sets solved from that run's rings
    fixtures = os.path.join(ROOT, 'tests', 'usage', 'fixtures', 'galvo_probe')
    try:
        with open(os.path.join(fixtures, 'run-1211.json')) as f:
            run = json.load(f)
        with open(os.path.join(fixtures, 'mk-p1-x420-y200-e2500.jpg'), 'rb') as f:
            jpeg = f.read()
    except OSError as e:
        skip('opencv.galvo_probe', 'fixture missing (%s)' % e)
        return
    done = ('ok', 'fail', 'error', 'fatal', 'Error')
    ws = WS(port, '/ws/opencv', timeout=60)
    ws.send('galvo_probe_layout %s' % json.dumps({'field': 90}))
    msg = ws.json_until(lambda m: m.get('status') in done)
    ok = msg.get('status') == 'ok' and len(msg.get('passes', [])) == 7 and len(msg.get('dots', [])) == 400
    record(
        'opencv.galvo_probe_layout',
        ok,
        'status=%s passes=%s dots=%s' % (msg.get('status'), len(msg.get('passes', [])), len(msg.get('dots', []))),
    )

    ws.send('galvo_probe_layout %s' % json.dumps({'field': 100}))
    msg = ws.json_until(lambda m: m.get('status') in done)
    record(
        'opencv.galvo_probe_layout.bad_field',
        msg.get('status') == 'fail' and msg.get('info') == 'BAD_PARAMS',
        json.dumps(msg)[:200],
    )

    # that sheet was the layout before the edge rings: its dots are sent as the layout's would be found
    options = {'camera': run['camera'], 'park': [420, 200], 'centre': run['centre'], 'field': 90, 'polarity': 'bright'}
    ws.send('galvo_probe_detect %d %s' % (len(jpeg), json.dumps(options)))
    ws.json_until(lambda m: m.get('status') == 'continue')
    for start in range(0, len(jpeg), 1000000):
        ws.send(jpeg[start : start + 1000000], opcode=2)
    msg = ws.json_until(lambda m: m.get('status') in done)
    ok = msg.get('status') == 'ok' and len(msg.get('rings', [])) > 240 and msg.get('dots_found', 0) > 200
    record(
        'opencv.galvo_probe_detect',
        ok,
        'status=%s rings=%s dots=%s/%s'
        % (msg.get('status'), len(msg.get('rings', [])), msg.get('dots_found'), msg.get('dots_in_view')),
    )

    options = {
        'field': 90,
        'centre': run['centre'],
        'photos': list(run['photos'].values()),
        'changes': run['changes'],
        'baseline': run['baseline'],
    }
    ws.send('galvo_probe_solve %s' % json.dumps(options))
    msg = ws.json_until(lambda m: m.get('status') in done)
    # no edge rings on that sheet: the command, which asks for them, must say so
    record(
        'opencv.galvo_probe_solve.rings_missing',
        msg.get('status') == 'fail' and msg.get('info') == 'RINGS_MISSING',
        json.dumps(msg)[:200],
    )
    ws.close()


def check_contours(port):
    # group_contours: two identical squares + one triangle -> one group of 2 (singleton dropped)
    sq = [[0, 0], [100, 0], [100, 100], [0, 100]]
    sq2 = [[300, 0], [400, 0], [400, 100], [300, 100]]
    tri = [[0, 300], [120, 300], [60, 400]]
    body = json.dumps({'contours': [sq, tri, sq2]}).encode()
    ws = WS(port, '/ws/utils')
    ws.send('group_contours %d 0' % len(body))
    ws.json_until(lambda m: m.get('status') == 'continue')
    ws.send(body, opcode=2)
    msg = ws.json_until(lambda m: m.get('status') in ('ok', 'error', 'fatal'))
    groups = msg.get('data') or []
    ok = len(groups) == 1 and len(groups[0]) == 2 and all('contour' in c and 'bbox' in c for c in groups[0])
    record('utils.group_contours', ok, 'groups=%s' % [len(g) for g in groups])

    # get_contours: two dark squares on white; classic detector keeps contours with area > 20000 px^2
    try:
        from PIL import Image
    except ImportError:
        skip('utils.get_contours', 'Pillow not installed')
        ws.close()
        return
    img = Image.new('RGBA', (800, 500), (255, 255, 255, 255))
    for x0 in (100, 500):
        for x in range(x0, x0 + 200):
            for y in range(150, 350):
                img.putpixel((x, y), (30, 30, 30, 255))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    png = buf.getvalue()
    ws.send('get_contours %d 0' % len(png))
    ws.json_until(lambda m: m.get('status') == 'continue')
    ws.send(png, opcode=2)
    msg = ws.json_until(lambda m: m.get('status') in ('ok', 'error', 'fatal'))
    data = msg.get('data') or []
    ok = len(data) >= 2 and all('angle' in c and 'contour' in c for c in data)
    record('utils.get_contours', ok, 'contours=%d' % len(data))
    ws.close()


def main():
    proc, port = start_server()
    print('server ready on port %d' % port)
    try:
        check_ver(port)
        check_discover(port)

        pem = make_rsa_pem()
        if pem is None:
            skip('touch', 'pycryptodome not installed')
            skip('control', 'pycryptodome not installed')
            skip('camera', 'pycryptodome not installed')
        else:
            check_touch(port, pem)
            check_control(port, pem)
            check_camera(port, pem)

        check_camera_transform(port)
        check_camera_calibration(port)
        check_toolpath(port)
        check_opencv(port)
        check_galvo_coupon(port)
        check_galvo_probe(port)
        check_contours(port)
    finally:
        proc.terminate()

    passed = sum(1 for _, s, _ in RESULTS if s == 'PASS')
    failed = sum(1 for _, s, _ in RESULTS if s == 'FAIL')
    skipped = sum(1 for _, s, _ in RESULTS if s == 'SKIP')
    print('\n%d passed, %d failed, %d skipped' % (passed, failed, skipped))
    if failed:
        sys.exit(1)
    print('ALL PASS')


if __name__ == '__main__':
    main()
