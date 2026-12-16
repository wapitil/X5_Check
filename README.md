# RDK X5 出厂检测及调试工具

一块 RDK X5 加一个 UVC 摄像头。开机自动完成硬件自检，自检后提供相机调试和网络设置网页。

## 安装

在仓库目录执行：

```bash
bash install.sh
```

脚本会自动补齐依赖、安装两个开机服务，并打印访问地址，例如：

```
预计地址（下次开机，按当前 IP）：http://192.168.10.105:8088
```

换端口用 `PORT=8090 bash install.sh`。

## 开机后发生什么

- **首次开机**：自动跑一轮硬件自检，不依赖网络。三色灯依次亮，报警器响，两路光电各等一次触发；相机实际出图则绿灯闪三下，失败红灯闪三下。自检结果存在 `/var/lib/x5-check/result.json`，完成后写标记，之后开机不再重复。
- **每次开机**：调试网页自动启动，不主动占用摄像头，需要预览时再在网页里打开。

要重新自检一次，先停止网页、清除标记、再启动自检：

```bash
bash install.sh --stop
sudo rm -f /var/lib/x5-check/completed
sudo systemctl start x5-selfcheck.service
```

## 网页

浏览器打开安装时打印的地址，例如 `http://192.168.10.105:8088`。页面只做两件事：

- **相机调试**：实时预览、原像素放大、曝光/增益、拍照保存（存到 `data/photos/`）。顶部可切机型：喷涂机带九宫格原像素诊断和基准对比，织网机只有普通预览。
- **网络设置**：固定 IP / DHCP，实时显示网口状态。

首次配 WiFi：

```bash
bash setup_wifi.sh
```

出厂收尾时，点网页右上角「关闭并取消自启」，网页即停止且不再开机启动，硬件自检不受影响。

## 常用命令

都在仓库目录执行：

| 命令 | 作用 |
| --- | --- |
| `bash install.sh` | 安装依赖、启用开机服务 |
| `bash install.sh --status` | 查看服务状态和访问地址 |
| `bash install.sh --start` / `--restart` | 手动启动 / 重启网页 |
| `bash install.sh --stop` | 仅本次停止网页 |
| `bash install.sh --disable` | 停止网页并取消自启 |
| `bash install.sh --uninstall` | 卸载两个服务 |

## 目录

```
install.sh                    统一入口
first_run.py                  网页服务
tools/selfcheck.py            开机硬件自检
tools/camera.py               相机取流与控制
tools/network.py              网络设置
setup_wifi.sh                 WiFi 配网
deploy/                       开机服务定义
```

`decode.py`、`tools/transcode_hw.py` 是遗留转码工具，当前不参与运行。
