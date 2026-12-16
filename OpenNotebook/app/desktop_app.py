"""Open Notebook - portable desktop entry point.

Runs without a console (pythonw.exe). Orchestrates the local services
(SurrealDB -> FastAPI -> background worker -> Next.js frontend), then
presents the UI in a native window via the system WebView2 runtime
(pywebview). Closing the window stops every service this process started.

While the loading window is up the shell also offers in-app updates: it
checks the upstream repository (app/updater.py) and, with the user's
consent, stages and applies an update before any service starts.

Layout assumptions:
    <root>/app/desktop_app.py
    <root>/runtime/{python,python/pythonw.exe,surreal.exe,ffmpeg.exe,node}
    <root>/runtime/frontend   (Next.js standalone build; updater-managed)
    <root>/data               (database, uploads, podcasts, logs, updates)
    <root>/.env               (optional)
"""
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
RUNTIME = ROOT / "runtime"
PYTHON_DIR = RUNTIME / "python"
DATA = ROOT / "data"
LOGS = DATA / "logs"
SURREAL_EXE = RUNTIME / "surreal.exe"
# Prefer the renamed pythonw copy so every Python process shows up as
# OpenNotebook.exe in Task Manager; fall back to stock pythonw.exe.
PYTHONW = PYTHON_DIR / ("OpenNotebook.exe" if (PYTHON_DIR / "OpenNotebook.exe").is_file() else "pythonw.exe")
ICON = RUNTIME / "opennotebook.ico"
NODE_EXE = RUNTIME / "node" / "node.exe"
FRONTEND_DIR = RUNTIME / "frontend"

HOST = "127.0.0.1"
API_PORT = 5055
DB_PORT = 8000
FRONTEND_PORT = 8502
API_URL = f"http://{HOST}:{API_PORT}/"
FRONTEND_URL = f"http://{HOST}:{FRONTEND_PORT}/"

CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9
MUTEX_NAME = "Global\\OpenNotebook-SingleInstance"
WINDOW_TITLE = "Open Notebook"

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.restype = ctypes.c_void_p
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

try:
    import updater  # same folder; light import, no side effects
except Exception:  # a broken updater.py must not brick the shell
    updater = None

# Live service handles, filled in by _bootstrap; the closed-event handler
# tears down whatever is running regardless of how far startup got.
_procs = {"surreal": None, "api": None, "worker": None, "frontend": None}


def alert(message: str, title: str = "Open Notebook") -> None:
    """Native message box - works under pythonw with no console attached."""
    ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)


def acquire_single_instance() -> bool:
    """Take a named mutex. False means another live instance owns it.

    A second WebView2 instance sharing one user-data-dir is unsupported and
    kills/interferes with the first instance's browser process, so the app is
    single-instance by design. The mutex handle must stay unclosed for the
    whole process lifetime (the OS releases it on exit).
    """
    handle = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS and handle:
        _kernel32.CloseHandle(handle)
        return False
    return bool(handle)


def focus_existing_window() -> None:
    """Bring the running instance's window to the foreground."""
    user32 = ctypes.windll.user32
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _enum(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            if buf.value == WINDOW_TITLE:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(_enum), 0)


def load_env_file() -> None:
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip()


def configure_env() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("OPEN_NOTEBOOK_ENCRYPTION_KEY", "portable-change-me-16chars-min")
    os.environ["SURREAL_URL"] = f"ws://{HOST}:{DB_PORT}/rpc"
    os.environ.setdefault("SURREAL_USER", "root")
    os.environ.setdefault("SURREAL_PASSWORD", "root")
    os.environ.setdefault("SURREAL_NAMESPACE", "open_notebook")
    os.environ.setdefault("SURREAL_DATABASE", "open_notebook")
    os.environ["SURREAL_EXPERIMENTAL_GRAPHQL"] = "true"
    os.environ["OPEN_NOTEBOOK_DATA_FOLDER"] = str(DATA)
    if (RUNTIME / "tiktoken-cache").is_dir():
        os.environ.setdefault("TIKTOKEN_CACHE_DIR", str(RUNTIME / "tiktoken-cache"))
    os.environ["ON_APP"] = str(APP_DIR)
    os.environ.setdefault("OPEN_NOTEBOOK_WORKER_MAX_TASKS", "5")
    os.environ["API_RELOAD"] = "false"
    ffmpeg = RUNTIME / "ffmpeg.exe"
    if ffmpeg.is_file():
        os.environ["FFMPEG_BINARY"] = str(ffmpeg)
        os.environ["IMAGEIO_FFMPEG_EXE"] = str(ffmpeg)


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, port)) == 0


def wait_for_port(port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.5)
    return False


