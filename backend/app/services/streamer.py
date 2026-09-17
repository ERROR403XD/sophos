"""视频在线播放（M2 直出；R1 重构为三档，ADR-015）。

按**编码能力**分档，而不是按扩展名一刀切（P4：mkv 播放失败根因）：

| 档位 | 条件 | 实现 | 体验 |
|---|---|---|---|
| direct | 容器兼容(mp4/m4v/webm/mov) 且编码兼容（探测失败时乐观直出，保持 M2 行为） | FileResponse（真 Range，可拖动） | 最佳 |
| remux  | 容器不兼容(mkv/avi/ts…) 但 vcodec=h264 且 acodec=aac/无音轨 | ffmpeg -c copy → fMP4 管道 | 秒开，CPU≈0 |
| transcode | 编码不兼容（hevc/mpeg4/…）或探测明确不支持 | ffmpeg libx264+aac → fMP4 管道 | 启动延迟数秒，CPU 高 |

通用约定：
- remux/transcode 走 StreamingResponse 管道（fMP4，无 HTTP Range，浏览器渐进 seek）；
  **客户端断开时终止 ffmpeg 子进程**（生成器 close → finally kill，防僵尸进程）。
- 转码并发限流 SOPHOS_TRANSCODE_MAX_CONCURRENCY（默认 1，Semaphore）。
- 响应头 X-Sophos-Stream-Mode: direct|remux|transcode 供前端提示。
- SOPHOS_TRANSCODE_ENABLED=false 时 remux/transcode 退回 415。
- ffprobe 探测失败且扩展名不在白名单 → 415（诊断信息注明探测失败）。
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
from pathlib import Path

from app.services.frame_sampler import locate_ffmpeg, locate_ffprobe

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}

# 直出（浏览器原生容器+编码）；探测失败时白名单容器仍乐观直出（M2 兼容）
DIRECT_CONTAINER_EXTS = set(MIME_BY_EXT)
DIRECT_VCODEC = {"h264", "vp9"}
DIRECT_ACODEC = {"aac", "opus"}

# 重封装：编码本就浏览器兼容，只是容器不认（P4 mkv 主场景）
REMUX_VCODEC = {"h264"}
REMUX_ACODEC = {"aac", ""}  # 无音轨同样可 copy

_STREAM_MODE_HEADER = "X-Sophos-Stream-Mode"


def media_type_for(path: str) -> str | None:
    return MIME_BY_EXT.get(Path(path).suffix.lower())


def probe_codec(video_path: str | Path) -> tuple[str | None, str | None]:
    """ffprobe 探测 (vcodec, acodec)；任何失败返回 (None, None)（调用方决定回退）。"""
    exe = locate_ffprobe()
    if exe is None:
        return None, None
    cmd = [str(exe), "-v", "error", "-show_entries", "stream=codec_type,codec_name",
           "-of", "json", str(video_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode != 0:
        return None, None
    try:
        streams = json.loads(proc.stdout).get("streams", [])
    except ValueError:
        return None, None
    vcodec = acodec = None
    for st in streams:
        ct, cn = st.get("codec_type"), st.get("codec_name")
        if ct == "video" and vcodec is None:
            vcodec = cn
        elif ct == "audio" and acodec is None:
            acodec = cn
    return vcodec, acodec


def decide_mode(path: str, vcodec: str | None, acodec: str | None,
                transcode_enabled: bool = True) -> str:
    """播放分档决策 → direct | remux | transcode | unsupported。

    - 探测失败（vcodec 为空）：白名单容器乐观直出；否则 unsupported（415，注明探测失败）。
    - 容器+编码都兼容 → direct；编码兼容容器不兼容 → remux；其余 → transcode
      （transcode_enabled=false 时 remux/transcode 一律 unsupported，回退 M2 行为）。
    """
    ext = Path(path).suffix.lower()
    v, a = (vcodec or "").lower(), (acodec or "").lower()

    if ext in DIRECT_CONTAINER_EXTS:
        if not v:  # 探测失败：容器本身兼容，乐观直出（历史行为）
            return "direct"
        if v in DIRECT_VCODEC and (not a or a in DIRECT_ACODEC):
            return "direct"
    else:
        if not v:  # 探测失败且扩展名不在白名单
            return "unsupported"
        if v in REMUX_VCODEC and a in REMUX_ACODEC:
            if transcode_enabled:
                return "remux"
            return "unsupported"
    if not transcode_enabled:
        return "unsupported"
    return "transcode"


# ---------------- ffmpeg fMP4 管道（remux/transcode 共用） ----------------

_transcode_sem: threading.Semaphore | None = None
_sem_lock = threading.Lock()
_CHUNK = 64 * 1024


class StreamFailure(RuntimeError):
    """ffmpeg 管道失败（R4，ADR-020）：携带 return_code / stderr 尾部供 API 层
    转为 STREAM_FAILED / TRANSCODE_FAILED 错误响应，不再伪装成 404/静默截断。"""

    def __init__(self, message: str, return_code: int | None = None,
                 stderr_tail: str = ""):
        super().__init__(message)
        self.return_code = return_code
        self.stderr_tail = stderr_tail


def _concurrency_semaphore() -> threading.Semaphore:
    from app.config import settings

    global _transcode_sem
    with _sem_lock:
        if _transcode_sem is None:
            _transcode_sem = threading.Semaphore(max(1, settings.transcode_max_concurrency))
        return _transcode_sem


def build_ffmpeg_cmd(mode: str, src: str | Path, ffmpeg_exe: str = "",
                     preset: str = "veryfast", crf: int = 23) -> list[str]:
    """构造 remux/transcode 命令：fMP4 输出到 stdout。

    -map 0:v:0 -map 0:a:0? 只取首视频流+可选首音频流——mkv 常见字幕/附件轨
    进 mp4 会 mux 失败；remux 全程 -c copy（零转码）。
    """
    exe = locate_ffmpeg(ffmpeg_exe)
    if exe is None:
        raise RuntimeError(
            "ffmpeg not found (set SOPHOS_FFMPEG_EXE, install to PATH, "
            "or put ffmpeg under tools/ffmpeg-*/bin)")
    cmd = [str(exe), "-hide_banner", "-nostdin", "-loglevel", "error",
           "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?"]
    if mode == "remux":
        cmd += ["-c", "copy"]
    else:  # transcode
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
                "-c:a", "aac"]
    cmd += ["-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"]
    return cmd


def iter_ffmpeg_pipe(cmd: list[str], mode: str = "pipe"):
    """执行 ffmpeg 并逐块产出 stdout；受并发信号量限流。

    客户端断开 → Starlette 关闭生成器 → GeneratorExit → finally 终止子进程
    并释放信号量（防僵尸 ffmpeg 堆积）。stderr 落临时文件：不读会塞满管道
    缓冲导致 ffmpeg 阻塞，失败时取出尾部用于诊断（R4：随 StreamFailure 抛出，
    mode 参与 error code 语义：remux→STREAM_FAILED、transcode→TRANSCODE_FAILED）。
    """
    sem = _concurrency_semaphore()
    sem.acquire()
    proc: subprocess.Popen | None = None
    try:
        with tempfile.TemporaryFile() as errf:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
            try:
                while True:
                    chunk = proc.stdout.read1(_CHUNK)
                    if not chunk:
                        break
                    yield chunk
                ret = proc.wait(timeout=30)
                if ret != 0:
                    errf.seek(0)
                    tail = errf.read()[-500:].decode("utf-8", errors="replace")
                    raise StreamFailure(f"{mode} failed (code {ret}): {tail}",
                                        return_code=ret, stderr_tail=tail)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
    finally:
        sem.release()


def stream_mode_header(mode: str) -> dict[str, str]:
    return {_STREAM_MODE_HEADER: mode}
