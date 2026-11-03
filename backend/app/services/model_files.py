"""模型版本只新增不覆盖；参数完整落盘后才公开元数据。"""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
from pathlib import Path

import numpy as np


def _exclusive_file(path: Path, payload: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_version(models_dir: Path, arrays: dict, metadata: dict, *, preferred: str | None = None) -> dict:
    output = Path(models_dir) / "personalizer"
    output.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    np.savez(buffer, **arrays)
    payload = buffer.getvalue()
    if preferred is not None and re.fullmatch(r"v\d+", preferred) is None:
        raise ValueError("invalid preferred model version")
    for attempt in range(100):
        numbers = [int(match.group(1)) for path in output.iterdir()
                   if (match := re.fullmatch(r"v(\d+)\.(?:npz|meta\.json)", path.name))]
        version = preferred if preferred and attempt == 0 else f"v{max(numbers, default=0) + 1}"
        meta_path = output / f"{version}.meta.json"
        if meta_path.exists():
            continue
        result = {**metadata, "version": version}
        serialized = json.dumps(result, ensure_ascii=False, indent=1, allow_nan=False).encode()
        try:
            _exclusive_file(output / f"{version}.npz", payload)
        except FileExistsError:
            continue
        _exclusive_file(meta_path, serialized)
        return result
    raise RuntimeError("model version allocation is busy")