def wait_for_api(timeout: float) -> bool:
    """Wait until /health answers - only then have migrations finished."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{API_PORT}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.7)
    return False


def _setup_job() -> None:
    """Put this process (and every spawned service) into a kernel Job with
    kill-on-close.

    When the shell terminates - graceful close, os._exit, or a crash - the
    kernel closes the job handle and terminates all members (surreal, API,
    worker, node and anything they spawn). This is the reliable Windows
    cleanup net; the taskkill passes in on_closed are just the polite path.
    """
    global _job_handle
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(f, ctypes.c_uint64) for f in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT_INFO(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class EXTENDED_LIMIT_INFO(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT_INFO),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = EXTENDED_LIMIT_INFO()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)  # JobObjectExtendedLimitInformation
        ):
            return
        # Membership is inherited by spawned children; assigning self as well
        # covers anything started before this call.
        kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
        _job_handle = job
    except Exception:
        pass  # best-effort; the taskkill paths remain


_job_handle = None


def _join_job(proc: subprocess.Popen) -> None:
    if _job_handle:
        try:
            ctypes.WinDLL("kernel32").AssignProcessToJobObject(_job_handle, int(proc._handle))
        except Exception:
            pass


def spawn(log_name: str, exe: Path, args: list[str], cwd: Path, extra_env: dict | None = None) -> subprocess.Popen:
    log = open(LOGS / log_name, "ab", buffering=0)
    env = os.environ.copy()
    if extra_env:
        env.update({k: v for k, v in extra_env.items() if v is not None})
    proc = subprocess.Popen(
        [str(exe), *args],
        cwd=str(cwd),
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
        env=env,
        close_fds=True,
    )
    _join_job(proc)
    return proc


def kill_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def rotate_logs(max_bytes: int = 1_000_000) -> None:
    """Keep each service log to at most two ~1 MB files (xxx.log, xxx.log.old).

    Runs once at startup before any log handle is opened, so the files can be
    moved freely.
    """
    for name in ("surreal.log", "api.log", "worker.log", "frontend.log"):
        path = LOGS / name
        try:
            if path.is_file() and path.stat().st_size > max_bytes:
                old = LOGS / f"{name}.old"
                if old.is_file():
                    old.unlink()
                path.replace(old)
        except OSError:
            pass


def start_services(stop_on_failure: bool = True):
    """Start SurrealDB -> API -> worker -> frontend. Returns running procs."""
    for component in (SURREAL_EXE, PYTHONW, NODE_EXE, FRONTEND_DIR / "server.js"):
        if not component.is_file():
            raise RuntimeError(f"缺少运行组件 {component}，请重新组装便携包。")
    db_dir = DATA / "surreal"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = "rocksdb://" + (str(db_dir / "open_notebook.db").replace("\\", "/"))
    surreal_proc = spawn(
        "surreal.log",
        SURREAL_EXE,
        ["start", "--bind", f"{HOST}:{DB_PORT}", "--log", "warning",
         "--user", os.environ["SURREAL_USER"],
         "--pass", os.environ["SURREAL_PASSWORD"],
         db_path],
        cwd=ROOT,
    )
    if not wait_for_port(DB_PORT, 30):
        if stop_on_failure:
            kill_process(surreal_proc)
        raise RuntimeError(
            f"SurrealDB failed to start within 30 seconds. See: {LOGS / 'surreal.log'}"
        )

    api_proc = spawn(
        "api.log",
        PYTHONW,
        ["-X", "utf8", "-m", "uvicorn", "api.main:app",
         "--host", HOST, "--port", str(API_PORT)],
        cwd=APP_DIR,
    )
    # First boot runs the schema migrations; allow generous time.
    if not wait_for_api(150):
        if stop_on_failure:
            kill_process(api_proc)
            kill_process(surreal_proc)
        raise RuntimeError(
            f"The API server failed to become ready within 150 seconds. See: {LOGS / 'api.log'}"
        )

    worker_proc = spawn(
        "worker.log",
        PYTHONW,
        ["-X", "utf8", "portable_worker.py"],
        cwd=APP_DIR,
    )

    frontend_proc = spawn(
        "frontend.log",
        NODE_EXE,
        ["server.js"],
        cwd=FRONTEND_DIR,
        extra_env={
            "PORT": str(FRONTEND_PORT),
            "HOSTNAME": HOST,
            "INTERNAL_API_URL": f"http://{HOST}:{API_PORT}",
        },
    )
    # The frontend talks to the API through server-side rewrites; if it
    # does not come up the window would show an error page.
    if not wait_for_port(FRONTEND_PORT, 60):
        if stop_on_failure:
            kill_process(frontend_proc)
            kill_process(worker_proc)
            kill_process(api_proc)
            kill_process(surreal_proc)
        raise RuntimeError(
            f"The frontend server failed to start within 60 seconds. See: {LOGS / 'frontend.log'}"
        )

    _procs["surreal"] = surreal_proc
    _procs["api"] = api_proc
    _procs["worker"] = worker_proc
    _procs["frontend"] = frontend_proc
    return surreal_proc, api_proc, worker_proc, frontend_proc


BOOT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>Open Notebook</title>
<style>
  html,body{height:100%;margin:0;background:#101418;color:#d7dde3;
    font-family:"Segoe UI",system-ui,sans-serif;display:flex;
    align-items:center;justify-content:center}
  .box{width:min(560px,86%);text-align:center}
  h1{font-weight:600;font-size:22px;letter-spacing:.4px;margin:0 0 4px}
  .sub{color:#7c8793;font-size:12px;margin-bottom:18px}
  pre{white-space:pre-wrap;word-break:break-all;text-align:left;background:#171c22;
    border:1px solid #232a32;border-radius:8px;padding:12px 14px;min-height:120px;
    max-height:260px;overflow-y:auto;font-size:12px;line-height:1.5;color:#9fb0bf}
  .dot{display:inline-block;width:8px;height:8px;border-radius:50%;
    background:#4c9e7f;margin-right:8px;animation:p 1.2s infinite alternate}
  @keyframes p{from{opacity:.25}to{opacity:1}}
  .row{margin-top:16px;display:none;gap:10px;justify-content:center}
  button{background:#2c6e56;border:0;color:#fff;padding:8px 22px;border-radius:6px;
    font-size:13px;cursor:pointer}
  button.ghost{background:#232a32;color:#aeb9c4}
  button:hover{filter:brightness(1.12)}
</style></head><body>
<div class="box">
  <h1>Open Notebook</h1>
  <div class="sub"><span class="dot"></span><span id="phase">正在启动…</span></div>
  <pre id="log"></pre>
  <div class="row" id="promptRow">
    <button id="yes">更新并重启</button>
    <button id="no" class="ghost">暂不更新</button>
  </div>
  <div class="row" id="restartRow">
    <button id="restart">立即重启应用</button>
    <button id="later" class="ghost">下次启动生效</button>
  </div>
</div>
<script>
  const logEl = document.getElementById('log');
  function onLog(s){ logEl.textContent += s + "\\n"; logEl.scrollTop = logEl.scrollHeight; }
  function onPhase(s){ document.getElementById('phase').textContent = s; }
  function showPrompt(){ document.getElementById('promptRow').style.display = 'flex'; }
  function showRestart(){ document.getElementById('restartRow').style.display = 'flex'; }
  function hide(el){ el.style.display = 'none'; }
  document.getElementById('yes').onclick = () => {
    hide(document.getElementById('promptRow'));
    window.pywebview.api.respond(true);
  };
  document.getElementById('no').onclick = () => {
    hide(document.getElementById('promptRow'));
    window.pywebview.api.respond(false);
  };
  document.getElementById('restart').onclick = () => window.pywebview.api.restart_now();
  document.getElementById('later').onclick = () => {
    hide(document.getElementById('restartRow'));
    onLog('将在下次启动时使用新版本。');
  };
</script></body></html>"""


