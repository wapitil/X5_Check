import os
import sys
import time
import subprocess
import multiprocessing as mp
import cv2
import numpy as np
from hobot_vio import libsrcampy

# 屏蔽底层 C 库冗余警告刷屏
os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "-8"
os.environ["OPENCV_LOG_LEVEL"] = "SILENT"


def _worker_chunk(args):
    """单个并行工作进程：负责视频的一段帧区间，绑定独立的硬件 pipe_id"""
    (
        pipe_id,
        input_mp4,
        start_frame,
        end_frame,
        width,
        height,
        bitrate_kbps,
        chunk_h264,
    ) = args

    cap = cv2.VideoCapture(input_mp4)
    if not cap.isOpened():
        return 0

    # 定位到本分片的起始帧
    if start_frame > 0:
        cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

    enc = libsrcampy.Encoder()
    ret = enc.encode(pipe_id, 1, width, height, bitrate_kbps)
    if ret != 0:
        cap.release()
        raise RuntimeError(f"硬件编码通道 pipe={pipe_id} 初始化失败: ret={ret}")

    # 预分配固定 NV12 内存块，避免循环中重复申请/拼接 3.1MB 内存
    y_size = width * height
    nv12_buf = np.empty(y_size * 3 // 2, dtype=np.uint8)
    y_view = nv12_buf[:y_size].reshape((height, width))
    uv_view = nv12_buf[y_size:].reshape((height // 2, width))

    processed = 0
    target_count = end_frame - start_frame

    try:
        with open(chunk_h264, "wb") as f_out:
            while processed < target_count:
                ok, frame = cap.read()
                if not ok:
                    break

                # 直接写入预分配的 NV12 缓冲区
                yuv_i420 = cv2.cvtColor(frame, cv2.COLOR_BGR2YUV_I420)
                y_view[:] = yuv_i420[:height, :]
                uv_view[:, 0::2] = yuv_i420[height : height + height // 4, :].reshape(
                    height // 2, width // 2
                )
                uv_view[:, 1::2] = yuv_i420[height + height // 4 :, :].reshape(
                    height // 2, width // 2
                )

                raw_bytes = nv12_buf.tobytes()
                enc.encode_file(raw_bytes)

                stream = enc.get_img()
                if stream is not None:
                    f_out.write(stream)

                processed += 1
    finally:
        cap.release()
        enc.close()

    return processed


def transcode_parallel_hw(
    input_mp4: str, output_mp4: str, bitrate_kbps: int = 8000, num_workers: int = 4
):
    if not os.path.exists(input_mp4):
        print(f"[错误] 找不到输入文件: {input_mp4}")
        return

    t0 = time.time()
    cap = cv2.VideoCapture(input_mp4)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    if fps <= 0 or fps > 120:
        fps = 30.0
    fps_int = int(round(fps))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()

    if width <= 0 or height <= 0 or total_frames <= 0 or width % 2 or height % 2:
        print(f"[错误] 输入录像参数无效或没有完整帧（{width}x{height}, {total_frames} 帧），无法转码")
        return

    # 帧数太少时自动减少并发数
    if total_frames < 400:
        num_workers = 1

    print(
        f"启动 {num_workers} 路硬件 VPU 并行转码: {os.path.basename(input_mp4)} ({width}x{height} @ {fps_int}fps, 共 {total_frames} 帧)"
    )

    pid = os.getpid()
    chunk_size = (total_frames + num_workers - 1) // num_workers
    tasks = []
    chunk_files = []

    for i in range(num_workers):
        start_f = i * chunk_size
        end_f = min((i + 1) * chunk_size, total_frames)
        if start_f >= end_f:
            break
        c_file = f"/tmp/hw_chunk_{pid}_{i}.h264"
        chunk_files.append(c_file)
        tasks.append(
            (i, input_mp4, start_f, end_f, width, height, bitrate_kbps, c_file)
        )

    # 多进程同时跑满多核 CPU 解码 + 多通道硬件 VPU 编码
    with mp.Pool(processes=len(tasks)) as pool:
        counts = pool.map(_worker_chunk, tasks)

    actual_frames = sum(counts)

    # 合并分段裸流并零拷贝封装为完整 MP4
    merged_h264 = f"/tmp/hw_merged_{pid}.h264"
    with open(merged_h264, "wb") as f_merged:
        for c_file in chunk_files:
            if os.path.exists(c_file):
                with open(c_file, "rb") as cf:
                    f_merged.write(cf.read())
                os.remove(c_file)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-r",
            str(fps_int),
            "-i",
            merged_h264,
            "-c:v",
            "copy",
            "-movflags",
            "+faststart",
            output_mp4,
        ],
        check=True,
    )

    if os.path.exists(merged_h264):
        os.remove(merged_h264)

    total_time = time.time() - t0
    print(f"4路并行硬转完成！输出: {output_mp4}")
    print(
        f"总计 {actual_frames} 帧，总耗时: {total_time:.2f} 秒 (等效速度: {actual_frames / max(total_time, 0.01):.1f} fps)"
    )


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("用法: python <脚本> <输入mp4> <输出mp4>")
        sys.exit(1)
    transcode_parallel_hw(sys.argv[1], sys.argv[2], bitrate_kbps=8000, num_workers=4)
