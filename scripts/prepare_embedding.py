"""下载并校验 BGE 中文向量模型，不覆盖已有模型。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4

import httpx

MODEL = "BAAI/bge-small-zh-v1.5"
REVISION = "7999e1d3359715c523056ef9478215996d62a620"
TARGET = Path(__file__).resolve().parents[1] / "data" / "models" / "embedding"
# 权重用 SHA256，其余文件用上游提交中记录的 Git blob ID。
FILES = {
    "model.safetensors": "354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026",
    "1_Pooling/config.json": "e25f4f3261cf0c6156611f5b5fdba0825859f4f3",
    "config.json": "f79ec8dfc5812a1d5d7d2e69253eb9054be2246d",
    "config_sentence_transformers.json": "dcb0c0d97d09b930d13600b1a773ddb27e441aab",
    "modules.json": "952a9b81c0bfd99800fabf352f69c7ccd46c5e43",
    "sentence_bert_config.json": "ea85692bff64b0d1917833c31ddbca8ab10f5455",
    "special_tokens_map.json": "a8b3208c2884c4efb86e49300fdd3dc877220cdf",
    "tokenizer.json": "cdb3043fc938fc918c06e66cf704c2ba58f88747",
    "tokenizer_config.json": "3a59388f0fd1bd22dec2ce7902c1be8e1fb84107",
    "vocab.txt": "ca4f9781030019ab9b253c6dcb8c7878b6dc87a5",
}


def check(path, name):
    expected = FILES[name]
    if len(expected) == 64:
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
    else:
        data = path.read_bytes()
        actual = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    if actual != expected:
        raise ValueError(f"{name} 校验失败")


def download(folder, name):
    path = folder / name
    path.parent.mkdir(exist_ok=True)
    for base in (f"https://huggingface.co/{MODEL}/resolve/{REVISION}",
                 f"https://www.modelscope.cn/models/{MODEL}/resolve/master"):
        try:
            with httpx.stream("GET", f"{base}/{name}", follow_redirects=True, timeout=60) as resp:
                resp.raise_for_status()
                with path.open("wb") as stream:
                    for chunk in resp.iter_bytes():
                        stream.write(chunk)
            check(path, name)
            print(f"校验通过 {name}", flush=True)
            return
        except (httpx.HTTPError, ValueError) as exc:
            print(base.split("/")[2], name, type(exc).__name__, flush=True)
    raise RuntimeError(f"无法下载并校验 {name}")


def install(folder, target):
    # Windows 临时目录可能仅允许创建者访问。复制到同级普通目录以继承项目权限。
    stage = target.with_name(f".embedding-{uuid4().hex}")
    try:
        shutil.copytree(folder, stage)
        stage.rename(target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main():
    if TARGET.exists():
        for name in FILES:
            check(TARGET / name, name)
        print(f"本地模型已校验 {TARGET}")
        return
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TARGET.parent) as temp:
        folder = Path(temp) / "embedding"
        folder.mkdir()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda name: download(folder, name), FILES))
        metadata = {"model": MODEL, "revision": REVISION, "sha256": FILES["model.safetensors"]}
        (folder / "datapilot_model.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        install(folder, TARGET)
    print(f"本地模型已就绪 {TARGET}")


if __name__ == "__main__":
    main()
