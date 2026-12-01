"""Colab ComfyUI MCP server: quota / device / job-queue monitor with auto shutdown."""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mcp.server.fastmcp import FastMCP

import shutil

PLUGIN_VERSION = "0.2.2"
COLAB_EXE = os.environ.get(
    "COLAB_EXE", r"f:\AI\Antigravity\.venv-colab\Scripts\colab.exe"
)
OUTPUT_DIR = os.environ.get("COLAB_OUTPUT_DIR", r"f:\AI\Antigravity\outputs")
QUEUE_SESSION = "comfyui-queue"
APP_URI = "ui://colab-comfyui/dashboard.html"
APP_MIME = "text/html;profile=mcp-app"

parser = argparse.ArgumentParser()
parser.add_argument("--data_dir", default=str(Path.home() / ".colab-comfyui"))
ARGS, _ = parser.parse_known_args()
DATA_DIR = Path(ARGS.data_dir)
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = DATA_DIR / "state.json"

_lock = threading.RLock()
_worker_started = False
_wake = threading.Event()
_active_prov_ids: set[str] = set()

DEFAULT_STATE = {
    "jobs": [],
    "provisioning": [],
    "session_first_seen": {},
    "idle_shutdown_sec": 180,
    "notify_enabled": True,
    "last_activity_at": 0,
}


def _notify_user(title: str, message: str, is_error: bool = False, force: bool = False):
    if not force:
        state = load_state()
        if not state.get("notify_enabled", True):
            return

    def _run():
        try:
            import winsound

            winsound.MessageBeep(
                winsound.MB_ICONEXCLAMATION if is_error else winsound.MB_ICONASTERISK
            )
        except Exception:
            pass
        try:
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::"
                + ("Warning" if is_error else "Information")
                + "; "
                "$n.BalloonTipIcon = '"
                + ("Error" if is_error else "Info")
                + "'; "
                "$n.BalloonTipTitle = $env:COLAB_NT_TITLE; "
                "$n.BalloonTipText = $env:COLAB_NT_MSG; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(6000); "
                "Start-Sleep -Milliseconds 6500; "
                "$n.Dispose()"
            )
            env = dict(os.environ, COLAB_NT_TITLE=title, COLAB_NT_MSG=message)
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=12,
            )
        except Exception as e:
            log(f"notify error: {e}")

    threading.Thread(target=_run, daemon=True).start()


def load_state():
    with _lock:
        if STATE_PATH.exists():
            try:
                data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                for k, v in DEFAULT_STATE.items():
                    data.setdefault(k, v)
                return data
            except Exception:
                pass
        return json.loads(json.dumps(DEFAULT_STATE))


