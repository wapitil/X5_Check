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
[[ $# -le 1 ]] || exit 2
case ${1:-install} in
    --start|--restart)
        ctl "${1#--}" "$web"
        port=$(systemctl show "$web" -p Environment --value | tr ' ' '\n' | sed -n 's/^PORT=//p')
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
                echo "网页已就绪，端口 $port；本机地址：$(hostname -I)"
                exit 0
            fi
            sleep 0.5
        done
        echo '未确认网页就绪，请检查 journalctl -u x5-check' >&2; exit 1 ;;
    --stop) ctl stop "$web"; exit 0 ;;
    --disable) ctl disable --now "$web"; exit 0 ;;
    --status) systemctl show "$boot" "$web" -p Id -p ActiveState -p Result -p UnitFileState; exit 0 ;;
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
echo "已启用开机自检和网页（端口 $PORT）。下次开机先自检，已有完成标记则跳过；网页自动启动。"
echo '仅本次停止网页：bash deploy/install.sh --stop；停用自启：--disable；手动管理：--start / --restart / --status'