class _Bridge:
    """js_api surface for the boot/update window."""

    def __init__(self, window):
        self._window = window
        self.answer = None
        self._event = threading.Event()

    def respond(self, value: bool) -> None:
        self.answer = bool(value)
        self._event.set()

    def wait_answer(self, timeout: float) -> bool | None:
        self._event.wait(timeout)
        return self.answer

    def restart_now(self) -> None:
        subprocess.Popen(
            ["cmd", "/c", "timeout", "/t", "2", "/nobreak", ">nul", "&", "start", "",
             str(ROOT / "OpenNotebook.exe")],
            cwd=str(ROOT),
            creationflags=CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            shell=False,
        )
        try:
            self._window.destroy()
        except Exception:
            os._exit(0)


def _push(window, js: str, args: str = "") -> bool:
    """evaluate_js wrapper that survives a closing window."""
    try:
        window.evaluate_js(f"{js}({args})")
        return True
    except Exception:
        return False


def _log_to(window, message: str) -> None:
    _push(window, "onLog", json.dumps(message))


def _prompt_update(window, bridge: _Bridge, info: dict) -> bool:
    """Ask the user about the pending update. Falls back to a native box."""
    current = info.get("current", "?")
    target = info.get("target", "?")
    channel = info.get("channel", "release")
    text = (f"发现新版本:{target}(当前 {current},通道 {channel})。\n"
            "更新包含下载源码、同步依赖和构建前端,可能需要几分钟。\n\n现在更新吗?")
    if not _push(window, "onPhase", json.dumps(f"发现新版本 {target}")):
        box = ctypes.windll.user32.MessageBoxW
        return box(0, text, WINDOW_TITLE, 0x40 | 0x4) == 6  # MB_YESNO
    _push(window, "showPrompt")
    return bool(bridge.wait_answer(180))