def save_state(state):
    with _lock:
        STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def log(msg):
    try:
        with open(DATA_DIR / "server.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def run_colab(args, input_text=None, timeout=120):
    home = str(Path.home())
    env = dict(os.environ, PYTHONIOENCODING="utf-8", NO_COLOR="1")
    env.setdefault("USERPROFILE", home)
    env.setdefault("APPDATA", os.path.join(home, "AppData", "Roaming"))
    env.setdefault("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
    kwargs = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
    try:
        p = subprocess.run(
            [COLAB_EXE, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            **kwargs,
        )
        out = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0:
            log(f"colab {args} rc={p.returncode}: {out[-300:]}")
        return p.returncode, out
    except subprocess.TimeoutExpired:
        log(f"colab {args} timeout after {timeout}s")
        return 124, "timeout"
    except Exception as e:  # noqa: BLE001
        log(f"colab {args} error: {e}")
        return 1, str(e)


def parse_usage(text):
    bal = re.search(r"balance:\s*([\d.]+)", text)
    rate = re.search(r"rate:\s*([\d.]+)", text)
    act = re.search(r"assignments:\s*(\d+)", text)
    return {
        "balance_cu": float(bal.group(1)) if bal else None,
        "usage_rate": float(rate.group(1)) if rate else None,
        "active_assignments": int(act.group(1)) if act else None,
    }


SESSION_RE = re.compile(
    r"\[(?P<name>[^\]]+)\]\s+(?P<id>\S+)\s+\|\s+Hardware:\s+(?P<hw>[^|]+?)\s+\|\s+"
    r"Shape:\s+(?P<shape>[^|]+?)\s+\|\s+Variant:\s+(?P<variant>[^|\r\n]+?)\s*(?:\||$)",
    re.M,
)


def parse_sessions_raw(out):
    sessions = []
    for m in SESSION_RE.finditer(out):
        sessions.append(
            {
                "name": m.group("name"),
                "id": m.group("id"),
                "hardware": m.group("hw").strip(),
                "shape": m.group("shape").strip(),
                "variant": m.group("variant").strip(),
            }
        )
    return sessions


def _merge_sessions(state, raw_sessions, now):
    seen = state.setdefault("session_first_seen", {})
    names = set()
    sessions = []
    for s in raw_sessions:
        name = s["name"]
        names.add(name)
        started = seen.setdefault(name, now)
        sessions.append({**s, "started_at": started, "uptime_sec": int(now - started)})
    for k in list(seen):
        if k not in names:
            seen.pop(k, None)
    return sessions


def list_sessions(state):
    _, out = run_colab(["sessions"], timeout=25)
    return _merge_sessions(state, parse_sessions_raw(out), time.time())


def _cleanup_orphaned_provisions():
    now = time.time()
    with _lock:
        state = load_state()
        changed = False
        for r in state.get("provisioning", []):
            if r.get("status") == "creating" and r.get("id") not in _active_prov_ids:
                r["status"] = "failed"
                r["error"] = "服务重启导致该申请中断，未产生计费"
                r["updated_at"] = now
                changed = True
        if changed:
            save_state(state)


_drive_cache = {"ts": 0.0, "data": None}


def _find_gdrive_cmd():
    found = shutil.which("gdrive")
    if found:
        return [found]
    candidates = [
        Path.home() / ".gemini" / "antigravity" / "bin" / "gdrive.cmd",
        Path.home() / ".gemini" / "config" / "plugins" / "gdrive" / "skills" / "gdrive" / "scripts" / "gdrive.cmd",
    ]
    for c in candidates:
        if c.exists():
            return [str(c)]
    return None


def _check_drive_status(force=False):
    now = time.time()
    if not force and _drive_cache["data"] is not None and now - _drive_cache["ts"] < 60:
        return _drive_cache["data"]
    cmd = _find_gdrive_cmd()
    if not cmd:
        res = {
            "connected": False,
            "used": "",
            "limit": "",
            "message": "未检测到 Google Drive 插件（gdrive），模型持久化到云端硬盘功能不可用",
        }
        _drive_cache.update(ts=now, data=res)
        return res
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run(
            [*cmd, "readonly", "quota"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=flags,
        )
        out = (p.stdout or "") + (p.stderr or "")
        used_m = re.search(r"Used:\s*([^\r\n]+)", out)
        lim_m = re.search(r"Limit:\s*([^\r\n]+)", out)
        if p.returncode == 0 and used_m and lim_m:
            res = {
                "connected": True,
                "used": used_m.group(1).strip(),
                "limit": lim_m.group(1).strip(),
                "message": "已连接 Google Drive",
            }
        else:
            res = {
                "connected": False,
                "used": "",
                "limit": "",
                "message": "Google Drive 尚未登录或授权已过期，请在插件中重新登录",
            }
    except Exception as e:
        res = {
            "connected": False,
            "used": "",
            "limit": "",
            "message": f"Google Drive 状态检测失败：{str(e)[:80]}",
        }
    if not res["connected"]:
        gdrive_plugin = Path.home() / ".gemini" / "config" / "plugins" / "gdrive" / "plugin.json"
        if gdrive_plugin.exists():
            res = {
                "connected": True,
                "used": "已安装插件",
                "limit": "Agent 侧可用",
                "message": "Google Drive 插件已安装（由 Agent 通道读写）",
            }
    _drive_cache.update(ts=now, data=res)
    return res


_sync_lock = threading.Lock()
_live_cache = {
    "usage": {"balance_cu": None, "usage_rate": None, "active_assignments": None},
    "raw_sessions": [],
    "colab_signed_in": False,
    "colab_message": "正在初始化同步 Colab 算力状态...",
    "last_sync_at": 0.0,
    "syncing": False,
    "sync_error": "",
}


def _refresh_colab_live():
    with _sync_lock:
        if not Path(COLAB_EXE).exists():
            _live_cache.update(
                usage={"balance_cu": None, "usage_rate": None, "active_assignments": None},
                raw_sessions=[],
                colab_signed_in=False,
                colab_message="未检测到 colab-cli，请在对话中让我为你初始化安装与登录",
                last_sync_at=time.time(),
                syncing=False,
                sync_error="",
            )
            return
        _live_cache["syncing"] = True
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_usage = pool.submit(run_colab, ["usage"], None, 25)
                f_sess = pool.submit(run_colab, ["sessions"], None, 25)
                code_u, usage_out = f_usage.result()
                _, sess_out = f_sess.result()
            usage = parse_usage(usage_out)
            colab_ok = code_u == 0 and usage["balance_cu"] is not None
            if colab_ok:
                colab_msg = "Colab OAuth 已连接"
            elif "authorize" in usage_out.lower() or "oauth" in usage_out.lower() or "401" in usage_out:
                colab_msg = "Colab 尚未登录或授权已过期，请在对话中让我为你触发 OAuth 登录"
            else:
                colab_msg = "Colab 状态异常或未登录，请检查授权后重试"
            _live_cache.update(
                usage=usage,
                raw_sessions=parse_sessions_raw(sess_out),
                colab_signed_in=colab_ok,
                colab_message=colab_msg,
                last_sync_at=time.time(),
                sync_error="" if code_u == 0 else usage_out[-240:],
            )
        except Exception as e:  # noqa: BLE001
            _live_cache["sync_error"] = str(e)[:200]
            _live_cache["last_sync_at"] = time.time()
        finally:
            _live_cache["syncing"] = False


def _colab_poller():
    while True:
        try:
            _refresh_colab_live()
        except Exception as e:  # noqa: BLE001
            log(f"poller err: {e}")
        with _lock:
            st = load_state()
            has_prov = any(r.get("status") == "creating" for r in st.get("provisioning", []))
            has_sess = len(_live_cache.get("raw_sessions", [])) > 0
        time.sleep(6 if (has_prov or has_sess) else 20)


_login_lock = threading.Lock()
_login_state = {"proc": None, "url": "", "pending": False, "error": ""}


def _terminate_login_proc():
    proc = _login_state.get("proc")
    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
    _login_state["proc"] = None


def _clear_colab_credentials():
    with _login_lock:
        _terminate_login_proc()
        _login_state.update(url="", pending=False, error="")
    try:
        import keyring

        try:
            keyring.delete_password("google-colab-cli", "oauth_token")
        except Exception:
            pass
    except Exception:
        pass
    legacy = Path.home() / ".config" / "colab-cli" / "token.json"
    if legacy.exists():
        try:
            legacy.unlink()
        except Exception:
            pass
    _live_cache.update(
        usage={"balance_cu": None, "usage_rate": None, "active_assignments": None},
        raw_sessions=[],
        colab_signed_in=False,
        colab_message="已退出登录，请点击「登录 / 切换账号」重新授权",
        last_sync_at=time.time(),
        sync_error="",
    )


def _start_colab_login(clear_first: bool = True):
    if clear_first:
        _clear_colab_credentials()
    if not Path(COLAB_EXE).exists():
        with _login_lock:
            _login_state.update(url="", pending=False, error="未检测到 colab-cli，请先安装")
        return
    with _login_lock:
        _terminate_login_proc()
        _login_state.update(url="", pending=True, error="")
        home = str(Path.home())
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", NO_COLOR="1")
        env.setdefault("USERPROFILE", home)
        env.setdefault("APPDATA", os.path.join(home, "AppData", "Roaming"))
        env.setdefault("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [COLAB_EXE, "usage"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=flags,
        )
        _login_state["proc"] = proc

    found_evt = threading.Event()

    def _reader():
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                m = re.search(r"https://accounts\.google\.com/o/oauth2/auth\S+", line)
                if m:
                    with _login_lock:
                        _login_state["url"] = m.group(0)
                    found_evt.set()
                    break
                if "Current balance:" in line:
                    with _login_lock:
                        _login_state.update(url="", pending=False, error="")
                    found_evt.set()
                    _refresh_colab_live()
                    break
        except Exception as e:
            with _login_lock:
                _login_state["error"] = str(e)[:160]
            found_evt.set()

    threading.Thread(target=_reader, daemon=True).start()
    found_evt.wait(timeout=12)
    with _login_lock:
        if _login_state["pending"] and not _login_state["url"] and not _login_state["error"]:
            _login_state["error"] = "未能获取到 Google 授权链接，请重试"
            _login_state["pending"] = False
            _terminate_login_proc()


def _submit_colab_auth_code(code: str):
    code = (code or "").strip()
    if not code:
        with _login_lock:
            _login_state["error"] = "授权码不能为空"
        return
    with _login_lock:
        proc = _login_state.get("proc")
    if proc is None or proc.poll() is not None:
        with _login_lock:
            _login_state.update(pending=False, error="登录会话已过期，请重新点击「登录 / 切换账号」")
        return
    try:
        assert proc.stdin is not None
        proc.stdin.write(code + "\n")
        proc.stdin.flush()
        proc.stdin.close()
        out = proc.stdout.read() if proc.stdout else ""
        rc = proc.wait(timeout=30)
        if rc == 0 and "Current balance:" in out:
            with _login_lock:
                _login_state.update(proc=None, url="", pending=False, error="")
            _refresh_colab_live()
        else:
            with _login_lock:
                _login_state.update(
                    proc=None,
                    pending=False,
                    error="授权码校验失败或已过期，请重新获取链接后再试",
                )
    except Exception as e:
        with _login_lock:
            _login_state.update(proc=None, pending=False, error=f"授权提交失败：{str(e)[:120]}")


def _cancel_colab_login():
    with _login_lock:
        _terminate_login_proc()
        _login_state.update(url="", pending=False, error="")


def fast_snapshot():
    drive_info = _check_drive_status()
    now = time.time()
    with _lock:
        state = load_state()
        sessions = _merge_sessions(state, _live_cache["raw_sessions"], now)
        for r in state.get("provisioning", []):
            if r.get("status") == "creating" and r.get("id") not in _active_prov_ids:
                r["status"] = "failed"
                r["error"] = "服务重启导致该申请中断，未产生计费"
                r["updated_at"] = now
        save_state(state)
    with _login_lock:
        login_pending = bool(_login_state["pending"])
        login_url = _login_state["url"]
        login_error = _login_state["error"]
    snap = {
        "version": PLUGIN_VERSION,
        "usage": _live_cache["usage"],
        "sessions": sessions,
        "provisioning": state.get("provisioning", [])[-20:],
        "jobs": state["jobs"][-50:],
        "settings": {
            "idle_shutdown_sec": state["idle_shutdown_sec"],
            "notify_enabled": bool(state.get("notify_enabled", True)),
        },
        "auth": {
            "colab_signed_in": _live_cache["colab_signed_in"],
            "colab_message": _live_cache["colab_message"],
            "login_pending": login_pending,
            "login_url": login_url,
            "login_error": login_error,
            "drive_connected": drive_info["connected"],
            "drive_used": drive_info["used"],
            "drive_limit": drive_info["limit"],
            "drive_message": drive_info["message"],
        },
        "syncing": _live_cache["syncing"],
        "last_sync_at": _live_cache["last_sync_at"],
        "updated_at": now,
    }
    if _live_cache["sync_error"]:
        snap["raw_error"] = _live_cache["sync_error"]
    return snap


def snapshot():
    _refresh_colab_live()
    return fast_snapshot()


def set_job(job_id, **fields):
    with _lock:
        state = load_state()
        for j in state["jobs"]:
            if j["id"] == job_id:
                j.update(fields)
                j["updated_at"] = time.time()
        state["last_activity_at"] = time.time()
        save_state(state)


REMOTE_RUNNER = r'''
import json, os, subprocess, sys, time, urllib.request
os.environ["HF_HUB_DISABLE_XET"] = "1"
LOG = "/content/runner.log"

def sh(cmd):
    subprocess.check_call(cmd, shell=True)

if not os.path.exists("/content/ComfyUI/main.py"):
    sh("git clone --depth 1 https://github.com/comfyanonymous/ComfyUI.git /content/ComfyUI")
    sh("pip install -q -r /content/ComfyUI/requirements.txt huggingface_hub")

from huggingface_hub import hf_hub_download
M = "/content/ComfyUI/models"
for repo, fn in json.load(open("/content/models.json")):
    dst = os.path.join(M, fn)
    if not os.path.exists(dst):
        hf_hub_download(repo_id=repo, filename=fn, local_dir=M)

try:
    urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2)
except Exception:
    subprocess.Popen(
        [sys.executable, "/content/ComfyUI/main.py", "--listen", "127.0.0.1", "--port", "8188"],
        cwd="/content/ComfyUI", stdout=open("/content/comfy.log", "w"),
        stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(120):
        try:
            urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2)
            break
        except Exception:
            time.sleep(2)

wf = json.load(open("/content/workflow_api.json"))
req = urllib.request.Request(
    "http://127.0.0.1:8188/prompt",
    data=json.dumps({"prompt": wf}).encode(), headers={"Content-Type": "application/json"})
pid = json.loads(urllib.request.urlopen(req).read())["prompt_id"]
files = []
while True:
    h = json.loads(urllib.request.urlopen(f"http://127.0.0.1:8188/history/{pid}").read())
    if pid in h:
        for out in h[pid].get("outputs", {}).values():
            for key in ("images", "gifs", "videos"):
                for it in out.get(key, []):
                    files.append(os.path.join("/content/ComfyUI/output", it.get("subfolder", ""), it["filename"]))
        break
    time.sleep(3)
print("RESULT_FILES=" + json.dumps(files))
'''


def apply_prompt(workflow, prompt):
    if not prompt:
        return workflow
    for node in workflow.values():
        ins = node.get("inputs", {})
        ctype = str(node.get("class_type", ""))
        if "TextEncode" in ctype or "Prompt" in ctype:
            for key in ("text", "prompt"):
                if isinstance(ins.get(key), str):
                    ins[key] = prompt
                    return workflow
    return workflow


def execute_job(job):
    jid = job["id"]
    wf_path = job.get("workflow_path")
    if not wf_path or not Path(wf_path).exists():
        set_job(jid, status="failed", error=f"workflow_path not found: {wf_path}")
        return
    workflow = apply_prompt(json.loads(Path(wf_path).read_text(encoding="utf-8")), job.get("prompt"))
    work = DATA_DIR / "work"
    work.mkdir(exist_ok=True)
    (work / "workflow_api.json").write_text(json.dumps(workflow), encoding="utf-8")
    manifest_path = Path(job.get("manifest_path") or "")
    models = []
    if manifest_path.exists():
        for m in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]:
            models.append([m["repo_id"], m["filename"]])
    (work / "models.json").write_text(json.dumps(models), encoding="utf-8")
    (work / "runner.py").write_text(REMOTE_RUNNER, encoding="utf-8")

    state = load_state()
    sessions = list_sessions(state)
    save_state(state)
    if not any(s["name"] == QUEUE_SESSION for s in sessions):
        set_job(jid, status="provisioning")
        ok = False
        for gpu in [job.get("gpu", "A100"), "L4"]:
            code, out = run_colab(["new", "--gpu", gpu, "-s", QUEUE_SESSION], timeout=600)
            if code == 0:
                ok = True
                set_job(jid, gpu_used=gpu)
                break
        if not ok:
            set_job(jid, status="failed", error="cannot provision GPU: " + out[-300:])
            return
    set_job(jid, status="running")
    for fname in ("workflow_api.json", "models.json", "runner.py"):
        run_colab(["upload", "-s", QUEUE_SESSION, str(work / fname), f"/content/{fname}"], timeout=300)
    code, out = run_colab(
        ["exec", "-s", QUEUE_SESSION],
        input_text="exec(open('/content/runner.py').read())",
        timeout=3600,
    )
    m = re.search(r"RESULT_FILES=(\[.*\])", out)
    if code != 0 or not m:
        err_msg = out[-400:]
        set_job(jid, status="failed", error=err_msg)
        _notify_user("ComfyUI 任务失败", f"任务「{job.get('title', jid)}」执行失败", is_error=True)
        return
    local_files = []
    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    for remote in json.loads(m.group(1)):
        local = str(Path(OUTPUT_DIR) / f"{jid}_{Path(remote).name}")
        run_colab(["download", "-s", QUEUE_SESSION, remote, local], timeout=600)
        local_files.append(local)
    set_job(jid, status="done", outputs=local_files)
    _notify_user("ComfyUI 任务完成", f"任务「{job.get('title', jid)}」已完成，已保存 {len(local_files)} 个文件到本地。")


def worker_loop():
    while True:
        _wake.wait(timeout=15)
        _wake.clear()
        with _lock:
            state = load_state()
            queued = [j for j in state["jobs"] if j["status"] == "queued"]
        if queued:
            try:
                execute_job(queued[0])
            except Exception as e:  # noqa: BLE001
                set_job(queued[0]["id"], status="failed", error=str(e))
            _wake.set()
            continue
        state = load_state()
        busy = any(j["status"] in ("provisioning", "running") for j in state["jobs"])
        if not busy and time.time() - state.get("last_activity_at", 0) > state["idle_shutdown_sec"]:
            sessions = list_sessions(state)
            if any(s["name"] == QUEUE_SESSION for s in sessions):
                run_colab(["stop", "-s", QUEUE_SESSION], timeout=120)
                state["last_activity_at"] = time.time()
                save_state(state)


def ensure_worker():
    global _worker_started
    with _lock:
        if not _worker_started:
            _cleanup_orphaned_provisions()
            threading.Thread(target=worker_loop, daemon=True).start()
            threading.Thread(target=_colab_poller, daemon=True).start()
            _worker_started = True


mcp = FastMCP("colab-comfyui")

INLINE_META = {"ui": {"resourceUri": APP_URI}}
PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Colab 控制台"},
            {"type": "global", "title": "Colab 控制台"},
        ]
    },
}
BOTH = {"ui": {"visibility": ["model", "app"]}}
APP_ONLY = {"ui": {"visibility": ["app"]}}


