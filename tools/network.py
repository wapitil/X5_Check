"""查询网络状态并切换 wlan0 的 IPv4 配置。"""

import ipaddress
import re
import shutil
import subprocess
import threading
import time

IFACE_DEFAULT = "wlan0"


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


def _ip_conflict(ip, iface):
    if shutil.which("arping"):
        try:
            r = subprocess.run(
                ["arping", "-I", iface, "-c", "2", "-w", "3", ip],
                capture_output=True, text=True, timeout=10,
            )
            return r.returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False
    try:
        r = subprocess.run(
            ["ping", "-c", "2", "-W", "2", ip],
            capture_output=True, text=True, timeout=8,
        )
        return r.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


class NetworkManager:
    """封装网络切换任务和轮询结果。"""

    def __init__(self):
        self.job = {"busy": False, "result": None}
        self.lock = threading.Lock()

    def _do_static_ip(self, conn, ip, prefix, gw, iface, hostname, port):
        time.sleep(3)
        nmcli("device", "disconnect", iface)
        code, out = nmcli("connection", "up", conn, timeout=30)
        new_ip, _ = _ip_prefix(iface)
        if code != 0 or new_ip != ip:
            nmcli("connection", "modify", conn, "ipv4.method", "auto")
            nmcli("connection", "up", conn, timeout=30)
            self.job.update(busy=False, result={
                "ok": False, "rolled_back": True,
                "error": f"切换后未生效（{out or '未拿到 IP'}），已自动回滚为 DHCP，请刷新本页重试",
            })
            return
        url = f"http://{hostname}:{port}" if hostname else f"http://{ip}:{port}"
        self.job.update(busy=False, result={
            "ok": True, "ip": ip, "url": url,
            "msg": f"固定 IP 已生效：{ip}/{prefix}（网关 {gw}）。以后开机就是它",
        })

    def apply_static(self, payload, iface, hostname, port):
        """校验并提交固定 IP，返回 (JSON 数据, HTTP 状态码)。"""
        with self.lock:
            if self.job["busy"]:
                return {"ok": False, "error": "正在切换中"}, 409
        state = net_state(iface)
        if not state["connected"] or not state["conn"]:
            return {"ok": False, "error": "板子还没连上网络，先跑 setup_wifi.sh 连上 WiFi"}, 400

        ip = str(payload.get("ip") or state["ip"]).strip()
        if not ip:
            return {"ok": False, "error": "没有填写要固定的 IP"}, 400
        try:
            iface_ip = ipaddress.ip_address(ip)
        except ValueError:
            return {"ok": False, "error": f"IP 格式不对: {ip}"}, 400

        gw = str(payload.get("gateway") or state["gateway"]).strip()
        if not gw:
            return {"ok": False, "error": "检测不到网关，请在页面里手动填网关"}, 400

        prefix = state["prefix"] or 24
        try:
            if ipaddress.ip_interface(f"{ip}/{prefix}").network \
                    != ipaddress.ip_interface(f"{gw}/{prefix}").network:
                if not payload.get("force"):
                    return {
                        "ok": False,
                        "error": f"{ip} 和网关 {gw} 不在同一网段（/{prefix}）。确认要这么配就带 force 重发",
                    }, 400
        except ValueError:
            return {"ok": False, "error": f"网关格式不对: {gw}"}, 400

        if ip != state["ip"] and _ip_conflict(ip, iface):
            return {"ok": False,
                    "error": f"{ip} 已有设备占用，换一个（建议选路由器 DHCP 池之外的地址）"}, 400

        code, out = nmcli("connection", "modify", state["conn"],
                          "ipv4.method", "manual",
                          "ipv4.addresses", f"{ip}/{prefix}",
                          "ipv4.gateway", gw,
                          "ipv4.dns", gw)
        if code != 0:
            return {"ok": False, "error": f"配置写入失败: {out}"}, 500

        with self.lock:
            self.job.update(busy=True, result=None)
        threading.Thread(
            target=self._do_static_ip,
            args=(state["conn"], str(iface_ip), prefix, gw, iface, hostname, port),
            daemon=True,
        ).start()
        return {"ok": True,
                "msg": "配置已提交，3 秒后切换。页面会断开几秒，稍后刷新查看结果"}, 200

    def apply_dhcp(self, iface):
        state = net_state(iface)
        if not state["connected"] or not state["conn"]:
            return {"ok": False, "error": "当前没有激活的网络连接"}, 400
        if state["method"] == "auto":
            return {"ok": True, "msg": "本来就是 DHCP，无需修改"}, 200

        with self.lock:
            if self.job["busy"]:
                return {"ok": False, "error": "正在切换中"}, 409
            self.job.update(busy=True, result=None)

        def _do():
            time.sleep(3)
            nmcli("device", "disconnect", iface)
            nmcli("connection", "modify", state["conn"], "ipv4.method", "auto")
            code, out = nmcli("connection", "up", state["conn"], timeout=30)
            if code == 0:
                self.job.update(busy=False, result={"ok": True, "msg": "已改回 DHCP"})
            else:
                self.job.update(busy=False, result={"ok": False, "error": f"切换失败: {out}"})

        threading.Thread(target=_do, daemon=True).start()
        return {"ok": True, "msg": "配置已提交，3 秒后切换，稍后刷新查看"}, 200
