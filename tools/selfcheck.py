"""离线自检。通过标记由网页“通过测试”写入。"""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

STATE = Path('/var/lib/x5-check')
PASSED = STATE / 'passed-v2'
PENDING = STATE / 'wifi-pending'
PHOTO = STATE / 'test.jpg'
RED, GREEN, BLUE, ALARM = 11, 13, 19, 15
STEPS = ('rgb', 'alarm', 'start', 'stop', 'camera')


def publish(tmp, path):
    tmp.replace(path)
    fd = os.open(STATE, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    publish(tmp, path)


def probe(device):
    import cv2
    cap = cv2.VideoCapture()
    try:
        if cap.open(device, cv2.CAP_V4L2):
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_CONVERT_RGB, 1)
            for _ in range(5):
                ok, frame = cap.read()
                if ok and frame is not None and frame.size and frame.ndim == 3 and frame.shape[2] == 3:
                    tmp = PHOTO.with_name('test.tmp.jpg')
                    ok, encoded = cv2.imencode('.jpg', frame)
                    if not ok:
                        raise RuntimeError('测试照编码失败')
                    with tmp.open('wb') as f:
                        f.write(encoded.tobytes())
                        f.flush()
                        os.fsync(f.fileno())
                    decoded = cv2.imread(str(tmp), cv2.IMREAD_COLOR)
                    if decoded is None or decoded.shape != frame.shape:
                        raise RuntimeError('测试照回读失败')
                    publish(tmp, PHOTO)
                    return 0
        return 1
    finally:
        cap.release()


def camera(cancel=None):
    # 用独立进程限制驱动打开和取帧的等待时间，允许 USB 延迟枚举。
    deadline = time.monotonic() + 24
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            raise InterruptedError('自检已停止')
        for device in sorted(Path('/dev').glob('video[0-9]*')):
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                result = subprocess.run([sys.executable, __file__, '--probe', str(device)],
                                        timeout=min(6, left))
            except subprocess.TimeoutExpired:
                continue
            if result.returncode == 0:
                return str(device)
            if result.returncode != 1:
                raise RuntimeError('相机探测进程异常退出')
        time.sleep(0.5)
        if cancel is not None and cancel.is_set():
            raise InterruptedError('自检已停止')
    return None


def pause(seconds, cancel=None):
    if cancel is None:
        time.sleep(seconds)
    elif cancel.wait(seconds):
        raise InterruptedError('自检已停止')


def light(gpio, pin, seconds, cancel=None):
    try:
        gpio.output(pin, gpio.LOW)
        pause(seconds, cancel)
    finally:
        gpio.output(pin, gpio.HIGH)


def changed(gpio, pin, cancel=None, blink=BLUE):
    initial = gpio.input(pin)
    deadline = time.monotonic() + 30
    lit = False
    next_toggle = 0.0
    try:
        while time.monotonic() < deadline:
            if gpio.input(pin) != initial:
                return True
            now = time.monotonic()
            if blink is not None and now >= next_toggle:
                lit = not lit
                gpio.output(blink, gpio.LOW if lit else gpio.HIGH)
                next_toggle = now + 0.55
            if cancel is not None:
                if cancel.wait(0.05):
                    raise InterruptedError('自检已停止')
            else:
                time.sleep(0.05)
        return False
    finally:
        if blink is not None:
            gpio.output(blink, gpio.HIGH)


def fail_signal(gpio, cancel=None):
    light(gpio, RED, 5, cancel)
    try:
        gpio.output(ALARM, gpio.HIGH)
        pause(0.4, cancel)
    finally:
        gpio.output(ALARM, gpio.LOW)


def progress(report):
    save(STATE / 'result.json', report)


def run(report, steps=STEPS, cancel=None):
    import Hobot.GPIO as gpio
    selected = tuple(steps)
    with ExitStack() as cleanup:
        gpio.setwarnings(False)
        gpio.setmode(gpio.BOARD)
        cleanup.callback(gpio.cleanup)
        for pin in (RED, GREEN, BLUE, ALARM):
            off = gpio.LOW if pin == ALARM else gpio.HIGH
            gpio.setup(pin, gpio.OUT, initial=off)
            cleanup.callback(gpio.output, pin, off)
        for pin in (3, 5):
            gpio.setup(pin, gpio.IN)
        if 'rgb' in selected:
            report['current'] = 'rgb'
            progress(report)
            for pin in (RED, GREEN, BLUE):
                light(gpio, pin, 3, cancel)
            report['rgb'] = '已演示（无回读）'
        if 'alarm' in selected:
            report['current'] = 'alarm'
            progress(report)
            try:
                gpio.output(ALARM, gpio.HIGH)
                pause(0.8, cancel)
            finally:
                gpio.output(ALARM, gpio.LOW)
            report['alarm'] = '已输出（无回读）'
        for name, pin in [('start', 3), ('stop', 5)]:
            if name not in selected:
                continue
            report['current'] = name
            progress(report)
            print('等待光电变化', name, flush=True)
            report[name] = changed(gpio, pin, cancel)
            if report[name]:
                light(gpio, GREEN, 2, cancel)
            else:
                fail_signal(gpio, cancel)
        if 'camera' in selected:
            report['current'] = 'camera'
            progress(report)
            try:
                report['camera'] = camera(cancel)
            except InterruptedError:
                raise
            except Exception:
                fail_signal(gpio, cancel)
                raise
            if report['camera']:
                report['photo'] = str(PHOTO)
                for _ in range(5):
                    light(gpio, GREEN, 0.25, cancel)
                    pause(0.25, cancel)
            else:
                fail_signal(gpio, cancel)
        report['current'] = None


def interrupt(signum, frame):
    raise InterruptedError('自检停止')


def main():
    if len(sys.argv) != 1:
        raise SystemExit('未知自检参数')
    with open('/run/x5-check.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('网页或自检正在使用设备，请待其退出后再试')
        signal.signal(signal.SIGTERM, interrupt)
        if not run_round():
            raise SystemExit('自检未通过，请查看 /var/lib/x5-check/result.json')


def run_round(steps=None, cancel=None):
    """调用方持有设备锁。网页和命令行重测只更新本轮报告与照片。"""
    STATE.mkdir(parents=True, exist_ok=True)
    selected = tuple(steps) if steps else STEPS
    report = {'completed': False, 'started': time.time(), 'photo': None,
              'current': None}
    if steps:
        try:
            old = json.loads((STATE / 'result.json').read_text())
        except (OSError, ValueError):
            old = {}
        for key in ('rgb', 'alarm', 'start', 'stop', 'camera', 'photo'):
            if old.get(key) is not None:
                report[key] = old[key]
    save(STATE / 'result.json', report)
    try:
        run(report, selected, cancel)
    except InterruptedError:
        report.update(cancelled=True, current=None)
        save(STATE / 'result.json', report)
        raise
    except (Exception, KeyboardInterrupt) as exc:
        report.update(error=repr(exc), failed=report.get('current'), current=None)
        save(STATE / 'result.json', report)
        raise
    passed = bool(report.get('start') and report.get('stop') and report.get('camera'))
    report.update(completed=True, finished=time.time(), inputs_camera_ok=passed)
    save(STATE / 'result.json', report)
    print(json.dumps(report, ensure_ascii=False))
    return passed


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--probe':
        sys.exit(probe(sys.argv[2]))
    main()
