# RDK X5 出厂检测及调试工具

在 RDK X5 的仓库目录执行 `bash install.sh`。使用带 Hobot.GPIO 的系统，安装会补齐 Flask、OpenCV、NumPy、v4l-utils 和 FFmpeg。自定义端口可用 `PORT=8090 bash install.sh`。

首次开机先独立离线自检，结束后网页自动启动。完整执行标记为 `/var/lib/x5-check/completed`，结果在 `/var/lib/x5-check/result.json`。后续开机跳过已完成的自检，网页启动不取流。用 `bash install.sh --status` 查看地址。

- 相机调试：选择喷涂机或织网机进入预览，选择相机及分辨率。喷涂机点「局部查看」后选区，点「返回全图」恢复。拍照保存到 `data/photos/`，录像保存到 `video/`，两者都使用完整画面。录像结束后再切换设备、调整曝光或检测硬件。高级设置内可关闭网页并取消其自启。
- 硬件检测：点「重新检测」直接重跑同一轮，无需删除标记。三色灯和报警器演示后，两路光电依次各等 30 秒，触发时亮绿灯 2 秒；最后相机出图绿闪三次，失败红闪三次。

首次配网用 `bash setup_wifi.sh`。网页仅供可信局域网使用。手动管理使用 `bash install.sh --start`、`--restart`、`--stop`（仅本次）、`--disable`（停止并取消网页自启）或 `--uninstall`（卸载两项服务）。
