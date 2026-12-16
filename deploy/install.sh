#!/bin/bash
set -euo pipefail
APP_DIR=$(cd "$(dirname "$0")/.." && pwd -P)
PORT=${PORT:-8088}
web=x5-check.service
boot=x5-selfcheck.service
units=/etc/systemd/system
sudo_cmd=()
if (( EUID != 0 )); then sudo_cmd=(sudo); fi
ctl() { "${sudo_cmd[@]}" systemctl "$@"; }
web_port() {
    local env
    env=$(systemctl show "$web" -p Environment --value) || return 1
    if [[ " $env " =~ [[:space:]]PORT=([1-9][0-9]{0,4})[[:space:]] && ${BASH_REMATCH[1]} -le 65535 ]]; then
        echo "${BASH_REMATCH[1]}"
    else
        echo '无法读取已安装网页服务的有效 PORT，未生成地址。' >&2
        return 1
    fi
}
show_urls() {
    local port=$1 label=$2 ips ip
    ips=$(ip -4 -o addr show up scope global 2>/dev/null | awk '{split($4,a,"/"); if (!seen[a[1]]++) print a[1]}') || ips=''
    if [[ -z $ips ]]; then
        echo "$label：端口 $port，未获取到局域网 IPv4，联网后运行 bash deploy/install.sh --status"
        return
    fi
    for ip in $ips; do
        echo "$label：http://$ip:$port"
    done
}
[[ $# -le 1 ]] || exit 2
case ${1:-install} in
    install|--no-deps|--deps-only|--status|--start|--restart) echo 'RDK X5 出厂检测及调试工具' ;;
esac
case ${1:-install} in
    --start|--restart)
        ctl "${1#--}" "$web"
        port=$(web_port)
        for _ in {1..30}; do
            pid=$(systemctl show "$web" -p MainPID --value)
            if [[ $pid != 0 ]] && /usr/bin/python3 - "$port" "$pid" "$APP_DIR" <<'PY'
import hashlib, http.client, json, pathlib, sys
port, pid, root = sys.argv[1:]
files = ['first_run.py', 'tools/templates/portal.html', 'tools/templates/mesh.html']
build = hashlib.sha256(b''.join((pathlib.Path(root)/p).read_bytes() for p in files)).hexdigest()[:12]
try:
    conn = http.client.HTTPConnection('127.0.0.1', int(port), timeout=1)
    conn.request('GET', '/api/version')
    data = json.loads(conn.getresponse().read(2048))
    sys.exit(0 if data.get('pid') == int(pid) and data.get('build') == build else 1)
except (OSError, ValueError, http.client.HTTPException):
    sys.exit(1)
PY
            then
                show_urls "$port" '网页已就绪'
                exit 0
            fi
            sleep 0.5
        done
        show_urls "$port" '预计地址（未确认就绪）'
        echo '未确认网页就绪，请检查 journalctl -u x5-check' >&2; exit 1 ;;
    --stop) ctl stop "$web"; exit 0 ;;
    --disable) ctl disable --now "$web"; exit 0 ;;
    --status)
        systemctl show "$boot" "$web" -p Id -p ActiveState -p Result -p UnitFileState
        port=$(web_port)
        if systemctl is-active --quiet "$web"; then
            show_urls "$port" '服务已运行，配置地址'
        else
            show_urls "$port" '预计地址（服务未运行）'
        fi
        exit 0 ;;
    --uninstall)
        ctl disable --now "$boot" "$web"
        "${sudo_cmd[@]}" rm -f "$units/$boot" "$units/$web"
        ctl daemon-reload; exit 0 ;;
    --no-deps|--deps-only|install) ;;
    *) echo '用法：bash deploy/install.sh [--deps-only|--no-deps|--start|--restart|--stop|--status|--disable|--uninstall]'; exit 2 ;;
esac
if [[ ${1:-} != --no-deps ]]; then
    "${sudo_cmd[@]}" apt-get install -y --no-install-recommends python3 python3-flask python3-opencv python3-numpy v4l-utils
    "${sudo_cmd[@]}" /usr/bin/python3 -c 'import cv2, flask, numpy, Hobot.GPIO'
    [[ ${1:-} != --deps-only ]] || exit 0
fi
[[ $PORT =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 && $APP_DIR =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo '请检查端口和项目路径'; exit 2; }
if [[ $(systemctl show "$web" -p LoadState --value) != not-found ]]; then
    ctl disable --now "$web"
fi
for unit in "$web" "$boot"; do
    sed -e "s#__APP_DIR__#$APP_DIR#g" -e "s/^Environment=PORT=.*/Environment=PORT=$PORT/" \
        "$APP_DIR/deploy/$unit" | "${sudo_cmd[@]}" tee "$units/$unit" >/dev/null
done
ctl daemon-reload
ctl enable "$boot" "$web"
echo '已启用开机自检和网页。下次开机先自检，已有完成标记则跳过；网页自动启动。'
port=$(web_port)
show_urls "$port" '预计地址（下次开机，按当前 IP）'
echo '仅本次停止网页：bash deploy/install.sh --stop；停用自启：--disable；手动管理：--start / --restart / --status'
