# X5_Check

RDK X5 现场部署门户：一块板子 + 一个 UVC 摄像头，全部在浏览器里完成装网、硬件自检、取景调参、录制留样。

页面分三块：

| 页面 | 作用 |
| --- | --- |
| 部署 | 固定 IP / 改回 DHCP，实时显示网口状态 |
| 自检 | 逐项确认硬件，进度落盘，重启不丢 |
| 相机 | 实时预览、清晰度、曝光/增益、软件清晰化对比、录制并命名 |

录像落在仓库下的 `video/`，命名后形如 `20261211_162000_正常布面A.mp4`。

## 环境要求

- RDK X5 / Ubuntu 22.04，root 运行（写相机参数、改网络都需要）
- Python 3.10+，依赖 `flask`、`opencv-python`（`cv2`）
- `ffmpeg`（录制与转码）、`v4l-utils`（相机能力查询）
- UVC 摄像头，且支持 MJPG（只枚举 MJPG 模式的设备）

自检依赖是否齐：

```bash
python3 -c "import cv2, flask; print(cv2.__version__, flask.__version__)"
which ffmpeg v4l2-ctl
v4l2-ctl --list-devices
```

不用手动装，`bash deploy/install.sh` 会把这些缺的一起补上（见下一节）。

## 启动

手动跑（前台，Ctrl+C 停）：

```bash
cd /root/Desktop/X5_Check
python3 first_run.py --port 8088
```

可用参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--host` | `0.0.0.0` | 监听地址 |
| `--port` | `8088` | 端口，也可用环境变量 `PORT` |
| `--hostname` | 空 | 固定访问名，如 `huanhong.local`（需 avahi），也可用 `PORTAL_HOSTNAME` |
| `--iface` | `wlan0` | 配网用的无线网卡，也可用 `WIFI_IFACE` |

启动后终端会打印可用地址，浏览器打开 `http://<板子IP>:8088`。

## 一键安装（依赖 + 开机服务）

```bash
cd /root/Desktop/X5_Check
bash deploy/install.sh              # 补依赖、装服务、立即启动，默认 8088
PORT=8090 bash deploy/install.sh     # 换端口
bash deploy/install.sh --deps-only   # 只补依赖，不碰服务
bash deploy/install.sh --no-deps     # 只装服务，跳过依赖检查
bash deploy/install.sh --uninstall   # 停用并删除服务（不动仓库和 data/、video/）
```

脚本按顺序做四件事：

1. **查依赖**：`python3`、`flask`、`cv2`/`numpy`、`ffmpeg`、`v4l2-ctl`，只列缺的那些。
2. **补依赖**：走 apt 装 `python3-flask`、`python3-opencv`、`ffmpeg`、`v4l-utils`；如果 apt 源里没有 Python 包，自动退到 `pip --break-system-packages` 装 `opencv-python-headless flask numpy`。装完复检一遍，仍不齐就报错退出，不会留一个起不来的服务。
3. **写服务**：把 `deploy/x5-check.service` 里的 `__APP_DIR__` 换成本仓库实际路径和端口，写到 `/etc/systemd/system/x5-check.service`。
4. **启动**：`daemon-reload` + `enable`（开机自启）+ `restart`，最后确认进程在跑，并直接打印可用访问地址（`http://192.168.x.x:8088`），不用再去查 IP。

需要 root，非 root 时脚本自动加 `sudo`（会要密码；没有免密 sudo 就先 `sudo bash deploy/install.sh`）。需要联网装包。

手工安装等价步骤（依赖自己装）：

```bash
sed "s#__APP_DIR__#$(pwd)#g" deploy/x5-check.service | sudo tee /etc/systemd/system/x5-check.service
sudo systemctl daemon-reload
sudo systemctl enable --now x5-check
```

日常运维：

```bash
systemctl status x5-check         # 是否在跑
systemctl restart x5-check        # 改完代码重启生效
systemctl stop x5-check           # 停掉，让出摄像头
journalctl -u x5-check -f         # 实时看日志
journalctl -u x5-check -b --no-pager | tail -100   # 本次开机以来的日志
```

> 用 systemd 跑时日志只进 journal，不写文件；服务异常退出会在 3 秒后自动重启。
> 代码更新后必须 `systemctl restart x5-check`，否则跑的还是旧进程。

## 页面用法

### 部署：网络

1. 打开网页默认进「网络」页，顶部显示当前 IP 与连通状态。
2. 填「固定 IP」（可选填网关），点「锁定为固定 IP」；要回动态地址点「改回 DHCP」。
3. 改完地址会变，用新 IP 重新打开页面。
4. 底下「恢复首次配置向导」清空自检与取景进度，一般只在换现场时用。

### 自检

逐项确认，全部通过后「完成自检」才可点。进度存在 `data/portal/progress.json`，断电重启不丢；自检和取景都完成后，以后打开网页直接进相机页。

### 相机

**预览与清晰度**
- 进页面自动开流，右上角显示分辨率、帧率、实际收到的帧率。
- 左下角常驻三行指标（每 1.2 秒刷新）：
  - `清晰度`：拉普拉斯方差，**装镜头拧对焦时看这个数，越大越实**；只在实时画面上算，不受软件清晰化影响。
  - `亮度`：画面平均亮度（0–255），配合下面的过曝/欠曝提示用。
  - `曝光 / 增益`：当前相机值，改完立刻反映。
  - 过曝 ≥2% 或欠曝 ≥20% 会在这行标黄，提示调曝光。
