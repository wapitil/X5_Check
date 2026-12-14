#!/bin/bash
# 一键安装：补齐依赖 + 装成开机服务。
#   bash deploy/install.sh                  # 装依赖并注册服务（默认 8088）
#   PORT=8090 bash deploy/install.sh        # 换端口
#   bash deploy/install.sh --deps-only      # 只补依赖，不碰服务
#   bash deploy/install.sh --no-deps        # 只装服务，跳过依赖检查
#   bash deploy/install.sh --uninstall      # 停用并删除服务
#   bash deploy/install.sh --status         # 查看服务、版本和端口
#   bash deploy/install.sh --stop           # 本次关闭，保留开机自启设置
#   bash deploy/install.sh --disable        # 关闭并取消开机自启
#   bash deploy/install.sh --start          # 启动已安装服务
#   bash deploy/install.sh --restart        # 重启并加载本地代码
#   bash deploy/install.sh --update         # 快进同步 main 后重启已安装服务
set -euo pipefail

SERVICE=x5-check
UNIT=/etc/systemd/system/${SERVICE}.service
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
PY=/usr/bin/python3
PORT=${PORT:-8088}
SKIP_DEPS=0
DEPS_ONLY=0
ACTION=""

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}

# 把可用地址直接打出来，现场不用再去查 IP
print_urls() {
    local ips ip
    ips=$(
        ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1
    )
    if [ -z "${ips}" ]; then
        ips=$(hostname -I 2>/dev/null | tr ' ' '\n')
    fi
    if [ -z "${ips}" ]; then
        echo "访问地址：没读到网卡 IP，用 ip addr 查一下再打开 http://<IP>:${PORT}"
        return
    fi
    for ip in ${ips}; do
        [ "${ip}" = "127.0.0.1" ] && continue
        case "${ip}" in
            127.*) continue ;;
        esac
        echo "访问地址：http://${ip}:${PORT}"
    done
}

for arg in "$@"; do
    case "$arg" in
        --uninstall|--status|--stop|--disable|--start|--restart|--update)
            [ -z "$ACTION" ] || { echo '一次只能执行一个服务操作' >&2; exit 2; }
            ACTION=${arg#--} ;;
        --no-deps)   SKIP_DEPS=1 ;;
        --deps-only) DEPS_ONLY=1 ;;
        -h|--help)   usage; exit 0 ;;
        *) echo "未知参数: $arg（--help 看用法）" >&2; exit 1 ;;
    esac
done

