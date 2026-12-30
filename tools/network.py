"""查询网络状态，配置检测热点与出厂 WiFi。"""

from pathlib import Path
import re
import shutil
import subprocess
import time

IFACE_DEFAULT = "wlan0"
CONF_PATH = Path(__file__).resolve().parent.parent / 'deploy/factory_wifi.conf'


def nmcli(*args, timeout=12):
    try:
        r = subprocess.run(
            ["nmcli", *args], capture_output=True, text=True, timeout=timeout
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
        conf[key.strip()] = value.strip().strip('"').strip("'")
    return conf


def configure_factory(iface, ssid, password):
    if nmcli('connection', 'show', 'id', 'x5-factory')[0] == 0:
        return nmcli('connection', 'modify', 'id', 'x5-factory',
                     'connection.interface-name', iface, 'wifi.ssid', ssid,
                     'wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', password,
                     'connection.autoconnect', 'yes', 'connection.autoconnect-priority', '100',
                     'ipv4.method', 'auto')
    return nmcli(
        "connection", "add", "type", "wifi", "con-name", "x5-factory",
        "ifname", iface, "ssid", ssid,
        "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
        "connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
        "ipv4.method", "auto",
    )


def wait_factory(iface, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code, name = nmcli('-g', 'GENERAL.CONNECTION', 'device', 'show', iface, timeout=3)
        if not code and name == 'x5-factory' and _ip_prefix(iface)[0]:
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


def setup_ap(iface, ssid, password, address="192.168.4.1/24"):
    if shutil.which("rfkill"):
        subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True)
    if nmcli('connection', 'show', 'id', 'x5-ap')[0] == 0:
        args = ('modify', 'id', 'x5-ap', 'connection.interface-name', iface, 'wifi.ssid', ssid)
    else:
        args = ('add', 'type', 'wifi', 'con-name', 'x5-ap', 'ifname', iface, 'ssid', ssid)
    code, _ = nmcli('connection', *args, 'wifi.mode', 'ap', 'wifi.band', 'bg',
                    'wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', password,
                    'ipv4.method', 'shared', 'ipv4.addresses', address,
                    'connection.autoconnect', 'no')
    if code:
        return False, '无法保存检测热点配置'
    code, out = nmcli('connection', 'up', 'id', 'x5-ap', 'ifname', iface, timeout=30)
    return code == 0, out
