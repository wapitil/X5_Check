"""按需启动的相机和网络调试网页。"""
import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template, request

from tools.camera import (RawMjpegStream, apply_controls_subset, clamp_ctrl, ctrl_ranges,
                          mjpg_modes, pick_mode, read_ctrl, run_v4l2)
from tools.enhance import PREVIEW_ROI, encode_jpeg
from tools.network import IFACE_DEFAULT, NetworkManager, net_state
from tools.progress import preferred_device, remember_camera_device

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / 'tools/templates'
BUILD = sha256(Path(__file__).read_bytes() + (TEMPLATES / 'portal.html').read_bytes()
               + (TEMPLATES / 'mesh.html').read_bytes()).hexdigest()[:12]
app = Flask(__name__, template_folder=str(TEMPLATES))
network = NetworkManager()
IFACE = os.getenv('WIFI_IFACE', IFACE_DEFAULT)
HOSTNAME = os.getenv('PORTAL_HOSTNAME', '')
PORT = int(os.getenv('PORT', '8088'))
SIZES = {'2592x1944': (2592, 1944), '1080p': (1920, 1080)}
EXPOSURE = ('exposure_time_absolute', 'gain')
lock = threading.Lock()
stream = None
quality = '2592x1944'


@app.after_request
def headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-X5-Build'] = BUILD
    return response


@app.get('/')
@app.get('/portal', strict_slashes=False)
def index():
    return render_template('portal.html', build=BUILD, roi=PREVIEW_ROI)


@app.get('/mesh', strict_slashes=False)
def mesh():
    return render_template('mesh.html', hostname=HOSTNAME, build=BUILD)


@app.get('/api/version')
def version():
    return jsonify(build=BUILD, pid=os.getpid())


disable_lock = threading.Lock()


@app.post('/api/web/disable')
def disable_web():
    if (request.headers.get('Origin') != request.host_url.rstrip('/') or
            request.headers.get('X-X5-Action') != 'disable-web' or
            request.args or request.content_length or request.headers.get('Transfer-Encoding')):
        return jsonify(error='请从本机网页直接操作'), 403
    if not disable_lock.acquire(blocking=False):
        return jsonify(error='网页正在关闭'), 409
    try:
        unit = 'x5-check.service'
        pid = subprocess.check_output(['/usr/bin/systemctl', 'show', unit, '-p', 'MainPID', '--value'],
                                      text=True, timeout=5).strip()
        if pid != str(os.getpid()):
            disable_lock.release()
            return jsonify(error='当前网页不是系统服务启动的'), 409
        subprocess.run(['/usr/bin/systemctl', 'disable', unit], check=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        disable_lock.release()
        app.logger.exception('取消网页自启失败')
        return jsonify(error='未能确认取消自启，网页仍在运行，请检查服务权限'), 503
    response = jsonify(ok=True)
    response.call_on_close(lambda: os.kill(os.getpid(), signal.SIGTERM))
    return response


@app.get('/api/net/status')
def net_status():
    return jsonify(net_state(IFACE))


@app.get('/api/net/apply/result')
def net_result():
    return jsonify(network.job)


@app.post('/api/net/static')
def net_static():
    data, code = network.apply_static(request.get_json() or {}, IFACE, HOSTNAME, PORT)
    return jsonify(data), code


@app.post('/api/net/dhcp')
def net_dhcp():
    data, code = network.apply_dhcp(IFACE)
    return jsonify(data), code


def devices():
    paths = sorted(Path('/dev/v4l/by-path').glob('*video-index0'))
    paths += sorted(Path('/dev').glob('video[0-9]*'))
    found = {}
    for path in paths:
        node = path.resolve()
        if path.exists() and node not in found and mjpg_modes(str(path)):
            found[node] = dict(path=str(path), name=f'{path.name} [{node.name}]')
    return list(found.values())


@app.get('/api/camera/devices')
def list_devices():
    return jsonify(devices=devices(), preferred=preferred_device())


@app.get('/api/camera/status')
def status():
    current = stream
    return jsonify(running=bool(current and current.running), quality=quality,
                   device=current.device if current else None)


def close_stream():
    global stream
    if stream is not None:
        stream.stop()
        stream = None


def open_stream(device, size, values=None, auto=False):
    global stream
    if values is None and not auto and read_ctrl(device, 'auto_exposure') == 1:
        values = {n: v for n in EXPOSURE if (v := read_ctrl(device, n)) is not None}
    close_stream()
    mode = pick_mode(device, SIZES[size])
    args = mode['width'], mode['height'], mode['fps']
    current = RawMjpegStream(device, *args)

    def prepare():
        apply_controls_subset(device, ('white_balance_automatic', 'white_balance_temperature'))
        if auto:
            for value in (3, 0):
                run_v4l2(device, ['-c', f'auto_exposure={value}'], check=False)
                if read_ctrl(device, 'auto_exposure') == value:
                    return
            raise RuntimeError('无法恢复自动曝光')
        if values:
            run_v4l2(device, ['-c', 'auto_exposure=1'])
            for name, value in values.items():
                run_v4l2(device, ['-c', f'{name}={value}'])
    try:
        current.configure(*args, prepare=prepare)
    except Exception:
        current.stop()
        raise
    stream = current


@app.errorhandler(RuntimeError)
@app.errorhandler(OSError)
@app.errorhandler(subprocess.SubprocessError)
def failed(error):
    return jsonify(ok=False, error=str(error)), 500


@app.post('/api/camera/start')
def start():
    global quality
    data = request.get_json()
    device = data.get('path')
    with lock:
        size = data.get('quality', quality)
        if size not in SIZES or device not in [d['path'] for d in devices()]:
            return jsonify(ok=False, error='请选择有效的相机和分辨率'), 400
        open_stream(device, size)
        quality = size
        remember_camera_device(device)
    return jsonify(ok=True, device=device)


@app.post('/api/camera/stop')
def stop():
    with lock:
        close_stream()
    return jsonify(ok=True)


@app.route('/api/camera/controls', methods=['GET', 'POST'])
def controls():
    with lock:
        if not stream:
            return jsonify(ok=False, error='请先开启预览'), 409
        device = stream.device
        ranges = ctrl_ranges(device)
        if request.method == 'POST':
            data = request.get_json()
            auto = bool(data.get('auto'))
            try:
                values = {} if auto else {n: clamp_ctrl(int(data['values'][n]), ranges.get(n)) for n in EXPOSURE}
            except (KeyError, ValueError, TypeError):
                return jsonify(ok=False, error='请填写曝光和增益'), 400
            open_stream(device, quality, values, auto)
            if not auto and (read_ctrl(device, 'auto_exposure') != 1 or
                             any(read_ctrl(device, n) != v for n, v in values.items())):
                return jsonify(ok=False, error='相机未保持固定曝光'), 409
        items = []
        for name in EXPOSURE:
            lo, hi, step = ranges.get(name, (None, None, None))
            items.append(dict(name=name, value=read_ctrl(device, name), min=lo, max=hi, step=step or 1))
        return jsonify(device=device, controls=items)


@app.get('/api/camera/frame')
@app.post('/api/camera/snapshot')
def frame():
    with lock:
        raw = stream.snapshot() if stream and stream.running else None
    if not raw:
        return jsonify(ok=False, error='等待相机出图'), 409
    if request.method == 'GET':
        return Response(raw, mimetype='image/jpeg')
    if cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR) is None:
        return jsonify(ok=False, error='照片解码失败'), 502
    path = ROOT / 'data/photos' / f'{time.time_ns()}.jpg'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return jsonify(ok=True, path=str(path.relative_to(ROOT)))


