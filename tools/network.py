"""查询网络状态，配置检测热点与出厂 WiFi。"""

from pathlib import Path
import re
import shutil
import subprocess
import time

IFACE_DEFAULT = "wlan0"
CONF_PATH = Path(__file__).resolve().parent.parent / 'deploy/factory_wifi.conf'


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


def read_conf():
    conf = {}
    try:
        lines = CONF_PATH.read_text(encoding='utf-8').splitlines()
    except OSError:
        return conf
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key.strip() in ('FACTORY_SSID', 'FACTORY_PASSWORD'):
            conf[key.strip()] = value.strip()
    return conf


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


def customer(conf, refresh=False):
    ssid = conf.get('FACTORY_SSID', '')
    password = conf.get('FACTORY_PASSWORD', '')
    if not ssid:
        raise RuntimeError('未配置客户 WiFi 名称')
    uuid = profile('x5-factory')
    if password and (not uuid or refresh):
        args = ('modify', 'uuid', uuid, 'wifi.ssid', ssid) if uuid else (
            'add', 'type', 'wifi', 'con-name', 'x5-factory', 'ifname', IFACE_DEFAULT,
            'ssid', ssid, 'connection.autoconnect', 'no')
        change(*args, 'wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', password,
               'connection.autoconnect-priority', '999', 'ipv4.method', 'auto')
        return profile('x5-factory')
    if uuid and nmcli('-g', '802-11-wireless.ssid', 'connection', 'show', 'uuid', uuid) == (0, ssid):
        return uuid
    return saved_wifi('', ssid)


def select_mode(mode, install=False, verify=False):
    conf = read_conf()
    ap = ensure_ap(IFACE_DEFAULT, prompt=install)
    wifi = customer(conf, refresh=install or verify)
    if mode == 'wifi' and not wifi:
        raise RuntimeError('未保存客户 WiFi，请填写 factory_wifi.conf 后重试')
    if wifi:
        change('modify', 'uuid', wifi, 'connection.autoconnect', 'yes' if mode == 'wifi' else 'no',
               'connection.autoconnect-priority', '999')
    change('modify', 'uuid', ap, 'connection.autoconnect', 'yes' if mode == 'ap' else 'no',
           'connection.autoconnect-priority', '999')
    return wifi


def wait_factory(iface, expected, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code, status = nmcli('-g', 'GENERAL.STATE', 'device', 'show', iface, timeout=3)
        if not code and status.startswith('100 ') and expected and current_wifi(iface) == ('wifi', expected) and _ip_prefix(iface)[0]:
            return True
        time.sleep(0.5)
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


def saved_wifi(uuid, ssid):
    code, rows = nmcli('-t', '-f', 'UUID,TYPE', 'connection', 'show')
    if code:
        return ''
    fallback = ''
    for row in rows.splitlines():
        key, _, kind = row.partition(':')
        if kind not in ('wifi', '802-11-wireless'):
            continue
        code, mode = nmcli('-g', '802-11-wireless.mode', 'connection', 'show', 'uuid', key)
        if code or mode not in ('', 'infrastructure'):
            continue
        if key == uuid:
            return key
        if ssid and nmcli('-g', '802-11-wireless.ssid', 'connection', 'show', 'uuid', key) == (0, ssid):
            fallback = key
    return fallback


def setup_ap(iface):
    if shutil.which("rfkill"):
        subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True)
    uuid = ensure_ap(iface)
    if current_wifi(iface) == ('ap', uuid) and _ip_prefix(iface)[0]:
        return True, ''
    code, out = nmcli('connection', 'up', 'uuid', uuid, 'ifname', iface, timeout=30)
    return code == 0, out