def _bootstrap(window, bridge: _Bridge) -> None:
    """Runs on a webview worker thread while the loading window is up."""
    time.sleep(1.2)  # let WebView2 finish wiring up evaluate_js
    updated = False
    try:
        if updater is None:
            _log_to(window, "更新模块不可用,跳过更新检查。")
        else:
            try:
                if updater.take_pending_update(log=lambda m: _log_to(window, m)):
                    updated = True
                    _push(window, "onPhase", json.dumps("已应用待定更新,正在启动服务"))
            except Exception as exc:
                _log_to(window, f"应用待定更新失败:{exc}")

            info = None
            try:
                info = updater.check()
            except Exception:
                info = None
            if info and info.get("available") and _prompt_update(window, bridge, info):
                _push(window, "onPhase", json.dumps("正在更新"))
                try:
                    updater.stage_update(info, log=lambda m: _log_to(window, m))
                    if updater.take_pending_update(log=lambda m: _log_to(window, m)):
                        updated = True
                        _push(window, "onPhase", json.dumps("更新完成,正在启动服务"))
                        _push(window, "showRestart")
                except Exception as exc:
                    _log_to(window, f"更新失败:{exc}")
                    _log_to(window, "将继续使用当前版本启动。")
            elif info and info.get("available"):
                _log_to(window, "已跳过本次更新。")
    except Exception as exc:  # the shell must start even if updater import dies
        _log_to(window, f"更新模块异常:{exc}")

    try:
        _push(window, "onPhase", json.dumps("正在启动服务"))
        start_services()
    except RuntimeError as exc:
        if updater is not None and updated and updater.restore_last_backup(log=lambda m: _log_to(window, m)):
            _log_to(window, "已回滚到更新前版本,重试启动…")
            try:
                start_services()
            except RuntimeError as exc2:
                alert(f"{exc2}")
                os._exit(1)
        else:
            alert(f"{exc}")
            os._exit(1)

    window.load_url(FRONTEND_URL)


def main() -> int:
    load_env_file()

    # Single-instance: a second launch just focuses the running window.
    # (Two WebView2 hosts on one user-data-dir corrupt each other.)
    if not acquire_single_instance():
        focus_existing_window()
        return 0

    configure_env()
    rotate_logs()
    _setup_job()

    # If a previous instance owns the API port, just open the window against
    # it and do not manage any service lifecycle.
    already_running = port_open(API_PORT) and port_open(FRONTEND_PORT)
    if not already_running:
        for port in (DB_PORT, API_PORT, FRONTEND_PORT):
            if port_open(port):
                alert(f"本机端口 {port} 已被占用，请关闭占用该端口的程序后重试。")
                return 1

    import webview

    # Source detail pages offer original-file downloads via <a download>;
    # pywebview/WebView2 cancels every download unless explicitly allowed
    # (then it shows a native Save As dialog).
    webview.settings["ALLOW_DOWNLOADS"] = True

    # pywebview 6 moved the icon to start(); private_mode defaults to True
    # which wipes the WebView2 profile (login/localStorage) on every exit,
    # so pin a persistent profile under data\.
    webview_profile = DATA / "webview-profile"
    webview_profile.mkdir(parents=True, exist_ok=True)

    start_options = dict(
        icon=str(ICON) if ICON.is_file() else None,
        private_mode=False,
        storage_path=str(webview_profile),
    )

    if already_running:
        window = webview.create_window(
            WINDOW_TITLE, FRONTEND_URL,
            width=1440, height=900, min_size=(1024, 700), text_select=True,
        )
        window.events.closed += lambda: os._exit(0)
        webview.start(**start_options)
        return 0

    bridge = _Bridge(None)
    window = webview.create_window(
        WINDOW_TITLE, html=BOOT_HTML,
        width=1440, height=900, min_size=(1024, 700), text_select=True,
        js_api=bridge,
    )
    bridge._window = window

    # With WebView2 the WinForms message loop does not reliably return after
    # the window closes (async CoreWebView2 dispose), leaving zombie
    # processes. On the closed event: tear down whatever is running and
    # exit hard. A second kill pass mops up children that raced the first.
    def on_closed() -> None:
        for _ in range(2):
            for proc in _procs.values():
                kill_process(proc)
            time.sleep(0.6)
        os._exit(0)

    window.events.closed += on_closed
    webview.start(_bootstrap, args=(window, bridge), **start_options)
    return 0


if __name__ == "__main__":
    sys.exit(main())
