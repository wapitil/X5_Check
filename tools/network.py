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
    nmcli("connection", "down", "x5-factory")
    nmcli("connection", "delete", "x5-factory")
    return nmcli(
        "connection", "add", "type", "wifi", "con-name", "x5-factory",
        "ifname", iface, "ssid", ssid,
        "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
        "connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
        "ipv4.method", "auto",
    )


def wait_factory(iface, timeout=35):
    nmcli("connection", "up", "x5-factory", timeout=min(25, timeout))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if net_state(iface)["conn"] == "x5-factory":
            return True
        time.sleep(0.5)
    return False


def setup_ap(iface, ssid, password, address="192.168.4.1/24"):
    if shutil.which("rfkill"):
        subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True)
    # 客户 WiFi 连接保持 autoconnect，会与热点争抢 wlan0；起热点前先清掉。
    nmcli("connection", "down", "x5-factory")
    nmcli("connection", "delete", "x5-factory")
    nmcli("connection", "down", "x5-ap")
    nmcli("connection", "delete", "x5-ap")
    code, out = nmcli(
        "connection", "add", "type", "wifi", "con-name", "x5-ap",
        "ifname", iface, "ssid", ssid, "wifi.mode", "ap",
        "wifi.band", "bg", "wifi.channel", "6",
        "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
        "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
        "ipv4.method", "shared", "ipv4.addresses", address,
        "connection.autoconnect", "no",
    )
    if code != 0:
        return False, out
    code, out = nmcli("connection", "up", "x5-ap", timeout=25)
    return code == 0, out