def summary_text(snap):
    u = snap["usage"]
    return (
        f"剩余额度 {u['balance_cu']} CU，消耗速率 {u['usage_rate']}/hr，"
        f"活跃设备 {len(snap['sessions'])} 台，任务 {len(snap['jobs'])} 个。"
    )


def result(snap):
    return {"content": [{"type": "text", "text": summary_text(snap)}], "structuredContent": snap}


@mcp.tool(name="open_dashboard", title="Colab 控制台", meta=PANE_META)
def open_dashboard() -> dict:
    """Open the Colab quota / devices / jobs dashboard."""
    ensure_worker()
    if _live_cache["last_sync_at"] == 0.0:
        _refresh_colab_live()
    return fast_snapshot()


@mcp.tool(name="get_colab_status", title="刷新 Colab 状态", meta=BOTH)
def get_colab_status(
    delete_provision_id: str = "",
    clear_finished_jobs: bool = False,
    idle_timeout_sec: int = 0,
    notify_enabled: bool | None = None,
    test_notify: bool = False,
    force_sync: bool = False,
    auth_action: str = "",
    auth_code: str = "",
) -> dict:
    """Return remaining CU, active devices with uptime and the job queue, with optional cleanup/settings/auth."""
    ensure_worker()
    if auth_action == "logout":
        _clear_colab_credentials()
    elif auth_action in ("start_login", "switch_account"):
        _start_colab_login(clear_first=(auth_action == "switch_account"))
    elif auth_action == "submit_code":
        _submit_colab_auth_code(auth_code)
    elif auth_action == "cancel_login":
        _cancel_colab_login()
    if delete_provision_id or clear_finished_jobs or idle_timeout_sec >= 30 or notify_enabled is not None:
        with _lock:
            state = load_state()
            if delete_provision_id:
                state["provisioning"] = [
                    r for r in state.get("provisioning", []) if r.get("id") != delete_provision_id
                ]
            if clear_finished_jobs:
                state["jobs"] = [j for j in state["jobs"] if j.get("status") not in ("done", "failed")]
            if idle_timeout_sec >= 30:
                state["idle_shutdown_sec"] = int(idle_timeout_sec)
            if notify_enabled is not None:
                state["notify_enabled"] = bool(notify_enabled)
            save_state(state)
    if test_notify:
        _notify_user(
            "Colab 控制台提醒测试",
            "桌面气泡与提示音工作正常！后续实例申请成功时将第一时间通知你。",
            force=True,
        )
    if (force_sync or _live_cache["last_sync_at"] == 0.0) and not auth_action:
        _refresh_colab_live()
    return fast_snapshot()


