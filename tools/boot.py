#!/usr/bin/env python3
"""开机流程：未出厂时拉起检测热点；配网后验证客户 WiFi 并写入通过标记。"""
from pathlib import Path
import json
import os
import shutil
import fcntl
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import network
from tools.selfcheck import (ALARM, BLUE, GREEN, PASSED, PENDING, RED, STATE,
                             light, save)


def gpio_setup():
    try:
        import Hobot.GPIO as gpio
    except ImportError:
        return None
    gpio.setwarnings(False)
    gpio.setmode(gpio.BOARD)
    for pin in (RED, GREEN, BLUE, ALARM):
        off = gpio.LOW if pin == ALARM else gpio.HIGH
        gpio.setup(pin, gpio.OUT, initial=off)
        gpio.output(pin, off)
    return gpio


def flash(gpio, pin, times, on=0.35, off=0.3):
    if gpio is None:
        return
    for _ in range(times):
        light(gpio, pin, on)
        time.sleep(off)


def beep(gpio, seconds=0.35):
    if gpio is None:
        return
    try:
        gpio.output(ALARM, gpio.HIGH)
        time.sleep(seconds)
    finally:
        gpio.output(ALARM, gpio.LOW)


MODE = STATE / 'network-mode.json'


def mode_state():
    return json.loads(MODE.read_text()) if MODE.exists() else {}


def prepare(mode, install=False, verify=False):
    STATE.mkdir(parents=True, exist_ok=True)
    if PASSED.exists() or PENDING.exists():
        return
    uuid = network.select_mode(mode, install=install, verify=verify)
    if verify:
        save(PENDING, {'uuid': uuid})
    else:
        save(MODE, {'mode': mode, 'uuid': uuid})


def prepare_master():
    """调用方持有设备锁；仅重置检测记录，不重建网络连接。"""
    STATE.mkdir(parents=True, exist_ok=True)
    records = (STATE / 'result.json', STATE / 'test.jpg', PENDING, PASSED)
    for path in records:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f'记录路径异常：{path.name}')
    ap = network.ensure_ap(network.IFACE_DEFAULT)
    ssid = network.read_conf().get('FACTORY_SSID') or 'WXKJ-5G'
    wifi = network.saved_wifi('', ssid)
    factory = network.profile('x5-factory')
    if factory and network.nmcli('-g', '802-11-wireless.ssid', 'connection', 'show',
                                 'uuid', factory) == (0, ssid):
        wifi = factory
    if not wifi:
        raise RuntimeError('请先在系统中保存客户 WiFi，再制作母卡')
    subprocess.run(['/usr/bin/systemctl', 'enable', 'NetworkManager.service', 'x5-check.service'],
                   check=True, timeout=15)
    network.change('modify', 'uuid', ap, 'connection.autoconnect', 'yes',
                   'connection.autoconnect-priority', '999')
    network.change('modify', 'uuid', wifi, 'connection.autoconnect', 'no')
    save(MODE, {'mode': 'ap', 'uuid': wifi})
    for path in records:
        path.unlink(missing_ok=True)
    fd = os.open(STATE, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def master_console():
    if os.geteuid() or not sys.stdin.isatty():
        raise SystemExit('需要本机管理员交互终端')
    with open('/run/x5-check.lock', 'a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if input('清除出厂标记、待验证标记、检测报告、测试照并重启进入 AP 模式。输入 MASTER 确认：') != 'MASTER':
            return 1
        prepare_master()
        subprocess.run(['/usr/bin/systemctl', '--no-block', 'reboot'], check=True)
    return 0


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    if PASSED.exists():
        return 0
    iface = network.IFACE_DEFAULT
    state = mode_state()
    if not PENDING.exists() and state.get('mode') == 'wifi':
        return 0
    gpio = gpio_setup() if PENDING.exists() else None
    try:
        if PENDING.exists():
            pending = json.loads(PENDING.read_text())
            expected = pending.get('uuid') if isinstance(pending, dict) else network.profile('x5-factory')
            if network.wait_factory(iface, expected):
                save(PASSED, time.time())
                PENDING.unlink(missing_ok=True)
                flash(gpio, GREEN, 3)
                return 0
            if gpio is not None:
                light(gpio, RED, 5)
                beep(gpio)
            network.select_mode('ap')
            save(MODE, {'mode': 'ap'})
            PENDING.unlink(missing_ok=True)
        if not shutil.which('dnsmasq'):
            print('警告：系统没有 dnsmasq，热点可能连上但分不到 IP', file=sys.stderr, flush=True)
        ok, out = network.setup_ap(iface)
        if not ok:
            print('检测热点启动失败：', out, file=sys.stderr, flush=True)
            return 1
        print('检测热点已启动：', network.hotspot_name(),
              '地址', network.net_state(iface)['ip'], flush=True)
        return 0
    finally:
        if gpio is not None:
            try:
                gpio.cleanup()
            except Exception:
                pass


if __name__ == '__main__':
    if sys.argv[1:] == ['--master']:
        sys.exit(master_console())
    sys.exit(main())
