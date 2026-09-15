"""下载 ONNX 模型到 data/models/（M3）。

来源：insightface 官方模型包（github release，非商业研究许可）。
- buffalo_s（默认，~30MB）：det_500m.onnx（检测）+ w600k_mbf.onnx（MobileFaceNet 特征）
                           + genderage.onnx（性别/年龄）
- buffalo_l（--pkg buffalo_l，~280MB）：det_10g.onnx（更准的检测）+ w600k_r50.onnx + genderage.onnx

用法（在项目根运行）：
    python scripts/download_models.py                 # 下载 buffalo_s
    python scripts/download_models.py --pkg buffalo_l # 下载 buffalo_l
    python scripts/download_models.py --list          # 仅列出已装模型

国内网络慢时：脚本尊重 HTTPS_PROXY 环境变量；也可手动下载 zip 后
用 --zip <path> 指定本地包解压。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
URL_TMPL = "https://github.com/deepinsight/insightface/releases/download/v0.7/{pkg}.zip"

KEEP = {
    "buffalo_s": {"det_500m.onnx", "w600k_mbf.onnx", "genderage.onnx"},
    "buffalo_l": {"det_10g.onnx", "w600k_r50.onnx", "genderage.onnx"},
}


def download(url: str, dest: Path) -> None:
    print(f"downloading {url}")
    # 优先 curl（自带 CA 包；部分 Windows 环境 python 的 SSL 根证书不全）
    import subprocess
    rc = subprocess.run(["curl", "-L", "-sS", "-o", str(dest), url]).returncode
    if rc == 0 and dest.exists() and dest.stat().st_size > 1_000_000:
        print(f"  curl ok: {dest.stat().st_size / 1e6:.1f} MB")
        return
    print("  curl unavailable/failed, falling back to urllib")
    req = urllib.request.Request(url, headers={"User-Agent": "sophos/0.2"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                print(f"\r  {done / 1e6:.1f} / {total / 1e6:.1f} MB", end="", flush=True)
        print()


def extract(zip_path: Path, pkg: str, models_dir: Path) -> list[str]:
    models_dir.mkdir(parents=True, exist_ok=True)
    kept = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = Path(info.filename).name
            if name in KEEP[pkg]:
                target = models_dir / name
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                kept.append(f"{name} ({target.stat().st_size / 1e6:.1f} MB)")
    return kept


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pkg", choices=sorted(KEEP), default="buffalo_s")
    ap.add_argument("--models-dir", type=Path, default=PROJECT_ROOT / "data" / "models")
    ap.add_argument("--zip", type=Path, default=None, help="使用本地已下载的 zip 包")
    ap.add_argument("--list", action="store_true", help="仅列出已安装的模型")
    args = ap.parse_args()

    if args.list:
        for f in sorted(args.models_dir.glob("*.onnx")):
            print(f"{f.name}  {f.stat().st_size / 1e6:.1f} MB")
        return 0

    missing = KEEP[args.pkg] - {f.name for f in args.models_dir.glob("*.onnx")}
    if not missing:
        print("all models already present:", ", ".join(sorted(KEEP[args.pkg])))
        return 0

    if args.zip:
        zip_path = args.zip
    else:
        zip_path = Path(tempfile.gettempdir()) / f"{args.pkg}.zip"
        if not zip_path.exists() or zip_path.stat().st_size < 1_000_000:
            download(URL_TMPL.format(pkg=args.pkg), zip_path)

    kept = extract(zip_path, args.pkg, args.models_dir)
    print("installed:")
    for k in kept:
        print(" ", k)
    still = KEEP[args.pkg] - {f.name for f in args.models_dir.glob("*.onnx")}
    if still:
        print("MISSING (zip 内未找到):", ", ".join(sorted(still)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
