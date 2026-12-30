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


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    if PASSED.exists():
        return 0
    conf = network.read_conf()
    iface = conf.get('WIFI_IFACE', 'wlan0')
    state = mode_state()
    if not PENDING.exists() and state.get('mode') == 'wifi':
        uuid = network.saved_wifi(state.get('uuid'), conf.get('FACTORY_SSID'))
        if not uuid:
            print('未找到原 WiFi 连接', file=sys.stderr)
            return 1
        if network.current_wifi(iface) == ('wifi', uuid):
            return 0
        code, _ = network.nmcli('connection', 'up', 'uuid', uuid, 'ifname', iface, timeout=35)
        return int(code != 0)
    gpio = gpio_setup() if PENDING.exists() else None
    try:
        if PENDING.exists():
            if network.wait_factory(iface):
                save(PASSED, time.time())
                PENDING.unlink(missing_ok=True)
                flash(gpio, GREEN, 3)
                return 0
            if gpio is not None:
                light(gpio, RED, 5)
                beep(gpio)
            save(MODE, dict(state, mode='ap'))
            PENDING.unlink(missing_ok=True)
        if not state.get('uuid'):
            kind, uuid = network.current_wifi(iface)
            if kind == 'wifi':
                save(MODE, {'mode': 'ap', 'uuid': uuid})
        if not shutil.which('dnsmasq'):
            print('警告：系统没有 dnsmasq，热点可能连上但分不到 IP', file=sys.stderr, flush=True)
        ok, out = network.setup_ap(iface, conf.get('AP_SSID', 'X5-CHECK'), conf.get('AP_PASSWORD', ''))
        if not ok:
            print('检测热点启动失败：', out, file=sys.stderr, flush=True)
            return 1
        print('检测热点已启动：', conf.get('AP_SSID', 'X5-CHECK'),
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
