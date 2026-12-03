#!/bin/bash
# bash setup_wifi.sh；在终端隐藏输入密码。

WIFI_SSID="WXKJ-5G"
INTERFACE="wlan0"

if [ "$#" -ne 0 ]; then
    echo "用法: bash setup_wifi.sh（不接收密码参数）" >&2
    exit 1
fi
if [ ! -r /dev/tty ]; then
    echo "错误: 当前没有交互终端，无法输入 Wi-Fi 密码。" >&2
    exit 1
fi
read -r -s -p "请输入 ${WIFI_SSID} 的 Wi-Fi 密码: " WIFI_PASS < /dev/tty
echo
if [ -z "$WIFI_PASS" ]; then
    echo "错误: Wi-Fi 密码不能为空。" >&2
    exit 1
fi

echo "--- 开始配置 RDK X5 Wi-Fi 自启动 ---"

# 1. 确保 NetworkManager 正在运行
sudo systemctl start NetworkManager
sudo systemctl enable NetworkManager

sudo nmcli dev wifi rescan
sleep 3

# 2. 检查网卡状态
if ! nmcli device | grep -q "$INTERFACE"; then
    echo "错误: 未找到设备 $INTERFACE，请检查硬件或驱动。"
    exit 1
fi

# 3. 解除 RF-Kill 软锁定
sudo rfkill unblock wifi

# 4. 删除旧的同名连接配置（防止冲突）
sudo nmcli connection delete "$WIFI_SSID" > /dev/null 2>&1

# 5. 建立新连接并设置自启动
echo "正在连接至 $WIFI_SSID ..."
sudo nmcli dev wifi connect "$WIFI_SSID" password "$WIFI_PASS" name "$WIFI_SSID"

if [ $? -eq 0 ]; then
    sudo nmcli connection modify "$WIFI_SSID" connection.autoconnect yes
    sudo nmcli connection modify "$WIFI_SSID" connection.autoconnect-priority 100
    OTHER_CONS=$(nmcli -g NAME,TYPE connection show | grep "802-11-wireless" | grep -v "$WIFI_SSID" | cut -d: -f1)
    for con in $OTHER_CONS; do
        sudo nmcli connection modify "$con" connection.autoconnect-priority 0
    done
    echo "配置成功！系统下次启动将自动连接至 $WIFI_SSID。"
else
    echo "连接失败，请检查 SSID 或密码是否正确。"
    exit 1
fi

echo "--- 配置完成 ---"
nmcli connection show "$WIFI_SSID" | grep -E "autoconnect|priority"