prop() { systemctl show "$SERVICE" -p "$1" --value; }
local_build() {
    cat "$APP_DIR/first_run.py" "$APP_DIR/tools/templates/portal.html" "$APP_DIR/tools/templates/mesh.html" | sha256sum | cut -c1-12
}
probe() {
    "$PY" - "$PORT" <<'PY'
import http.client, json, sys
try:
    conn = http.client.HTTPConnection('127.0.0.1', int(sys.argv[1]), timeout=0.8)
    conn.request('GET', '/api/version')
    info = json.loads(conn.getresponse().read(2048))
    print(info['pid'], info['build'], int(info['recording']))
except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
    sys.exit(1)
PY
}
hints() {
    echo '查状态：bash deploy/install.sh --status'
    echo '本次关闭：bash deploy/install.sh --stop（不改变开机自启）'
    echo '关闭并取消自启：bash deploy/install.sh --disable'
    echo '同步代码并重启：bash deploy/install.sh --update'
}
report() {
    local state enabled pid live
    state=$(prop ActiveState); enabled=$(prop UnitFileState); pid=$(prop MainPID)
    echo "${SERVICE}：${state} | PID ${pid:-0} | 自启 ${enabled:-未安装} | 本地版本 $(local_build)"
    sockets=$(ss -H -ltnp "sport = :$PORT") || { echo '无法确认端口状态' >&2; return 1; }
    if [ -z "$sockets" ]; then
        echo "端口 $PORT 未监听，网页未运行"
    elif live=$(probe); then
        echo "端口 $PORT 正在运行：PID / 版本 / 录像标志 = $live"
        [ "${live%% *}" = "$pid" ] || echo '提示：当前网页不是此系统服务启动的，手动启动请回原终端按 Ctrl+C。'
        [ "${live% *}" = "${live%% *} $(local_build)" ] || echo '运行版本不同，请重启加载新代码。'
    else
        echo "端口 $PORT 仍被占用，未确认是新版 X5_Check：$sockets"
    fi
}
ready() {
    local build pid live
    build=$(local_build)
    for _ in {1..20}; do
        pid=$(prop MainPID)
        if [ "$(prop ActiveState)" = active ] && [ "$pid" != 0 ] && live=$(probe) && [ "${live% *}" = "$pid $build" ]; then
            echo '网页已就绪。脚本退出、关闭终端或浏览器均不会停止后台服务。'
            report; print_urls; hints; return 0
        fi
        sleep 0.5
    done
    echo '未确认新版网页就绪，请检查端口冲突和日志。' >&2
    report; hints
    $SUDO journalctl -u "$SERVICE" -n 15 --no-pager >&2 || true
    return 1
}
if [ -n "$ACTION" ]; then
    if [ "$SKIP_DEPS" = 1 ] || [ "$DEPS_ONLY" = 1 ]; then echo '服务操作不能混用依赖参数' >&2; exit 2; fi
    configured=$(prop Environment)
    if [[ " $configured " =~ [[:space:]]PORT=([0-9]+)[[:space:]] ]]; then PORT=${BASH_REMATCH[1]}; fi
    if [ "$ACTION" = status ]; then report; hints; exit 0; fi
    if [ "$(prop LoadState)" = not-found ]; then
        echo '系统服务未安装。安装：bash deploy/install.sh'; report; exit 1
    fi
    if [ "$(prop WorkingDirectory)" != "$APP_DIR" ]; then echo '服务目录不同，请在已安装的仓库中操作。' >&2; exit 1; fi
    case "$ACTION" in
        stop|disable|uninstall)
            if [ "$ACTION" = stop ]; then $SUDO systemctl stop "$SERVICE"; else $SUDO systemctl disable --now "$SERVICE"; fi
            if [ "$ACTION" = uninstall ]; then
                $SUDO rm -f "$UNIT"
                $SUDO systemctl daemon-reload
                echo '已卸载服务，保留代码、data/ 和 video/'
            fi
            report
            if [ -n "$sockets" ]; then echo '端口尚未释放，未终止其他进程。' >&2; exit 1; fi
            echo '已确认网页端口关闭。'; exit 0 ;;
        update)
            [ "$(git -C "$APP_DIR" branch --show-current)" = main ] || { echo '仅允许更新 main'; exit 1; }
            git -C "$APP_DIR" diff --quiet HEAD -- || { echo '存在未提交的代码修改，已取消更新'; exit 1; }
            git -C "$APP_DIR" fetch origin main
            git -C "$APP_DIR" merge --ff-only FETCH_HEAD
            [ "$(git -C "$APP_DIR" rev-parse HEAD)" = "$(git -C "$APP_DIR" rev-parse FETCH_HEAD)" ] || { echo '本地领先远端，未重启'; exit 1; }
            exec bash "$APP_DIR/deploy/install.sh" --restart ;;
        start|restart) $SUDO systemctl "$ACTION" "$SERVICE"; ready; exit 0 ;;
    esac
fi

