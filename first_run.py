"""出厂相机调试和手动硬件检测。"""
import argparse
from datetime import datetime
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time

if __name__ == '__main__' and os.geteuid() != 0:
    raise SystemExit('请在项目目录执行 bash install.sh --start，由系统服务启动网页。')

import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template, request

from tools.camera import (RawMjpegStream, apply_controls_subset, clamp_ctrl, ctrl_ranges,
                          mjpg_modes, pick_mode, read_ctrl, run_v4l2)
from tools.progress import preferred_device, remember_camera_device
from tools.selfcheck import run_round

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / 'tools/templates'
BUILD = sha256(Path(__file__).read_bytes() + (TEMPLATES / 'portal.html').read_bytes()).hexdigest()[:12]
app = Flask(__name__, template_folder=str(TEMPLATES))
PORT = int(os.getenv('PORT', '8088'))
SIZES = {'2592x1944': (2592, 1944), '1080p': (1920, 1080)}
EXPOSURE = ('exposure_time_absolute', 'gain')
lock = threading.Lock()
stream = recording = check = None
closing = False
quality = '2592x1944'


@app.before_request
def same_origin():
    if request.method == 'POST' and (request.headers.get('Origin') != request.host_url.rstrip('/')
                                     or request.headers.get('X-X5-Action') != request.endpoint):
        return jsonify(error='请从调试网页直接操作'), 403


@app.after_request
def headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-X5-Build'] = BUILD
    return response


last_use = None


def expire_idle():
    global closing, last_use
    opened = time.monotonic()
    while True:
        time.sleep(1)
        with lock:
            if closing:
                return
            if check and check.is_alive():
                last_use = time.monotonic()
                continue
            now = time.monotonic()
            if recording and recording.thread.is_alive():
                if now - max(last_use or opened, recording.start) < 60:
                    continue
            elif now - (last_use or opened) < (120 if last_use is None else 10):
                continue
            closing = True
        os.kill(os.getpid(), signal.SIGTERM)
        return


@app.before_request
def activity():
    global last_use
    if request.endpoint in ('index', 'start', 'stop', 'record_start', 'record_stop', 'recheck') or (
            request.endpoint == 'status' and request.headers.get('X-X5-Preview') == '1'):
        with lock:
            if closing:
                return jsonify(error='调试服务正在退出'), 409
            last_use = time.monotonic()


@app.get('/')
@app.get('/camera')
@app.get('/portal', strict_slashes=False)
def index():
    return render_template('portal.html')


@app.get('/api/version')
def version():
    return jsonify(build=BUILD, pid=os.getpid())


def busy():
    return closing or (check and check.is_alive()) or (recording and recording.thread.is_alive())


def conflict():
    return jsonify(error='设备忙，请先结束录像或等待检测结束'), 409


@app.post('/api/web/disable')
def disable_web():
    global closing
    if request.args or request.content_length or request.headers.get('Transfer-Encoding'):
        return jsonify(error='不接受参数'), 400
    with lock:
        if busy():
            return conflict()
        unit = 'x5-check.service'
        pid = subprocess.check_output(['/usr/bin/systemctl', 'show', unit, '-p', 'MainPID', '--value'],
                                      text=True, timeout=5).strip()
        if pid != str(os.getpid()):
            return jsonify(error='当前网页不是系统服务启动的'), 409
        subprocess.run(['/usr/bin/systemctl', 'disable', unit], check=True, timeout=15)
        closing = True
    response = jsonify(ok=True)
    response.call_on_close(lambda: os.kill(os.getpid(), signal.SIGTERM))
    return response


@app.post('/api/selfcheck/start')
def recheck():
    global check
    with lock:
        if busy():
            return conflict()
        close_stream()
        # 网页已持有跨进程设备锁，直接复用同一轮检测，不再申请第二把文件锁。
        check = threading.Thread(target=run_round, name='selfcheck')
        check.start()
    return jsonify(ok=True)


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
    with lock:
        if closing or (check and check.is_alive()):
            return conflict()
        return jsonify(devices=devices(), preferred=preferred_device())


@app.get('/api/camera/status')
def status():
    with lock:
        active = bool(recording and recording.thread.is_alive())
        return jsonify(running=bool(stream and stream.running), quality=quality,
                       device=stream.device if stream else None, checking=bool(check and check.is_alive()),
                       recording=active, elapsed=int(time.monotonic()-recording.start) if active else 0,
                       error=recording.error if recording and not active else '')


def close_stream():
    global stream
    if stream is not None:
        stream.stop()
        stream = None


