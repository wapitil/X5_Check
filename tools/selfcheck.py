"""首次开机自检；完成与检测结果分开记录。"""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

STATE = Path('/var/lib/x5-check')
DONE = STATE / 'completed'
RED, GREEN, BLUE, ALARM = 11, 13, 19, 15


def save(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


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
                    return 0
        return 1
    finally:
        cap.release()


def camera():
    # 用独立进程限制驱动打开和取帧的等待时间，允许 USB 延迟枚举。
    deadline = time.monotonic() + 24
    while time.monotonic() < deadline:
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
    return None


def light(gpio, pin, seconds):
    try:
        gpio.output(pin, gpio.LOW)
        time.sleep(seconds)
    finally:
        gpio.output(pin, gpio.HIGH)


def changed(gpio, pin):
    initial = gpio.input(pin)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if gpio.input(pin) != initial:
            return True
        time.sleep(0.05)
    return False


def run(report):
    import Hobot.GPIO as gpio
    import cv2  # 提前发现缺失的依赖，避免误记为相机未通过
    gpio.setwarnings(False)
    gpio.setmode(gpio.BOARD)
    try:
        for pin in (RED, GREEN, BLUE):
            gpio.setup(pin, gpio.OUT, initial=gpio.HIGH)
        gpio.setup(ALARM, gpio.OUT, initial=gpio.LOW)
        for pin in (3, 5):
            gpio.setup(pin, gpio.IN)
        for pin in (RED, GREEN, BLUE):
            light(gpio, pin, 3)
        report['rgb'] = '已演示（无回读）'
        time.sleep(1)
        try:
            gpio.output(ALARM, gpio.HIGH)
            time.sleep(0.8)
        finally:
            gpio.output(ALARM, gpio.LOW)
        report['alarm'] = '已输出（无回读）'
        time.sleep(1)
        for name, pin in [('start', 3), ('stop', 5)]:
            print('等待光电变化', name, flush=True)
            report[name] = changed(gpio, pin)
            if report[name]:
                light(gpio, GREEN, 1)
            else:
                time.sleep(1)
        report['camera'] = camera()
        for _ in range(3):
            light(gpio, GREEN if report['camera'] else RED, 0.25)
            time.sleep(0.25)
    finally:
        gpio.cleanup()


def interrupt(signum, frame):
    raise InterruptedError('自检停止')


def main():
    with open('/run/x5-check.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if DONE.exists():
            return
        signal.signal(signal.SIGTERM, interrupt)
        run_round()


def run_round():
    """调用方持有设备锁。手动检测不受开机标记限制。"""
    STATE.mkdir(parents=True, exist_ok=True)
    report = {'completed': False, 'started': time.time()}
    save(STATE / 'result.json', report)
    try:
        run(report)
    except (Exception, KeyboardInterrupt) as exc:
        report['error'] = repr(exc)
        save(STATE / 'result.json', report)
        raise
    report.update(completed=True, finished=time.time(),
                  inputs_camera_ok=bool(report['start'] and report['stop'] and report['camera']))
    save(STATE / 'result.json', report)
    print(json.dumps(report, ensure_ascii=False))
    save(DONE, report['finished'])


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--probe':
        sys.exit(probe(sys.argv[2]))
    main()
