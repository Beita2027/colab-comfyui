import argparse
import json


def build_notebook(manifest: dict) -> dict:
    workspace_name = manifest.get("workspace_folder", "ComfyUI_Workspace")
    models = manifest["models"]
    downloads_py = json.dumps(
        [(m["repo_id"], m["filename"], m["min_gb"]) for m in models],
        ensure_ascii=False,
        indent=4,
    )

    return {
        "nbformat": 4,
        "nbformat_minor": 0,
        "metadata": {
            "colab": {"provenance": []},
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "language_info": {"name": "python"},
        },
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": [
                    f"# {manifest.get('title', 'Model Downloader')} -> Google Drive\n\n",
                    "- **运行模式**：纯 CPU（约 0.08 CU/hr，不消耗 GPU 额度）\n",
                    "- **校验机制**：自动跳过已完整同步的文件；若存在 `0 B` 残留占位会自动删除重下。\n",
                    "- **同步保障**：下载后先执行 `drive.flush_and_unmount()` 强制等待云端上传完成，再 `runtime.unassign()` 自动关机。",
                ],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [
                    "#@title 1. 挂载 Google Drive 并创建目录\n",
                    "from google.colab import drive\n",
                    "import os\n\n",
                    "drive.mount('/content/drive')\n",
                    f"DRIVE_ROOT = '/content/drive/MyDrive'\n",
                    f"MODELS_DIR = os.path.join(DRIVE_ROOT, '{workspace_name}', 'models')\n",
                    "for sub in ('diffusion_models', 'text_encoders', 'vae', 'loras', 'controlnet'):\n",
                    "    os.makedirs(os.path.join(MODELS_DIR, sub), exist_ok=True)\n",
                    f"os.makedirs(os.path.join(DRIVE_ROOT, '{workspace_name}', 'output'), exist_ok=True)\n",
                    f"os.makedirs(os.path.join(DRIVE_ROOT, '{workspace_name}', 'workflows'), exist_ok=True)\n",
                    "print('目录已就绪:', MODELS_DIR)",
                ],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [
                    "#@title 2. 高速拉取模型权重并校验体积\n",
                    "import os, subprocess, sys\n\n",
                    "subprocess.check_call([sys.executable, '-m', 'pip', 'install', '-q', 'huggingface_hub', 'hf_transfer'])\n",
                    "os.environ['HF_HUB_DISABLE_XET'] = '1'\n",
                    "os.environ['HF_HUB_ENABLE_HF_TRANSFER'] = '1'\n",
                    "from huggingface_hub import hf_hub_download\n\n",
                    f"downloads = {downloads_py}\n\n",
                    "for idx, (repo_id, filename, min_gb) in enumerate(downloads, 1):\n",
                    "    target_path = os.path.join(MODELS_DIR, filename)\n",
                    "    if os.path.exists(target_path):\n",
                    "        size_gb = os.path.getsize(target_path) / (1024 ** 3)\n",
                    "        if size_gb >= min_gb:\n",
                    "            print(f'[{idx}/{len(downloads)}] 已完整存在，跳过: {filename} ({size_gb:.2f} GB)', flush=True)\n",
                    "            continue\n",
                    "        print(f'[{idx}/{len(downloads)}] 检测到残留文件 ({size_gb:.2f} GB < {min_gb} GB)，删除重下: {filename}', flush=True)\n",
                    "        os.remove(target_path)\n",
                    "    print(f'[{idx}/{len(downloads)}] 正在下载 {repo_id}/{filename} ...', flush=True)\n",
                    "    out = hf_hub_download(repo_id=repo_id, filename=filename, local_dir=MODELS_DIR, force_download=True)\n",
                    "    size_gb = os.path.getsize(out) / (1024 ** 3)\n",
                    "    print(f'[{idx}/{len(downloads)}] 本地写入完成: {out} ({size_gb:.2f} GB)', flush=True)\n\n",
                    "print('全部文件下载写入完成，准备强制同步到 Google Drive 云端！')",
                ],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [
                    "#@title 3. 强制等待 Drive 同步刷盘完成，然后自动关机\n",
                    "from google.colab import drive, runtime\n",
                    "print('正在等待 Google Drive 将所有文件同步到云端，请勿关闭页面...')\n",
                    "drive.flush_and_unmount()\n",
                    "print('Drive 同步完成，正在释放 Colab 运行时...')\n",
                    "runtime.unassign()",
                ],
            },
        ],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    with open(args.manifest, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    nb = build_notebook(manifest)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(nb, f, ensure_ascii=False, indent=2)
    print(f"Generated {args.out}")


if __name__ == "__main__":
    main()
