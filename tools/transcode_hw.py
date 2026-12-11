"""将 MJPG MP4 分段转码为 H.264 MP4。"""

import multiprocessing as mp
import os
import subprocess
import sys
import time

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
        raise RuntimeError(f"分片 {pipe_id} 无法读取输入文件")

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

    if processed != target_count or not os.path.getsize(chunk_h264):
        raise RuntimeError(
            f"分片 {pipe_id} 不完整：预期 {target_count} 帧，实际 {processed} 帧"
        )
    return processed


def transcode_parallel_hw(
    input_mp4: str, output_mp4: str, bitrate_kbps: int = 8000, num_workers: int = 4
):
    if not os.path.exists(input_mp4):
        print(f"[错误] 找不到输入文件: {input_mp4}")
        return 1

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
        raise RuntimeError("输入录像参数无效或没有完整帧，保留原件")

    if total_frames < 400:
        num_workers = 1

    print(
        f"启动 {num_workers} 路硬件 VPU 并行转码: {os.path.basename(input_mp4)} "
        f"({width}x{height} @ {fps_int}fps, 共 {total_frames} 帧)"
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

    with mp.Pool(processes=len(tasks)) as pool:
        counts = pool.map(_worker_chunk, tasks)

    actual_frames = sum(counts)

    # 合并分段裸流并零拷贝封装为完整 MP4
    merged_h264 = f"/tmp/hw_merged_{pid}.h264"
    with open(merged_h264, "wb") as f_merged:
        for c_file in chunk_files:
            if os.path.exists(c_file):
                with open(c_file, "rb") as cf:
                    while True:
                        block = cf.read(1024 * 1024)
                        if not block:
                            break
                        f_merged.write(block)
                os.remove(c_file)

    subprocess.run(
        [
            "ffmpeg",
            "-n",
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

    # 输出帧数须与输入一致。
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-count_frames", "-show_entries", "stream=nb_read_frames",
         "-of", "default=noprint_wrappers=1:nokey=1", output_mp4],
        capture_output=True, text=True, check=True,
    )
    try:
        output_frames = int(probe.stdout.strip())
    except ValueError as error:
        raise RuntimeError("无法确认转码输出帧数，原件已保留") from error
    if output_frames != total_frames or actual_frames != total_frames:
        raise RuntimeError(
            f"转码帧数不一致：输入 {total_frames}，读取 {actual_frames}，输出 {output_frames}；原件已保留"
        )

    total_time = time.time() - t0
    print(f"硬转完成！输出: {output_mp4}")
    print(
        f"总计 {actual_frames} 帧，总耗时: {total_time:.2f} 秒 "
        f"(等效速度: {actual_frames / max(total_time, 0.01):.1f} fps)"
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("用法: python3 transcode_hw.py <输入mp4> <输出mp4> [bitrate_kbps]")
        sys.exit(1)
    bitrate = int(sys.argv[3]) if len(sys.argv) > 3 else 8000
    sys.exit(transcode_parallel_hw(sys.argv[1], sys.argv[2], bitrate_kbps=bitrate))
