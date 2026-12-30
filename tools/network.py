"""查询网络状态，配置检测热点与出厂 WiFi。"""

from ipaddress import IPv4Address
import re
import shutil
import subprocess
import time

IFACE_DEFAULT = "wlan0"
CUSTOMER_PROFILE = 'WXKJ-5G'


def nmcli(*args, timeout=12):
    import os
    try:
        r = subprocess.run(
            ["nmcli", *args], capture_output=True, text=True, timeout=timeout,
            env=dict(os.environ, LC_ALL='C')
        )
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except (subprocess.SubprocessError, OSError) as error:
        return -1, str(error)


def _ip_prefix(iface):
    try:
        r = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "dev", iface],
            capture_output=True, text=True, timeout=3,
        )
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", r.stdout)
        if m:
            return m.group(1), int(m.group(2))
    except (subprocess.SubprocessError, OSError):
        pass
    return "", 24


def net_state(iface):
    conn = ""
    code, out = nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 4 and parts[0] == iface and parts[2] == "connected":
            conn = parts[3]
            break
    ip, prefix = _ip_prefix(iface)
    _, gw_out = nmcli("-g", "IP4.GATEWAY", "device", "show", iface)
    gateway = gw_out.splitlines()[0].strip() if gw_out else ""
    method = ""
    if conn:
        _, m_out = nmcli("-g", "ipv4.method", "connection", "show", conn)
        method = m_out.strip()
    return {
        "iface": iface,
        "connected": bool(conn),
        "conn": conn,
        "ip": ip,
        "prefix": prefix,
        "gateway": gateway,
        "method": method,
    }


def wifi_ssid(uuid):
    if not uuid:
        return ''
    code, ssid = nmcli('-e', 'no', '-g', '802-11-wireless.ssid', 'connection', 'show', 'uuid', uuid, timeout=3)
    return ssid if not code else ''


def profile(name):
    code, listing = nmcli('-t', '-f', 'UUID,NAME', 'connection', 'show')
    if code:
        raise RuntimeError('无法读取系统网络连接')
    matches = [line.partition(':')[0] for line in listing.splitlines() if line.partition(':')[2] == name]
    if not matches:
        return ''
    rows = '\n'.join(matches)
    if code or not re.fullmatch(r'[0-9a-fA-F-]{36}', rows):
        raise RuntimeError(f'无法唯一确定连接 {name}，请检查 NetworkManager')
    return rows


def change(*args):
    if nmcli('connection', *args)[0]:
        raise RuntimeError('无法保存网络连接，请检查系统网络配置和密码格式')


def hotspot_name():
    code, name = nmcli('-g', '802-11-wireless.ssid', 'connection', 'show', 'id', 'x5-ap')
    return name if not code else 'X5-CHECK'


def ensure_ap(iface, prompt=False):
    uuid = profile('x5-ap')
    if uuid:
        if nmcli('-g', '802-11-wireless.mode', 'connection', 'show', 'uuid', uuid) != (0, 'ap'):
            raise RuntimeError('x5-ap 已被非热点连接占用')
        return uuid
    if not prompt:
        raise RuntimeError('未初始化检测热点，请先安装服务')
    from getpass import getpass
    password = getpass('首次设置 X5-CHECK 热点密码（8–63 字节）：')
    if not 8 <= len(password.encode()) <= 63:
        raise RuntimeError('热点密码长度不正确')
    change('add', 'type', 'wifi', 'con-name', 'x5-ap', 'ifname', iface,
           'ssid', 'X5-CHECK', 'wifi.mode', 'ap', 'wifi.band', 'bg',
           'wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', password,
           'ipv4.method', 'shared', 'ipv4.addresses', '192.168.4.1/24',
           'connection.autoconnect', 'no')
    return profile('x5-ap')


def select_mode(mode, install=False, require_wifi=False):
    ap = ensure_ap(IFACE_DEFAULT, prompt=install)
    wifi = profile(CUSTOMER_PROFILE)
    ssid = wifi_ssid(wifi)
    if wifi:
        code, kind = nmcli('-g', '802-11-wireless.mode', 'connection', 'show', 'uuid', wifi)
        if code or kind not in ('', 'infrastructure') or not ssid:
            wifi = ssid = ''
    if (mode == 'wifi' or require_wifi) and not wifi:
        raise RuntimeError(f'请先在系统中保存名为 {CUSTOMER_PROFILE} 的客户 WiFi 连接')
    if wifi:
        change('modify', 'uuid', wifi, 'connection.autoconnect', 'yes' if mode == 'wifi' else 'no',
               'connection.autoconnect-priority', '999')
        legacy = profile('x5-factory')
        if legacy and legacy != wifi and wifi_ssid(legacy) == ssid:
            change('modify', 'uuid', legacy, 'connection.autoconnect', 'no')
    change('modify', 'uuid', ap, 'connection.autoconnect', 'yes' if mode == 'ap' else 'no',
           'connection.autoconnect-priority', '999')
    return wifi, ssid


def wait_factory(iface, expected, timeout=35):
    deadline = time.monotonic() + timeout
    reason = '尚未连接'
    while time.monotonic() < deadline:
        code, status = nmcli('-g', 'GENERAL.STATE', 'device', 'show', iface, timeout=3)
        reason = f'设备状态={status}'
        if not code and status.split()[:1] == ['100']:
            kind, _ = current_wifi(iface)
            code, rows = nmcli('-t', '-e', 'no', '-f', 'IN-USE,SSID', 'device', 'wifi',
                               'list', 'ifname', iface, '--rescan', 'no', timeout=3)
            actual = next((line[2:] for line in rows.splitlines() if line.startswith('*:')), '')
            ip = _ip_prefix(iface)[0]
            reason = f'模式={kind} 实际SSID={actual!r} IPv4={ip} 查询状态={code}'
            if not code and kind == 'wifi' and expected and actual == expected and ip:
                addr = IPv4Address(ip)
                if not (addr.is_link_local or addr.is_loopback or addr.is_unspecified or addr.is_multicast or addr.is_reserved):
                    print(f'出厂 WiFi 验证通过：{reason}', flush=True)
                    return True
        time.sleep(0.5)
    print(f'出厂 WiFi 验证超时：目标SSID={expected!r} {reason}', flush=True)
    return False


def current_wifi(iface):
    code, rows = nmcli('-t', '-f', 'UUID,DEVICE', 'connection', 'show', '--active', timeout=3)
    uuid = next((row.partition(':')[0] for row in rows.splitlines()
                 if row.partition(':')[2] == iface), '')
    if code or not re.fullmatch(r'[0-9a-fA-F-]{36}', uuid):
        return '', ''
    code, mode = nmcli('-g', '802-11-wireless.mode', 'connection', 'show', 'uuid', uuid)
    if code:
        return '', ''
    return ('ap' if mode == 'ap' else 'wifi'), uuid


def setup_ap(iface):
    if shutil.which("rfkill"):
        subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True)
    uuid = ensure_ap(iface)
    if current_wifi(iface) == ('ap', uuid) and _ip_prefix(iface)[0]:
        return True, ''
    code, out = nmcli('connection', 'up', 'uuid', uuid, 'ifname', iface, timeout=30)
    return code == 0, out