WINDOW = np.outer(np.hanning(192), np.hanning(192)).astype(np.float32)
SCALE = 2.0 / float(WINDOW.sum())


def zone(patch):
    mean = float(patch.mean())
    spectrum = cv2.dft((patch.astype(np.float32) - mean) * WINDOW, flags=cv2.DFT_COMPLEX_OUTPUT)
    power = np.fft.fftshift(cv2.magnitude(spectrum[:, :, 0], spectrum[:, :, 1]))
    return [round(float(power[87:106, 111:135].max()) * SCALE, 2),
            round(float(power[111:135, 87:106].max()) * SCALE, 2), round(mean, 1)]


@app.get('/api/camera/mesh')
def diagnostic():
    current = stream
    if not current or not current.running:
        return jsonify(error='预览未开', stopped=True), 409
    sequence, raw = current.next_frame(timeout=0.3)
    gray = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE) if raw else None
    if gray is None:
        return jsonify(error='等待可解码画面'), 409
    height, width = gray.shape
    view = gray[int(height * PREVIEW_ROI['top']):int(height * PREVIEW_ROI['bottom'])]
    h, w = view.shape
    if min(h, w) < 576:
        return jsonify(error='请提高分辨率'), 409
    patches = []
    for row in range(3):
        y = (2 * row + 1) * h // 6
        for col in range(3):
            x = (2 * col + 1) * w // 6
            patches.append(view[y-96:y+96, x-96:x+96])
    if request.args.get('mode') == 'detail':
        jpeg = encode_jpeg(np.vstack([np.hstack(patches[i:i+3]) for i in (0, 3, 6)]))
    else:
        jpeg = encode_jpeg(cv2.resize(view, (1280, max(1, h*1280//w)), interpolation=cv2.INTER_AREA), 85)
    if not jpeg or current is not stream or not current.running:
        return jsonify(error='采集状态变化'), 409
    response = Response(jpeg, mimetype='image/jpeg')
    response.headers['X-Mesh'] = json.dumps(dict(device=current.device, size=[width, height],
                                                 sequence=sequence, zones=[zone(p) for p in patches]))
    return response


def shutdown(signum, frame):
    raise SystemExit


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='相机与网络调试')
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', default=PORT, type=int)
    parser.add_argument('--iface', default=IFACE)
    parser.add_argument('--hostname', default=HOSTNAME)
    args = parser.parse_args()
    PORT, IFACE, HOSTNAME = args.port, args.iface, args.hostname
    with open('/run/x5-check.lock', 'a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGTERM, shutdown)
        try:
            app.run(host=args.host, port=PORT, threaded=True, use_reloader=False)
        finally:
            with lock:
                close_stream()
