#!/bin/bash
set -euo pipefail
APP_DIR=$(cd "$(dirname "$0")/.." && pwd -P)
web=x5-check.service
boot=x5-boot.service
old=x5-selfcheck.service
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
        echo '未获取到局域网 IPv4，以下地址仅限本机使用。'
        ips=127.0.0.1
    fi
    for ip in $ips; do
        echo "$label：http://$ip:$port$suffix"
    done
}
render_unit() {
    sed -e "s#__APP_DIR__#$APP_DIR#g" -e "s/^Environment=PORT=.*/Environment=PORT=$PORT/" "$APP_DIR/deploy/$1"
}
[[ $# -le 1 ]] || exit 2
suffix=/
case ${1:-install} in
    --check)
        exec "${sudo_cmd[@]}" /usr/bin/python3 -u "$APP_DIR/tools/selfcheck.py" ;;
    --camera|--start|--restart)
        if [[ $1 == --camera ]]; then suffix=/camera; fi
        if [[ $(systemctl show "$web" -p WorkingDirectory --value) != "$APP_DIR" ]]; then
            echo '请先在当前项目目录执行 bash install.sh 安装服务。' >&2
            exit 1
        fi
        if [[ $1 == --restart ]]; then
            ctl restart "$web"
        elif ! systemctl is-active --quiet "$web"; then
            ctl start "$web"
        fi
        port=$(web_port)
        for _ in {1..30}; do
            pid=$(systemctl show "$web" -p MainPID --value)
            if [[ $pid != 0 ]] && /usr/bin/python3 -I - "$port" "$pid" "$APP_DIR" <<'PY'
import hashlib, http.client, json, pathlib, sys
port, pid, root = sys.argv[1:]
files = ['first_run.py', 'tools/templates/portal.html']
build = hashlib.sha256(b''.join((pathlib.Path(root)/p).read_bytes() for p in files)).hexdigest()[:12]
try:
    conn = http.client.HTTPConnection('127.0.0.1', int(port), timeout=1)
    conn.request('GET', '/api/version')
    response = conn.getresponse()
    data = json.loads(response.read(2048))
    if response.status != 200 or not isinstance(data, dict) or data.get('pid') != int(pid) or not data.get('build'):
        sys.exit(1)
    sys.exit(0 if data['build'] == build else 3)
except (OSError, ValueError, http.client.HTTPException):
    sys.exit(1)
PY
            then
                show_urls "$port" '网页已就绪'
                exit 0
            elif [[ $? == 3 ]]; then
                echo '网页仍在使用旧版本，请在空闲时执行 bash install.sh --restart' >&2
                exit 1
            fi
            if systemctl is-failed --quiet "$web"; then break; fi
            sleep 0.5
        done
        echo '未确认网页就绪，请检查 journalctl -u x5-check' >&2; exit 1 ;;
    --stop) ctl stop "$web"; exit 0 ;;
    --disable) ctl disable --now "$web"; exit 0 ;;
    --status)
        systemctl show "$boot" "$web" -p Id -p ActiveState -p Result -p UnitFileState
        if systemctl is-active --quiet "$web"; then
            port=$(web_port)
            show_urls "$port" '服务已运行，配置地址'
        fi
        exit 0 ;;
    --uninstall)
        ctl disable --now "$boot" "$web" 2>/dev/null || true
        "${sudo_cmd[@]}" rm -f "$units/$boot" "$units/$web" "$units/$old"
        ctl daemon-reload; exit 0 ;;
    install) ;;
    *) echo '用法：bash install.sh [--check|--camera|--start|--restart|--stop|--status|--disable|--uninstall]'; exit 2 ;;
esac
if [[ ! -x /usr/bin/python3 ]]; then
    "${sudo_cmd[@]}" apt-get install -y --no-install-recommends python3
fi
missing=()
for pair in flask:python3-flask cv2:python3-opencv numpy:python3-numpy; do
    "${sudo_cmd[@]}" /usr/bin/python3 -I -c "import ${pair%%:*}" 2>/dev/null || missing+=("${pair#*:}")
done
command -v v4l2-ctl >/dev/null || missing+=(v4l-utils)
command -v ffmpeg >/dev/null || missing+=(ffmpeg)
if (( ${#missing[@]} )); then
    "${sudo_cmd[@]}" apt-get install -y --no-install-recommends "${missing[@]}"
fi
"${sudo_cmd[@]}" /usr/bin/python3 -I -c 'import cv2, flask, numpy, Hobot.GPIO'
if [[ -z ${PORT:-} && -f $units/$web ]]; then PORT=$(web_port); fi
PORT=${PORT:-8088}
[[ $PORT =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 && $APP_DIR =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo '请检查端口和项目路径'; exit 2; }
reload=0
if [[ -e $units/$old ]]; then
    ctl disable --now "$old" 2>/dev/null || true
    "${sudo_cmd[@]}" rm -f "$units/$old"
    reload=1
fi
for unit in "$web" "$boot"; do
    if ! render_unit "$unit" | cmp -s - "$units/$unit"; then
        render_unit "$unit" | "${sudo_cmd[@]}" tee "$units/$unit" >/dev/null
        reload=1
    elif [[ $(systemctl show "$unit" -p NeedDaemonReload --value) == yes ]]; then
        reload=1
    fi
done
if (( reload )); then ctl daemon-reload; fi
if [[ ! -e $APP_DIR/deploy/factory_wifi.conf ]]; then
    install -m 600 "$APP_DIR/deploy/factory_wifi.conf.example" "$APP_DIR/deploy/factory_wifi.conf"
fi
ctl enable --now NetworkManager.service
(
    cd "$APP_DIR"
    "${sudo_cmd[@]}" /usr/bin/python3 -c 'from tools.boot import prepare, mode_state; prepare(mode_state().get("mode", "ap"), install=True)'
)
for unit in "$boot" "$web"; do
    if [[ $(systemctl is-enabled "$unit") != enabled ]]; then ctl enable "$unit"; fi
done
echo '已启用开机检测模式。出厂后写入 passed-v2 则跳过检测与网页，仅自动连接 WiFi。'
echo '单次自检：bash install.sh --check    临时相机：bash install.sh --camera'
