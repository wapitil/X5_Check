"""出厂相机调试和手动硬件检测。"""
import argparse
from datetime import datetime
import fcntl
from hashlib import sha256
import json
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
from tools import network
from tools.boot import MODE, mode_state
from tools.selfcheck import PASSED, PENDING
from tools.selfcheck import STATE as CHECK_STATE
from tools.selfcheck import STEPS, run_round, save

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / 'tools/templates'
BUILD = sha256(Path(__file__).read_bytes() + (TEMPLATES / 'portal.html').read_bytes()).hexdigest()[:12]
app = Flask(__name__, template_folder=str(TEMPLATES))
PORT = int(os.getenv('PORT', '8088'))
STAY = os.getenv('X5_STAY', '1') == '1'
SIZES = {'2592x1944': (2592, 1944), '1080p': (1920, 1080)}
EXPOSURE = ('exposure_time_absolute', 'gain')
lock = threading.Lock()
stream = recording = check = check_cancel = None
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
    if STAY:
        return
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
    if request.endpoint in ('index', 'start', 'stop', 'record_start', 'record_stop', 'recheck',
                            'check_stop', 'check_pass') or (
            request.endpoint == 'status' and request.headers.get('X-X5-Preview') == '1'):
        with lock:
            if closing:
                return jsonify(error='调试服务正在退出'), 409
            last_use = time.monotonic()


@app.get('/')
@app.get('/camera')
@app.get('/portal', strict_slashes=False)
def index():
    conf = network.read_conf()
    kind, _ = network.current_wifi(conf.get('WIFI_IFACE', 'wlan0'))
    return render_template('portal.html', mode=kind or mode_state().get('mode', 'ap'),
                           hotspot=conf.get('AP_SSID', 'X5-CHECK'), port=PORT)


def enable_services():
    subprocess.run(['/usr/bin/systemctl', 'enable', 'x5-boot.service', 'x5-check.service'],
                   check=True, timeout=15)


def schedule_reboot():
    global closing
    def reboot():
        global closing
        try:
            subprocess.run(['/usr/bin/systemctl', 'reboot'], check=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            app.logger.exception('重启失败，请手动重启')
            with lock:
                closing = False

    if not os.getenv('X5_NO_REBOOT'):
        closing = True
        threading.Timer(1.5, reboot).start()


@app.post('/api/network/mode')
def switch_mode():
    data = request.get_json(silent=True)
    target = data.get('mode') if isinstance(data, dict) else None
    if target not in ('ap', 'wifi'):
        return jsonify(error='无效的网络模式'), 400
    with lock:
        if busy() or stream is not None or PASSED.exists() or PENDING.exists():
            return jsonify(error='请先停止检测、录像和预览，出厂验证期间不可切换'), 409
        conf = network.read_conf()
        kind, uuid = network.current_wifi(conf.get('WIFI_IFACE', 'wlan0'))
        state = mode_state()
        if target == (kind or state.get('mode', 'ap')):
            return jsonify(error='模式已变化，请刷新页面'), 409
        if target == 'ap':
            if not 8 <= len(conf.get('AP_PASSWORD', '')) <= 63 or not conf.get('AP_SSID'):
                return jsonify(error='请检查检测热点配置'), 409
            if kind == 'wifi':
                state['uuid'] = uuid
        else:
            state['uuid'] = network.saved_wifi(state.get('uuid'), conf.get('FACTORY_SSID'))
            if not state['uuid']:
                return jsonify(error='未找到已保存的 WiFi，保持当前热点'), 409
        CHECK_STATE.mkdir(parents=True, exist_ok=True)
        enable_services()
        save(MODE, dict(state, mode=target))
        schedule_reboot()
    return jsonify(ok=True)


@app.get('/api/version')
def version():
    return jsonify(build=BUILD, pid=os.getpid())


def busy():
    return closing or (check and check.is_alive()) or (recording and recording.thread.is_alive())


def conflict():
    return jsonify(error='设备忙，请先结束录像或等待检测结束'), 409


def check_report():
    try:
        with (CHECK_STATE / 'result.json').open() as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def run_check(steps, cancel):
    try:
        run_round(steps=steps, cancel=cancel)
    except Exception:
        pass


@app.post('/api/selfcheck/start')
def recheck():
    global check, check_cancel
    steps = None
    data = request.get_json(silent=True) if request.content_length else None
    if data is not None:
        raw = data.get('steps') if isinstance(data, dict) else None
        if not isinstance(raw, list) or not raw or any(s not in STEPS for s in raw):
            return jsonify(error='无效的检测项'), 400
        steps = tuple(raw)
    with lock:
        if closing or (recording and recording.thread.is_alive()):
            return conflict()
        if check and check.is_alive():
            if check_cancel is not None:
                check_cancel.set()
            check.join(timeout=3)
            if check.is_alive():
                return jsonify(error='上一轮检测正在停止，请稍后重试'), 409
        close_stream()
        # 网页已持有跨进程设备锁，直接复用同一轮检测，不再申请第二把文件锁。
        check_cancel = threading.Event()
        check = threading.Thread(target=run_check, args=(steps, check_cancel), name='selfcheck')
        check.start()
    return jsonify(ok=True)


@app.post('/api/selfcheck/stop')
def check_stop():
    global check_cancel
    with lock:
        if not (check and check.is_alive()):
            return jsonify(ok=True)
        if check_cancel is not None:
            check_cancel.set()
        check.join(timeout=3)
        if check.is_alive():
            return jsonify(error='检测正在停止'), 409
    return jsonify(ok=True)


@app.post('/api/selfcheck/pass')
def check_pass():
    with lock:
        if busy() or PENDING.exists() or PASSED.exists():
            return conflict()
        r = check_report()
        if not (r.get('completed') and r.get('rgb') and r.get('alarm') and r.get('start') is True
                and r.get('stop') is True and r.get('camera')):
            return jsonify(error='硬件检测未全部通过，无法出厂'), 409
        conf = network.read_conf()
        ssid = conf.get('FACTORY_SSID', '')
        password = conf.get('FACTORY_PASSWORD', '')
        if not ssid or not password:
            return jsonify(error='未配置出厂 WiFi，请填写 deploy/factory_wifi.conf'), 409
        enable_services()
        code, _ = network.configure_factory(conf.get('WIFI_IFACE', 'wlan0'), ssid, password)
        if code != 0:
            return jsonify(error='写入出厂 WiFi 失败，请检查配置'), 500
        try:
            save(PENDING, time.time())
        except OSError as exc:
            return jsonify(error=f'写入待验证标记失败：{exc}'), 500
        schedule_reboot()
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
                       selfcheck=check_report(), passed=PASSED.exists(),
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
