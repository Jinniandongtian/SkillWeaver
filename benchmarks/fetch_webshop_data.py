"""一键下载 Princeton WebShop 官方 1,000 商品数据集（items_shuffle_1000 / items_ins_v2_1000 / items_human_ins）。

自动按优先级尝试多个官方/HuggingFace 镜像源（含 hf-mirror 国内加速源）。
下载完成后，`benchmarks/webshop_data.py` 会自动无缝切换至 Princeton 官方 1,000 商品真实 Amazon 数据集！
"""

from __future__ import annotations

from pathlib import Path

import requests

DATA_DIR = Path(__file__).resolve().parent / "data" / "webshop"

FILES = {
    "items_shuffle_1000.json": [
        "https://hf-mirror.com/datasets/HongbangYuan/webshop/resolve/main/items_shuffle_1000.json",
        "https://huggingface.co/datasets/HongbangYuan/webshop/resolve/main/items_shuffle_1000.json",
        "https://hf-mirror.com/datasets/zhangdw/webshop/resolve/main/items_shuffle_1000.json",
        "https://huggingface.co/datasets/zhangdw/webshop/resolve/main/items_shuffle_1000.json",
    ],
    "items_ins_v2_1000.json": [
        "https://hf-mirror.com/datasets/HongbangYuan/webshop/resolve/main/items_ins_v2_1000.json",
        "https://huggingface.co/datasets/HongbangYuan/webshop/resolve/main/items_ins_v2_1000.json",
        "https://hf-mirror.com/datasets/zhangdw/webshop/resolve/main/items_ins_v2_1000.json",
        "https://huggingface.co/datasets/zhangdw/webshop/resolve/main/items_ins_v2_1000.json",
    ],
    "items_human_ins.json": [
        "https://hf-mirror.com/datasets/HongbangYuan/webshop/resolve/main/items_human_ins.json",
        "https://huggingface.co/datasets/HongbangYuan/webshop/resolve/main/items_human_ins.json",
        "https://hf-mirror.com/datasets/zhangdw/webshop/resolve/main/items_human_ins.json",
        "https://huggingface.co/datasets/zhangdw/webshop/resolve/main/items_human_ins.json",
    ],
}


def download_file(fname: str, urls: list[str]) -> None:
    dst = DATA_DIR / fname
    if dst.exists() and dst.stat().st_size > 1024:
        print(f"[skip] Already exists: {dst} ({dst.stat().st_size:,} bytes)")
        return
    last_err: Exception | None = None
    for url in urls:
        try:
            print(f"[try] {url}")
            r = requests.get(url, timeout=60, stream=True, allow_redirects=True)
            r.raise_for_status()
            tmp = dst.with_suffix(".tmp")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            if tmp.stat().st_size < 1024:
                tmp.unlink(missing_ok=True)
                raise ValueError(f"Downloaded file too small ({tmp.stat().st_size} bytes)")
            tmp.replace(dst)
            print(f"[ok] Saved {dst} ({dst.stat().st_size:,} bytes)")
            return
        except Exception as e:
            last_err = e
            print(f"[warn] Mirror failed ({type(e).__name__}: {e})")
    raise RuntimeError(f"Failed to download {fname} from all mirrors: {last_err}")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for fname, urls in FILES.items():
        download_file(fname, urls)


if __name__ == "__main__":
    main()
