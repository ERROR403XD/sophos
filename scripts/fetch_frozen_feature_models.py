"""下载固定提交的公开 DINO 对照模型；不读取私有数据、不修改生产模型。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MODELS = {
    "dinov2-small": {
        "repository": "onnx-community/dinov2-small",
        "revision": "8b1f705a3a7f6f062f6bdd21986c1583d3ef105d",
        "files": {
            "onnx/model.onnx": "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a",
            "onnx/model_quantized.onnx": "c179f8f7f592449c4c1bca4cd124a7538021428c5ffb89afde9503935b197efb",
            "config.json": None,
            "preprocessor_config.json": None,
        },
    },
    "dinov3-vits16": {
        "repository": "onnx-community/dinov3-vits16-pretrain-lvd1689m-ONNX",
        "revision": "48988dfe73065df8d6f5ccc0edc7c8bcf307de41",
        "files": {
            "onnx/model.onnx": "bb75e9e30ff382ecdbd150266445ab41272be4acc85fd3563218dd89781e36da",
            "onnx/model.onnx_data": "1eff0bb9f4fdef831ca61c8bc2b5c88d8cc21ef4756d3b483d9b9c15d8d5d27f",
            "onnx/model_quantized.onnx": "7686e8c849202c4fdd67d1cd336449c29bdddbcca535d765d3014f50d04d516d",
            "onnx/model_quantized.onnx_data": "51572f7fc3c272eb574a70509ea1eeb7e674e5ca2cd96fec1632edb38983d529",
            "config.json": None,
            "preprocessor_config.json": None,
        },
    },
}


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download(output: Path, name: str, specification: dict, filename: str, expected: str | None) -> dict:
    destination = output / name / filename
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and expected is not None:
        actual = checksum(destination)
        if actual != expected:
            raise ValueError(f"existing asset cannot be verified: {name}/{filename}")
        return {"file": filename, "sha256": actual, "bytes": destination.stat().st_size}
    temporary = None
    try:
        url = (f"https://huggingface.co/{specification['repository']}/resolve/"
               f"{specification['revision']}/{filename}")
        with urllib.request.urlopen(url, timeout=60) as response:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".download-", delete=False) as stream:
                temporary = Path(stream.name)
                for block in iter(lambda: response.read(1024 * 1024), b""):
                    stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
        actual = checksum(temporary)
        if expected is not None and actual != expected:
            raise ValueError(f"downloaded model hash mismatch: {name}/{filename}")
        if filename.endswith(".json"):
            json.loads(temporary.read_text(encoding="utf-8"))
        if destination.exists():
            if checksum(destination) != actual:
                raise ValueError(f"existing asset differs from pinned source: {name}/{filename}")
        else:
            os.link(temporary, destination)
        result = {"file": filename, "sha256": actual, "bytes": destination.stat().st_size}
        print(json.dumps({"model": name, **result}), flush=True)
        return result
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError(f"public asset download failed: {name}/{filename}") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def fetch(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for name, specification in MODELS.items():
            recorded = manifest["models"][name]
            if recorded["repository"] != specification["repository"] or recorded["revision"] != specification["revision"]:
                raise ValueError("existing model manifest uses a different source")
            if {item["file"] for item in recorded["files"]} != set(specification["files"]):
                raise ValueError("existing model manifest has incomplete coverage")
            for item in recorded["files"]:
                expected = specification["files"][item["file"]] or item["sha256"]
                if checksum(output / name / item["file"]) != expected or item["sha256"] != expected:
                    raise ValueError("existing model manifest checksum mismatch")
        return manifest
    manifest = {"protocol": "sophos-frozen-feature-models-v1", "models": {}, "production_model_directory_modified": False}
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = [(name, executor.submit(download, output, name, specification, filename, expected))
                   for name, specification in MODELS.items() for filename, expected in specification["files"].items()]
        for name, specification in MODELS.items():
            manifest["models"][name] = {"repository": specification["repository"], "revision": specification["revision"], "files": []}
        for name, future in pending:
            manifest["models"][name]["files"].append(future.result())
    with manifest_path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    if json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
        raise ValueError("saved manifest differs from downloaded assets")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    result = fetch(arguments.output)
    print(json.dumps({"models": list(result["models"]), "verified": True}), flush=True)