- 清晰度下拉：`2592×1944`（默认）、`1080p`。切换会短暂断流重开。

**曝光 / 增益**
- 展开「曝光设置」，「应用固定曝光」写入当前数值，「恢复自动曝光」回到相机自动，「记住当前值」存到配置文件，下次启动沿用。
- 录制中不允许改曝光/锐度/清晰度（返回“正在录制”提示），先停录再调。

**清晰化对比（注意：这是挑档位的手段，不影响录像）**

软件清晰化只作用网页预览和对比图，录像里始终是相机原始画面。

1. 点「拍一张对比」：后端抓当前一帧，把整帧冻结在预览位置，框外压暗；此时实时流会停掉，省远程带宽。
2. 在冻结画面上**拖一个方框**选细节：框在本地即时跟手，松手后才去服务端取图；**框越小放得越大**，想看单根纱线就框小一点。
3. 面板里给出五档结果：原图 / 轻度 / 中度 / 强 / 黑白，都是同一帧、同一块区域。黑白档只做灰度转换，可直接比较是否更容易辨认纱线。
4. 点任意一张可放大看大图，顶部五个档位按钮瞬间切换对比。
5. 「更细 / 更大」按 0.5× / 2× 改放大倍数，不想精确拖的时候用按钮粗调。
6. 选定后点「用这档」，实时预览切到该档；「回到实时」或 Esc 退出冻结，重新拉流。

远程访问时会有明显延迟，界面按这个前提做了处理：

- 取图期间面板显示 `取全帧中 / 取细节中（远程约 1~2 秒）`，旧的五张变暗但不清空，能看出“正在更新”。
- 信息行显示本次取图耗时（如 `取图 1.8s`），链路多慢一目了然。
- 连续拖动时只认最后一次请求，迟到的旧结果直接丢弃，不会出现画面退回上上上次的位置。
- 预览开着软件清晰化会掉帧（5MP 上要跑双边滤波 + CLAHE + USM），状态栏有提示；挑完档位建议切回「原图」。

**录制**

1. 点「开始录制」→ 按钮变「停止录制」，右上角标记变红。
2. 停止后自动转码成 H.264（`*_h264.mp4`），转码完成前不允许再开录，界面会显示进度与“未完成不许录”的提示。
3. 停录后弹窗让你命名，命名结果形如 `20261211_162000_正常布面A.mp4`；点「稍后」也可以，之后在文件列表里改名。
4. 文件列表可刷新、改名、下载。录像文件不完整（缺 moov）时后端会拦截并报错，不会悄悄给出坏文件。

**高级设置**
- 三档预设不够用时，可细调降噪、局部对比、锐化，改完点「拍一张对比」看效果。
- 「相机锐度」是硬件项，写入会短暂断流重开，并且会写进录像；录制中不可调。相机默认锐度只有 5（范围 1~65535），画面偏软时可先动这一项。

## 目录说明

```
first_run.py                 入口：页面路由、自检、相机、录像
tools/camera.py              V4L2 控制与 MJPG 流
tools/enhance.py             软件清晰化（预设参数、单帧处理）
tools/transcode_hw.py        硬件转码
tools/selfcheck.py           自检项
tools/progress.py            进度持久化
tools/templates/portal.html  单页界面
data/portal/progress.json    自检/取景进度（运行时生成）
video/                       录像（运行时生成）
deploy/                      开机服务
```

## 常见问题

**网页打不开**
`systemctl status x5-check` 看进程，`journalctl -u x5-check -n 50` 看报错；确认端口没被别的程序占用，访问的是板子当前 IP。

**相机列表是空的**
只有 MJPG 模式的设备会被枚举。`v4l2-ctl --list-devices` 看设备在不在，`v4l2-ctl -d /dev/video0 --list-formats-ext` 看有没有 MJPG。

**改了曝光画面没变 / 提示失败**
录制中禁止改曝光、锐度、清晰度；改这些参数会短暂断流重开，属正常。

**和 Anomaly_D 同时开会影响画面**
同一台机器上相机的控制项（曝光、增益、白平衡）是全局的，谁最后开流谁覆盖。两个程序不要同时开同一颗相机；切换时先停一个再开另一个，并重启服务让它重新写入自己的参数。

**停止录制后文件是坏的**
早期用 `+faststart` 收尾会超时被杀，已去掉；现在停录后会校验 moov，坏文件会直接报错而不是留在列表里。若仍有报错，看 journal 里的 ffmpeg 输出。

**远程访问很卡**
预览是原始 MJPG 直传，5MP 带宽不小。挑档位时用「拍一张对比」（会自动停流），平时可以把清晰度切到 1080p。

## 附：RDK X5 镜像与 torch 环境（历史笔记）

镜像环境配置（没有被官方气笑的可以看这里）：
https://forum.d-robotics.cc/t/topic/35177/25

```bash
wget https://d-robotics-aitoolchain.oss-cn-beijing.aliyuncs.com/oe_x5/1.2.8/docker_openexplorer_ubuntu_20_x5_gpu_v1.2.8.tar.gz
docker load -i docker_openexplorer_ubuntu_20_x5_gpu_v1.2.8.tar.gz
```

load 的时候可能会卡一段时间，等一会就好。

UV 里复用已缓存的 torch：

```bash
uv cache dir
ls ~/.cache/uv/wheels-v6/pypi/torch    # 看是哪个 cp 版本，例如 cp310 就是 Python 3.10
uv venv --python 3.10
uv add torch numpy
source .venv/bin/activate
python -c "import torch; print(torch.__version__, torch.cuda.is_available())"
```
