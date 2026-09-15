"""视频在线播放辅助（M2 实现，转码为 M7 可选项）。

设计（docs/ARCHITECTURE.md §3.5、ADR-010）：
- /api/videos/{id}/stream 直接流式返回 video.path 源文件（只读，不复制）
- Starlette FileResponse 内置 HTTP Range 支持（进度条拖动可用）
- MVP 仅直出浏览器原生可播格式；其余 415 FORMAT_UNSUPPORTED（M7 评估 ffmpeg 转码）
"""
from __future__ import annotations

from pathlib import Path

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}


def media_type_for(path: str) -> str | None:
    return MIME_BY_EXT.get(Path(path).suffix.lower())
