#!/usr/bin/env python3
"""开机流程：未出厂时拉起检测热点；配网后验证客户 WiFi 并写入通过标记。"""
from pathlib import Path
import json
import shutil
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
    sys.exit(main())