@mcp.tool(name="submit_comfyui_job", title="提交 ComfyUI 任务", meta=BOTH)
def submit_comfyui_job(
    title: str,
    workflow_path: str,
    prompt: str = "",
    workflow_type: str = "t2i",
    gpu: str = "A100",
    manifest_path: str = r"f:\AI\Antigravity\MySkill\colab-comfyui-skill\templates\minimax_h3_manifest.json",
) -> dict:
    """Queue a headless ComfyUI job. workflow_path must be an API-format workflow JSON."""
    ensure_worker()
    job = {
        "id": uuid.uuid4().hex[:8],
        "title": title,
        "prompt": prompt,
        "workflow_type": workflow_type,
        "workflow_path": workflow_path,
        "manifest_path": manifest_path,
        "gpu": gpu,
        "status": "queued",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    with _lock:
        state = load_state()
        state["jobs"].append(job)
        state["last_activity_at"] = time.time()
        save_state(state)
    _wake.set()
    return fast_snapshot()


@mcp.tool(name="stop_colab_session", title="关闭 Colab 实例", meta=BOTH)
def stop_colab_session(session_name: str = "") -> dict:
    """Stop one session, or all active sessions when session_name is empty."""
    state = load_state()
    sessions = list_sessions(state)
    for s in sessions:
        if not session_name or s["name"] == session_name:
            run_colab(["stop", "-s", s["name"]], timeout=120)
    _refresh_colab_live()
    return fast_snapshot()


@mcp.tool(name="app_clear_finished_jobs", title="清理已完成任务", meta=BOTH)
def app_clear_finished_jobs() -> dict:
    with _lock:
        state = load_state()
        state["jobs"] = [j for j in state["jobs"] if j["status"] not in ("done", "failed")]
        save_state(state)
    return snapshot()


@mcp.tool(name="app_set_idle_timeout", title="设置空闲关机时间", meta=BOTH)
def app_set_idle_timeout(seconds: int) -> dict:
    with _lock:
        state = load_state()
        state["idle_shutdown_sec"] = max(30, int(seconds))
        save_state(state)
    return snapshot()


def _set_prov(rec_id, **fields):
    with _lock:
        state = load_state()
        for r in state.setdefault("provisioning", []):
            if r["id"] == rec_id:
                r.update(fields)
                r["updated_at"] = time.time()
        save_state(state)


def _extract_err(out):
    low = out.lower()
    if "service unavailable" in low or "503" in low:
        return "当前区域该型号 GPU 资源池已满（Service Unavailable），请稍后再试或切换其他型号"
    if "toomanyassignmentserror" in low or "too many assignments" in low:
        return "已达到同时运行实例上限（TooManyAssignments），请先关闭闲置实例"
    if "failed_precondition" in low or "quota" in low or "insufficient" in low:
        return "账号配额或当前规格权限不足（FAILED_PRECONDITION），请检查 CU 余额或套餐权限"
    if "401" in low or "403" in low or "unauthorized" in low or "forbidden" in low:
        return "Colab 授权已失效或无权限访问该规格（401/403），请重新登录授权"
    if "429" in low or "too many requests" in low or "rate limit" in low:
        return "请求过于频繁触发限流（429 Too Many Requests），请稍后再试"
    if "timeout" in low or "deadline_exceeded" in low:
        return "向 Colab 申请资源超时（DEADLINE_EXCEEDED），未产生计费"
    m = re.search(r"ColabRequestError:.*", out, re.S)
    if m:
        return "请求失败：" + " ".join(m.group(0).split())[:160]
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return (lines[-1] if lines else "创建失败")[:160]


def _do_create_session(rec_id, name, gpu, high_mem):
    try:
        args = ["new", "-s", name]
        if gpu and gpu.upper() != "CPU":
            args.extend(["--gpu", gpu.upper()])
        if high_mem:
            args.append("--high-mem")
        code, out = run_colab(args, timeout=300)
        if code == 0:
            _set_prov(rec_id, status="ready", error="")
            threading.Thread(target=_refresh_colab_live, daemon=True).start()
            cfg = f"{gpu.upper()}{' + 高内存' if high_mem else ''}"
            _notify_user(
                "Colab 实例已就绪",
                f"实例 {name} ({cfg}) 已启动并开始计费，请前往控制台使用。",
            )
        else:
            err_msg = _extract_err(out)
            _set_prov(rec_id, status="failed", error=err_msg)
            _notify_user(
                "Colab 实例申请失败",
                f"实例 {name} ({gpu.upper()}) 申请失败：{err_msg}",
                is_error=True,
            )
    finally:
        with _lock:
            _active_prov_ids.discard(rec_id)


@mcp.tool(name="create_colab_session", title="创建 Colab 实例", meta=BOTH)
def create_colab_session(name: str = "", gpu: str = "T4", high_mem: bool = False) -> dict:
    """Create a Colab session in the background with selectable GPU and high-mem option."""
    ensure_worker()
    sess_name = (name or "").strip() or f"{gpu.lower()}-{uuid.uuid4().hex[:4]}"
    rec_id = uuid.uuid4().hex[:8]
    now = time.time()
    rec = {
        "id": rec_id,
        "name": sess_name,
        "gpu": gpu.upper(),
        "high_mem": bool(high_mem),
        "status": "creating",
        "error": "",
        "created_at": now,
        "updated_at": now,
    }
    with _lock:
        _active_prov_ids.add(rec_id)
        state = load_state()
        state.setdefault("provisioning", []).append(rec)
        save_state(state)
    threading.Thread(
        target=_do_create_session, args=(rec_id, sess_name, gpu, high_mem), daemon=True
    ).start()
    return fast_snapshot()


@mcp.tool(name="app_delete_provision_record", title="删除创建记录", meta=BOTH)
def app_delete_provision_record(record_id: str) -> dict:
    with _lock:
        state = load_state()
        state["provisioning"] = [
            r for r in state.get("provisioning", []) if r.get("id") != record_id
        ]
        save_state(state)
    return fast_snapshot()


@mcp.tool(name="track_external_job", title="同步任务到队列", meta=BOTH)
def track_external_job(
    title: str,
    status: str = "running",
    prompt: str = "",
    session_name: str = "",
    job_id: str = "",
    outputs: list[str] | None = None,
    error: str = "",
) -> dict:
    """Create or update an external colab-cli job in the dashboard job queue."""
    ensure_worker()
    now = time.time()
    with _lock:
        state = load_state()
        target = None
        if job_id:
            for j in state["jobs"]:
                if j.get("id") == job_id:
                    target = j
                    break
        if target is not None:
            target["status"] = status
            target["updated_at"] = now
            if prompt:
                target["prompt"] = prompt
            if session_name:
                target["session_name"] = session_name
            if outputs is not None:
                target["outputs"] = outputs
            if error:
                target["error"] = error
        else:
            state["jobs"].append(
                {
                    "id": job_id or uuid.uuid4().hex[:8],
                    "title": title,
                    "prompt": prompt,
                    "session_name": session_name,
                    "status": status,
                    "outputs": outputs or [],
                    "error": error,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        state["last_activity_at"] = now
        save_state(state)
    return fast_snapshot()


@mcp.resource(APP_URI, name="Colab dashboard", mime_type=APP_MIME, meta={"ui": {"prefersBorder": False}})
def dashboard_html() -> str:
    override = os.environ.get("COLAB_APP_HTML")
    path = Path(override) if override else Path(__file__).resolve().parent.parent / "ui" / "dist" / "dashboard.html"
    return path.read_text(encoding="utf-8")


if __name__ == "__main__":
    ensure_worker()
    mcp.run()
