---
name: colab-comfyui-runner
description: End-to-end Google Colab + Google Drive + ComfyUI workflow orchestrator with strict Compute Unit (CU) protection. Use when the user wants to check Colab quota/GPUs, evaluate model VRAM feasibility, pre-stage models to Google Drive on CPU, deploy ComfyUI (Web UI or Headless API) on-demand, and auto-shutdown GPUs to avoid wasting quota.
metadata:
  version: "0.2.2"
---

# Colab + Drive + ComfyUI Runner (v0.2.2)

Orchestrate remote ComfyUI image/video workflows on Google Colab while keeping GPU Compute Unit (CU) consumption at **0** during setup, model evaluation, and idle periods.

## Hard Rules (Zero-Mistake Guardrails)

1. **Never start a GPU unprompted.** Stages 0–1 must consume **0 CU**. Stage 2 (downloading weights to Google Drive) must use **CPU-only** (~0.08 CU/hr). Only provision a GPU after the user explicitly confirms **"开始部署"** (or equivalent).
2. **Never use `colab drivemount` for large model transfers.** On Windows / headless CLI it can fail with HTTP `400`, and opening `colab url` in a browser creates a separate VM from the CLI session. Always upload a self-contained `.ipynb` via `gdrive mutate upload --mime-type "application/vnd.google.colaboratory"` and hand the user the direct `https://colab.research.google.com/drive/<FILE_ID>` link.
3. **Always guard against DriveFS `0 B` placeholders.** Any Colab notebook writing large files (`>1 GB`) to `/content/drive/MyDrive/...` MUST:
   - Validate existing files against a `min_gb` threshold (delete and re-download if `< min_gb`);
   - Call `drive.flush_and_unmount()` **before** `runtime.unassign()` so Colab blocks until DriveFS finishes uploading all cached bytes to cloud storage.
4. **Never run multi-minute jobs over a single `colab exec` stream.** `colab exec` uses a Jupyter WebSocket that can drop (`RuntimeError: Connection was lost.`). For long CLI tasks, launch them in the background (`nohup` / `subprocess.Popen` to a log file) and poll with short `colab exec` calls. On Windows PowerShell, always pipe Python via a single-quoted heredoc (`@' ... '@ | & $c exec -s <session>`) to avoid PowerShell parsing `|`.
5. **Always set `HF_HUB_DISABLE_XET=1` for bulk Hugging Face downloads.** Unauthenticated Xet CAS (`xet_get`) can hit `429 Too Many Requests` on large safetensors files; disabling Xet forces standard HTTPS CDN transfers.
6. **Never use T4 for MiniMax-H3 (`fp8_scaled` / `nvfp4`) video generation.** T4 (Turing) lacks native BF16/FP8 tensor ops and falls back to software-emulated FP8 → FP32, taking >11 minutes per single sampling step at 720p. Always use **L4 / A100 / H100 / G4**.
7. **Always sync external jobs to the Colab dashboard.** Whenever running tasks via `colab-cli` scripts outside the built-in worker, call `track_external_job` at start, completion, or failure so the user can see live status in the **Colab 控制台** job queue.
8. **Always verify 3-way closure.** After any Colab run finishes, verify:
   - `gdrive readonly quota` (expected storage increase),
   - `gdrive readonly search` / `tree` (no `0 B` placeholders),
   - `colab sessions` (`0` active sessions) + `colab usage` (report remaining CU).

---

## Stage 0: Local Dual-Auth & Baseline Check (0 CU)

1. **Google Drive CLI (`gdrive`) — 未安装 / 未连接状态处理**
   - Check `list_plugin_accounts` for `gdrive`:
     - **If `gdrive` plugin is NOT installed**: emit `<plugin-card catalog-id="antigravity-plugins-official/plugin/gdrive"></plugin-card>` on its own line, ask the user to install and sign in, and **pause** before Stage 2.
     - **If `gdrive` plugin is installed but NOT signed in** (or `gdrive readonly quota` fails with auth/401/403): prompt the user to click **Sign in** on the Google Drive plugin card (or run `gdrive auth login` if CLI-managed) and wait for confirmation.
   - Initialize `gdrive` once if needed (check `<plugins_dir>/gdrive/skills/gdrive/scripts/gdrive.cmd --version` on Windows or `gdrive --version`).
   - Run baseline check:
     ```powershell
     gdrive readonly quota
     gdrive readonly ls --max 30
     ```
2. **Google Colab CLI (`google-colab-cli`) — 未安装 / 未登录 / 授权过期处理**
   - **If `colab.exe` is missing**: check Python (`3.12+` required) and `uv`, then install into an isolated workspace venv:
     ```powershell
     uv venv --python 3.12 .venv-colab
     uv pip install --python .venv-colab\Scripts\python.exe google-colab-cli
     ```
   - **If `colab.exe usage` prompts for OAuth / returns 401 / fails with expired credentials**: run `colab.exe usage` as a background task, extract the `https://accounts.google.com/o/oauth2/auth?...` URL from the log, hand it to the user to authorize, and pass their returned authorization code via `send_input`. Do not proceed to Stage 1 until `colab.exe usage` returns a valid `Current balance:` figure.
   - Confirm zero active billing:
     ```powershell
     colab.exe sessions
     colab.exe usage
     ```

---

## Stage 1: Model Size & Hardware Feasibility Gate (0 CU)

1. Query Hugging Face Tree API for exact file paths and sizes (never guess filenames or sizes):
   ```powershell
   .\scripts\check_hf_models.ps1 -RepoId "Comfy-Org/MiniMax-H3" -Filter "fp8|int8|nvfp4|vae"
   ```
