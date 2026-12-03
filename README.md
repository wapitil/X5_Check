## RDK x5 镜像的环境配置

没有被官方气笑的可以看这里：

https://forum.d-robotics.cc/t/topic/35177/25

```python
wget https://d-robotics-aitoolchain.oss-cn-beijing.aliyuncs.com/oe_x5/1.2.8/docker_openexplorer_ubuntu_20_x5_gpu_v1.2.8.tar.gz
docker load -i docker_openexplorer_ubuntu_20_x5_gpu_v1.2.8.tar.gz 
```

这里load 的时候可能会卡一段时间，等一会就好。

## UV 中 torch 环境的安装
适用于开新环境但不想要重新下载torch。前提是电脑中之前 uv 环境安装了torch的情况。

```bash
uv cache dir      # 查看缓存位置
ls  # wheels-v6 — 下载的预编译 wheel 包缓存
ls ~/.cache/uv/wheels-v6/pypi/torch
```
看一下这里torch 是什么版本例如cp310，就是python 3.10 版本
然后安装环境的时候就可以秒装
```bash 
uv venv --python 3.10
uv add torch==2.14.1 numpy
source .venv/bin/activate # 激活环境
```
使用下面的命令验证 GPU
```
python -c "import torch; print(torch.__version__, torch.cuda.is_available())"
```
# X5_Check
