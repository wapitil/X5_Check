#!/bin/bash
# 统一入口：转发到 deploy/install.sh，参数原样传递。
exec bash "$(cd "$(dirname "$0")" && pwd -P)/deploy/install.sh" "$@"