2. Compare total size, single-file size, and peak VRAM against Colab hardware:
   - **T4 (15 GB)** / **L4 (24 GB)** / **A100 (40 GB / 80 GB)** / **H100 (80 GB)** / **G4 (RTX PRO 6000, 96 GB)**.
   - Reject configurations that exceed VRAM without layer offloading (e.g., `MAGI-2-preview-NVFP4` requires ~90.2 GiB peak VRAM with no partial offloading → incompatible with A100/H100) or exceed High-RAM (~83 GB).
3. **Gate 1**: Present the hardware/VRAM/size table to the user and wait for confirmation of the exact model manifest JSON (e.g., `templates/minimax_h3_manifest.json`).

---

## Stage 2: CPU-Only Model Staging to Google Drive (~0.08 CU/hr)

1. Generate the downloader notebook from the confirmed manifest:
   ```powershell
   python scripts/generate_downloader_nb.py --manifest templates/minimax_h3_manifest.json --out Download_Models_to_Drive.ipynb
   ```
2. Upload to Google Drive as a Colab notebook:
   ```powershell
   gdrive mutate upload Download_Models_to_Drive.ipynb --mime-type "application/vnd.google.colaboratory"
   ```
3. Give the user the direct link (`https://colab.research.google.com/drive/<FILE_ID>`) and instruct them to:
   - Keep the default **CPU** runtime (no GPU);
   - Click **Runtime -> Run all** (代码执行程序 -> 全部运行) and approve Drive access;
   - Reply **"核对"** once the notebook finishes and auto-unassigns.
4. **Triple Verification** (0 CU):
   - `gdrive readonly quota` (verify total used GB matches manifest sum),
   - `gdrive readonly search` for each large file (confirm no `0 B` files),
   - `colab.exe sessions` & `colab.exe usage` (confirm `Active assignments: 0`).

---

## Stage 3: On-Demand GPU Deployment & Execution (Gate 2)

1. **Gate 2**: Wait for the user to say **"开始部署"** before provisioning any GPU.
2. Generate and upload the ComfyUI deployment notebook (`extra_model_paths.yaml` mapped to `/content/drive/MyDrive/ComfyUI_Workspace/models/` so zero models are re-downloaded):
   ```powershell
   python scripts/generate_comfyui_nb.py --gpu A100 --out ComfyUI_Deploy_Colab.ipynb
   gdrive mutate upload ComfyUI_Deploy_Colab.ipynb --parent <WORKSPACE_FOLDER_ID> --mime-type "application/vnd.google.colaboratory"
   ```
3. **Auto-populate & patch official workflows** into `/content/ComfyUI/user/default/workflows/` (fresh ComfyUI has an empty workflows folder):
   - Fetch templates from `https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/templates/` (e.g., `image_minimax_h3_image_t2i.json`, `image_minimax_h3_image_edit.json`, `video_minimax_h3_t2v.json`, `video_minimax_h3_i2v.json`, `video_minimax_h3_r2v.json`).
   - Replace template default filenames (such as `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`, `minimax_h3_video_vae_int8_convrot.safetensors`, `minimax_h3_fl2va_pruned_int8_convrot.safetensors`) with the quantized filenames present in the manifest so workflows run without missing-model errors.
4. Support two execution modes inside the notebook:
   - **Mode A (Web UI)**: Launch ComfyUI with `--listen 0.0.0.0 --port 8188 --enable-cors-header` and `cloudflared tunnel --protocol http2 --url http://127.0.0.1:8188` (prevents frontend loading-screen freeze on QUIC/CORS). Note: Colab may reclaim CLI sessions running public tunnels; prefer Mode B for unattended batch runs.
   - **Mode B (Headless API)**: Background ComfyUI server (`127.0.0.1:8188`) submitting `workflow_api.json` to `/prompt` and polling `/history/{prompt_id}`, writing outputs directly to `ComfyUI_Workspace/output/` on Drive (or downloading via `colab download`).

---

## Stage 4: Output Retrieval & Mandatory Shutdown (0 CU)

1. Ensure the user runs the final shutdown cell (`drive.flush_and_unmount()` + `runtime.unassign()`), or run `colab.exe stop` if launched via CLI.
2. Download generated images/videos locally if requested:
   ```powershell
   gdrive readonly ls <OUTPUT_FOLDER_ID>
   gdrive readonly download <FILE_ID> --out <LOCAL_PATH>
   ```
3. Run final billing check:
   ```powershell
   colab.exe sessions
   colab.exe usage
   ```
   Report remaining CU and confirm `0` active assignments.

---

## Changelog

- **v0.2.2**: Added in-panel **Switch Account / Logout / OAuth Re-login** flow in `Colab Compute Studio` and unified spinner progress indicators across all async receipt-waiting buttons, toast bar, and active status badges.
- **v0.2.1**: Upgraded `colab-comfyui` MCP server to background parallel polling + in-memory cache (`fast_snapshot`) for instant `<20ms` UI responses, removed global click-blocking lock, and added optimistic UI + button-level spinner receipt states.
- **v0.2.0**: Added explicit unauthenticated / disconnected state handling for Google Drive (`gdrive` plugin card + sign-in check) and Google Colab CLI (auto-install + OAuth flow); synchronized versioning with `colab-comfyui` dashboard plugin.
- **v0.1.0**: Initial 5-stage SOP with CPU-only Drive staging, `HF_HUB_DISABLE_XET=1`, `drive.flush_and_unmount()`, T4 MiniMax-H3 prohibition, and `track_external_job` dashboard sync.