# ---------- 依赖 ----------
# 相机取流与控制、录制转码、网页都靠这几样；缺哪个装哪个，不重复装。
apt_pkgs=()
[ -x "${PY}" ] || apt_pkgs+=("python3")
command -v ffmpeg >/dev/null 2>&1 || apt_pkgs+=("ffmpeg")
command -v v4l2-ctl >/dev/null 2>&1 || apt_pkgs+=("v4l-utils")
# 这里必须用 $SUDO 探测：服务是 User=root 运行的，只有 root 能 import 才算真的齐。
# 用调用者身份探测会把 pip --user 装在 ~/.local 的包误判成可用，服务起来照样崩。
$SUDO "${PY}" -c "import flask" >/dev/null 2>&1 || apt_pkgs+=("python3-flask")
$SUDO "${PY}" -c "import cv2, numpy" >/dev/null 2>&1 || apt_pkgs+=("python3-opencv")

install_deps() {
    if [ ${#apt_pkgs[@]} -eq 0 ]; then
        echo "依赖已齐：python3 / flask / opencv / ffmpeg / v4l-utils"
        return 0
    fi
    echo "需要安装：${apt_pkgs[*]}"
    if ! command -v apt-get >/dev/null 2>&1; then
        echo "错误：系统没有 apt-get，请手动安装上述依赖后重试" >&2
        return 1
    fi

    # 先用现有索引直接装。apt-get update 在不少现场网络上会长时间无输出地卡住，
    # 而索引一般已经在了；装不上再更新索引重试一次，并限制超时不让它无限等。
    if ! $SUDO apt-get install -y --no-install-recommends "${apt_pkgs[@]}"; then
        echo "直接安装失败，更新索引后重试（单次超时 15 秒）"
        $SUDO apt-get -o Acquire::http::Timeout=15 -o Acquire::Retries=1 \
            update || echo "索引更新失败，继续尝试安装"
        $SUDO apt-get install -y --no-install-recommends "${apt_pkgs[@]}" || true
    fi

    # 还缺 python 包就退到 pip：先国内镜像，失败再官方源
    if ! $SUDO "${PY}" -c "import cv2, numpy" >/dev/null 2>&1 \
       || ! $SUDO "${PY}" -c "import flask" >/dev/null 2>&1; then
        echo "apt 没装全，改用 pip 补 python 包"
        $SUDO apt-get install -y --no-install-recommends python3-pip || true
        $SUDO "${PY}" -m pip install --break-system-packages --upgrade \
            --timeout 15 -i https://pypi.tuna.tsinghua.edu.cn/simple \
            flask numpy opencv-python-headless \
          || $SUDO "${PY}" -m pip install --break-system-packages --upgrade \
            --timeout 15 flask numpy opencv-python-headless
    fi

    command -v ffmpeg >/dev/null 2>&1 || { echo "错误：ffmpeg 仍不可用" >&2; return 1; }
    $SUDO "${PY}" -c "import cv2, numpy, flask" >/dev/null 2>&1 || {
        echo "错误：python 依赖仍不完整，试 sudo ${PY} -c 'import cv2, flask'" >&2
        return 1
    }
    echo "依赖安装完成"
}

if [ "${SKIP_DEPS}" -eq 0 ]; then
    install_deps
fi
if [ "${DEPS_ONLY}" -eq 1 ]; then
    echo "只装依赖，服务未改动"
    exit 0
fi

# ---------- 服务 ----------
if [ ! -f "${APP_DIR}/first_run.py" ]; then
    echo "错误：${APP_DIR} 下找不到 first_run.py" >&2
    exit 1
fi
if ! [ "${PORT}" -ge 1 ] 2>/dev/null; then
    echo "错误：PORT=${PORT} 不是合法端口" >&2
    exit 1
fi

echo "仓库目录: ${APP_DIR}"
echo "端口:     ${PORT}"

sed -e "s#__APP_DIR__#${APP_DIR}#g" \
    -e "s#^Environment=PORT=.*#Environment=PORT=${PORT}#" \
    "${APP_DIR}/deploy/x5-check.service" | $SUDO tee "${UNIT}" >/dev/null

$SUDO systemctl daemon-reload
$SUDO systemctl enable "${SERVICE}" >/dev/null 2>&1
$SUDO systemctl restart "${SERVICE}"

ready
