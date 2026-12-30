#!/bin/bash
# 母卡恢复独立于安装流程，不依赖检测服务运行。
if [[ ${1:-} == --master ]]; then
    if (( $# != 1 )); then
        echo '用法：bash install.sh --master' >&2
        exit 2
    fi
    app_dir=$(cd "$(dirname "$0")" && pwd -P) || exit 1
    sudo_cmd=()
    if (( EUID != 0 )); then sudo_cmd=(sudo); fi
    exec "${sudo_cmd[@]}" /usr/bin/python3 "$app_dir/tools/boot.py" --master
fi

exec bash "$(cd "$(dirname "$0")" && pwd -P)/deploy/install.sh" "$@"