def open_stream(device, size, values=None, auto=False):
    global stream
    if values is None and not auto and read_ctrl(device, 'auto_exposure') == 1:
        values = {n: v for n in EXPOSURE if (v := read_ctrl(device, n)) is not None}
    mode = pick_mode(device, SIZES[size])
    args = mode['width'], mode['height'], mode['fps']
    if args[:2] != SIZES[size]:
        raise RuntimeError('设备不支持该分辨率')
    close_stream()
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
        if (current.width, current.height) != SIZES[size]:
            raise RuntimeError('相机实际分辨率不符')
    except Exception:
        current.stop()
        raise
    global last_use
    stream = current
    last_use = time.monotonic()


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
        if busy():
            return conflict()
        size = data.get('quality', quality)
        if size not in SIZES or device not in [d['path'] for d in devices()]:
            return jsonify(error='请选择有效的相机和分辨率'), 400
        open_stream(device, size)
        quality = size
        remember_camera_device(device)
    return jsonify(ok=True, device=device)


@app.post('/api/camera/stop')
def stop():
    with lock:
        if busy():
            return conflict()
        close_stream()
    return jsonify(ok=True)


@app.route('/api/camera/controls', methods=['GET', 'POST'])
def controls():
    with lock:
        if busy():
            return conflict()
        if not stream:
            return jsonify(error='请先开启预览'), 409
        device = stream.device
        ranges = ctrl_ranges(device)
        if request.method == 'POST':
            data = request.get_json()
            auto = bool(data.get('auto'))
            try:
                values = {} if auto else {n: clamp_ctrl(int(data['values'][n]), ranges.get(n)) for n in EXPOSURE}
            except (KeyError, ValueError, TypeError):
                return jsonify(error='请填写曝光和增益'), 400
            open_stream(device, quality, values, auto)
            if not auto and (read_ctrl(device, 'auto_exposure') != 1 or
                             any(read_ctrl(device, n) != v for n, v in values.items())):
                return jsonify(error='相机未保持固定曝光'), 409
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
        return jsonify(error='等待相机出图'), 409
    if request.method == 'GET':
        return Response(raw, mimetype='image/jpeg')
    if cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR) is None:
        return jsonify(error='照片解码失败'), 502
    path = ROOT / 'data/photos' / f'{time.time_ns()}.jpg'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return jsonify(path=str(path.relative_to(ROOT)))


def video_path(name):
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    safe = re.sub(r'[^\w\u4e00-\u9fff-]', '_', (name or '').strip())[:40].strip('_-') or '录像'
    return ROOT / 'video' / f'{stamp}_{safe}.mp4'


class Recording:
    def __init__(self, source, name=''):
        self.path = video_path(name)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.done = threading.Event()
        self.error = ''
        self.start = time.monotonic()
        self.proc = subprocess.Popen(['ffmpeg', '-n', '-loglevel', 'error', '-f', 'mjpeg',
                                      '-framerate', str(source.fps), '-i', 'pipe:0', '-c:v', 'copy',
                                      str(self.path)], stdin=subprocess.PIPE)
        self.thread = threading.Thread(target=self.write, args=(source,), name='record')
        try:
            self.thread.start()
        except Exception:
            self.proc.kill()
            self.proc.wait()
            raise

    def write(self, source):
        seq = 0
        try:
            with self.proc.stdin as pipe:
                while not self.done.is_set() or not seq:
                    next_seq, raw = source.next_frame(seq, timeout=2)
                    if not source.running or next_seq == seq or not raw:
                        raise RuntimeError('相机停止出图')
                    pipe.write(raw)
                    seq = next_seq
        except (RuntimeError, OSError) as exc:
            self.error = str(exc)
        finally:
            try:
                if self.proc.wait(timeout=4) or not self.path.stat().st_size:
                    self.error = '录像写入失败，请检查存储空间'
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
                self.error = '录像收尾超时'
            except OSError as exc:
                self.error = str(exc)

    def finish(self):
        self.done.set()
        self.thread.join(6)
        if self.thread.is_alive():
            self.error = '录像收尾超时'
            self.proc.kill()
            self.thread.join(1)


@app.post('/api/camera/record/start')
def record_start():
    global recording
    with lock:
        if busy():
            return conflict()
        if not stream or not stream.running or not stream.snapshot():
            return jsonify(error='请等待相机出图'), 409
        name = (request.get_json(silent=True) or {}).get('name', '')
        recording = Recording(stream, name)
    return jsonify(ok=True)


@app.post('/api/camera/record/stop')
def record_stop():
    with lock:
        if not recording:
            return jsonify(error='没有录像'), 409
        recording.finish()
        if recording.error:
            return jsonify(error=recording.error), 500
        return jsonify(path=str(recording.path.relative_to(ROOT)))


def shutdown(signum, frame):
    raise SystemExit


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='相机调试与硬件检测')
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', default=PORT, type=int)
    args = parser.parse_args()
    with open('/run/x5-check.lock', 'a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGTERM, shutdown)
        try:
            threading.Thread(target=expire_idle, name='idle', daemon=True).start()
            app.run(host=args.host, port=args.port, threaded=True, use_reloader=False)
        finally:
            with lock:
                closing = True
                try:
                    if recording and recording.thread.is_alive():
                        recording.finish()
                        if recording.error:
                            app.logger.error('录像收尾失败：%s', recording.error)
                finally:
                    close_stream()
            if check and check.is_alive():
                check.join()
