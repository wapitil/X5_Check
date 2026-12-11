#!/bin/bash
# 一键安装：补齐依赖 + 装成开机服务。
#   bash deploy/install.sh                  # 装依赖并注册服务（默认 8088）
#   PORT=8090 bash deploy/install.sh        # 换端口
#   bash deploy/install.sh --deps-only      # 只补依赖，不碰服务
#   bash deploy/install.sh --no-deps        # 只装服务，跳过依赖检查
#   bash deploy/install.sh --uninstall      # 停用并删除服务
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
    sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'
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
        --uninstall) ACTION=uninstall ;;
        --no-deps)   SKIP_DEPS=1 ;;
        --deps-only) DEPS_ONLY=1 ;;
        -h|--help)   usage; exit 0 ;;
        *) echo "未知参数: $arg（--help 看用法）" >&2; exit 1 ;;
    esac
done

if [ "${ACTION}" = "uninstall" ]; then
    $SUDO systemctl disable --now "${SERVICE}" 2>/dev/null || true
    $SUDO rm -f "${UNIT}"
    $SUDO systemctl daemon-reload
    echo "已卸载 ${SERVICE}（仓库文件、data/ 与 video/ 未删除）"
    exit 0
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

# 等它真正跑起来再判断：import cv2 本身要 1~2 秒，期间 is-active 也返回成功；
# 更要紧的是 Restart=always 下崩溃瞬间的状态是 auto-restart，不能被当成已启动。
state=""; sub=""
for _ in $(seq 1 20); do
    state=$($SUDO systemctl show -p ActiveState --value "${SERVICE}" 2>/dev/null || true)
    sub=$($SUDO systemctl show -p SubState --value "${SERVICE}" 2>/dev/null || true)
    if [ "${state}" = "active" ] && [ "${sub}" = "running" ]; then
        break
    fi
    case "${sub}" in
        auto-restart|failed) break ;;
    esac
    sleep 0.5
done

if [ "${state}" = "active" ] && [ "${sub}" = "running" ]; then
    echo "服务已重启并运行中（${SERVICE}，开机自启已打开；当前代码已生效）"
    print_urls
    echo "看日志: journalctl -u ${SERVICE} -f"
else
    echo "服务没起来（状态 ${sub:-unknown}），下面是最近的报错：" >&2
    $SUDO journalctl -u "${SERVICE}" -n 20 --no-pager >&2 || true
    exit 1
fi
