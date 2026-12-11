#!/bin/bash
# 安装 / 更新 X5_Check 开机服务。
#   bash deploy/install.sh                  # 默认 8088
#   PORT=8090 bash deploy/install.sh        # 换端口
#   bash deploy/install.sh --uninstall      # 停用并删除服务
set -euo pipefail

SERVICE=x5-check
UNIT=/etc/systemd/system/${SERVICE}.service
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
PORT=${PORT:-8088}

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi

if [ "${1:-}" = "--uninstall" ]; then
    $SUDO systemctl disable --now "${SERVICE}" 2>/dev/null || true
    $SUDO rm -f "${UNIT}"
    $SUDO systemctl daemon-reload
    echo "已卸载 ${SERVICE}（仓库文件和进度数据未删除）"
    exit 0
fi

if [ ! -f "${APP_DIR}/first_run.py" ]; then
    echo "错误：${APP_DIR} 下找不到 first_run.py" >&2
    exit 1
fi
if ! [ "${PORT}" -ge 1 ] 2>/dev/null; then
    echo "错误：PORT=${PORT} 不是合法端口" >&2
    exit 1
fi
if ! command -v /usr/bin/python3 >/dev/null 2>&1; then
    echo "错误：没有 /usr/bin/python3" >&2
    exit 1
fi
if ! /usr/bin/python3 -c "import cv2, flask" >/dev/null 2>&1; then
    echo "错误：/usr/bin/python3 缺依赖，先装 flask 与 opencv-python" >&2
    echo "      /usr/bin/python3 -c 'import cv2, flask'" >&2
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

sleep 1
if $SUDO systemctl is-active --quiet "${SERVICE}"; then
    echo "已启动。访问 http://<板子IP>:${PORT}"
    echo "看日志: journalctl -u ${SERVICE} -f"
else
    echo "服务没起来，看日志: journalctl -u ${SERVICE} -n 50 --no-pager" >&2
    exit 1
fi
