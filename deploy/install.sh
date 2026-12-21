#!/bin/bash
set -euo pipefail
APP_DIR=$(cd "$(dirname "$0")/.." && pwd -P)
requested_port=${PORT:-}
PORT=${requested_port:-8088}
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
        echo "$label：端口 $port，未获取到局域网 IPv4，联网后运行 bash install.sh --status"
        return
    fi
    for ip in $ips; do
        echo "$label：http://$ip:$port"
    done
}
render_unit() {
    sed -e "s#__APP_DIR__#$APP_DIR#g" -e "s/^Environment=PORT=.*/Environment=PORT=$PORT/" "$APP_DIR/deploy/$1"
}
installed() {
    local unit
    for unit in "$boot" "$web"; do
        [[ $(systemctl is-enabled "$unit") == enabled ]] || return 1
        [[ $(systemctl show "$unit" -p LoadState --value) == loaded ]] || return 1
        [[ $(systemctl show "$unit" -p FragmentPath --value) == "$units/$unit" ]] || return 1
        [[ $(systemctl show "$unit" -p NeedDaemonReload --value) == no ]] || return 1
        [[ -z $(systemctl show "$unit" -p DropInPaths --value) ]] || return 1
        render_unit "$unit" | cmp -s - "$units/$unit" || return 1
    done
}
[[ $# -le 1 ]] || exit 2
if (( $# == 0 )); then
    if [[ -z $requested_port && -f $units/$web ]]; then
        PORT=$(web_port)
    fi
    if [[ $PORT =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 && $APP_DIR =~ ^/[a-zA-Z0-9_./-]+$ ]] && installed; then
        set -- --start
    elif systemctl is-active --quiet "$web"; then
        echo '网页运行中，服务配置或启用状态不匹配，未改动。请用 bash install.sh --status 检查。' >&2
        exit 1
    fi
fi
case ${1:-install} in
    install|--no-deps|--deps-only|--status|--start|--restart) echo 'RDK X5 出厂检测及调试工具' ;;
esac
case ${1:-install} in
    --start|--restart)
        if [[ $1 == --restart ]] || ! systemctl is-active --quiet "$web"; then
            ctl "${1#--}" "$web"
        fi
        port=$(web_port)
        for _ in {1..30}; do
            pid=$(systemctl show "$web" -p MainPID --value)
            if [[ $pid != 0 ]] && /usr/bin/python3 - "$port" "$pid" "$APP_DIR" <<'PY'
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
                show_urls "$port" '网页正在运行（与磁盘版本不同）'
                echo '如需加载当前文件，请在空闲时执行 bash install.sh --restart' >&2
                exit 1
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
    *) echo '用法：bash install.sh [--deps-only|--no-deps|--start|--restart|--stop|--status|--disable|--uninstall]'; exit 2 ;;
esac
if [[ ${1:-} != --no-deps ]]; then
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
    [[ ${1:-} != --deps-only ]] || exit 0
fi
[[ $PORT =~ ^[1-9][0-9]{0,4}$ && $PORT -le 65535 && $APP_DIR =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo '请检查端口和项目路径'; exit 2; }
for unit in "$web" "$boot"; do
    render_unit "$unit" | "${sudo_cmd[@]}" tee "$units/$unit" >/dev/null
done
ctl daemon-reload
ctl enable "$boot" "$web"
echo '已启用开机自检和网页，本次未启动。制作母卡请到此为止。'
echo '现在使用网页，请再次执行 bash install.sh。'
