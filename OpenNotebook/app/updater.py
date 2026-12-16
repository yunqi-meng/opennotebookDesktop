"""Open Notebook portable edition - in-app self-updater.

Updates the portable install directly from the upstream repository
(https://github.com/lfnovo/open-notebook) without any manual repackaging:

  backend   - fresh Python source (open_notebook / api / commands / prompts)
              downloaded from GitHub, plus a dependency sync via pip using
              the exact pins from the upstream uv.lock, plus portable data
              and Windows file URI compatibility patches.
  frontend  - built locally with the bundled portable Node.js from the
              upstream Next.js sources (output: "standalone") and served by
              the desktop shell on port 8502, exactly like the official
              Docker deployment. The frontend sources need NO patches: the
              portable static-export fork of the web UI is retired by this
              updater.

Update channels (OPEN_NOTEBOOK_UPDATE_CHANNEL in .env):
  release - official GitHub releases (default, stable)
  main    - upstream main branch head (follows development)

Safety model:
  stage_update()  downloads/patches/builds into data\\update\\staging and
                  only on full success renames it to data\\update\\pending.
                  No live state is touched: site-packages stays as-is.
  take_pending_update() (called by desktop_app BEFORE any service starts,
                  so no files are locked) snapshots the current pip env,
                  syncs dependencies to the new uv.lock pins, and only then
                  swaps code + frontend by renames. If anything fails - pip
                  error, import smoke test, process killed mid-run - the
                  next startup restores the snapshotted environment and the
                  pre-update code, so the install always converges to a
                  consistent state.
  restore_last_backup() additionally keeps a full copy of the previous
                  backend + frontend for manual rollback.

CLI (for testing, must not run while the app is running):
  python updater.py status | check | stage | apply | rollback
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
RUNTIME = ROOT / "runtime"
PYTHON_EXE = RUNTIME / "python" / "python.exe"
NODE_DIR = RUNTIME / "node"
NODE_EXE = NODE_DIR / "node.exe"
DATA = ROOT / "data"
LOGS = DATA / "logs"
UPDATE_DIR = DATA / "update"
SRC_ZIP = UPDATE_DIR / "source.zip"
SRC_DIR = UPDATE_DIR / "source"
STAGE_DIR = UPDATE_DIR / "staging"
PENDING = UPDATE_DIR / "pending"
NPM_CACHE = UPDATE_DIR / "npm-cache"
VERSION_FILE = APP_DIR / "version.txt"
HISTORY_LOG = UPDATE_DIR / "updater.log"
LAST_CHECK = UPDATE_DIR / "last-check"

FRONTEND_DIR = RUNTIME / "frontend"
FRONTEND_PORT = 8502
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}/"

REPO = "lfnovo/open-notebook"
API_LATEST_RELEASE = f"https://api.github.com/repos/{REPO}/releases/latest"
API_MAIN_HEAD = f"https://api.github.com/repos/{REPO}/commits/main"
PYPI_JSON = "https://pypi.org/pypi/open-notebook/json"
UA = {"User-Agent": "open-notebook-portable-updater"}

CREATE_NO_WINDOW = 0x08000000

# Backend items replaced wholesale from the upstream source. Everything else
# in app\ (desktop shell, this updater, worker bootstrap, .env) stays ours.
UPSTREAM_APP_ITEMS = [
    "open_notebook",
    "api",
    "commands",
    "prompts",
    "run_api.py",
    "pyproject.toml",
    "uv.lock",
]

# The required portable patch: keep user data in
# the portable data\\ folder even though the API process runs with cwd=app.
# If upstream moves this line, staging fails loudly instead of silently
# pointing the app at the wrong data folder.
PATCH_DATA_FOLDER = {
    "file": "open_notebook/config.py",
    "anchor": 'DATA_FOLDER = "./data"',
    "replace": (
        "# OPEN_NOTEBOOK_DATA_FOLDER lets a portable install keep data outside the app\n"
        "# folder (absolute path); defaults to ./data relative to the working directory.\n"
        'DATA_FOLDER = os.environ.get("OPEN_NOTEBOOK_DATA_FOLDER", "").strip() or "./data"'
    ),
}


# The desktop extension lives next to the launcher, outside replaced folders.
PATCH_EMBEDDINGS = [
    {
        "file": "api/main.py",
        "anchor": '    logger.success("API initialization completed successfully")',
        "replace": """    try:
        from portable_embedding import register_local_embedding

        await register_local_embedding()
    except Exception:
        logger.exception("Bundled embeddings unavailable. Other providers remain usable.")

    logger.success("API initialization completed successfully")""",
    },
    {
        "file": "open_notebook/ai/models.py",
        "anchor": "        # Build config from credential if linked, otherwise fall back to env vars",
        "replace": """        if model.type == "embedding" and model.provider == "builtin":
            from portable_embedding import NAME, LocalEmbedding

            if model.name != NAME:
                raise ConfigurationError(f"Unknown bundled model: {model.name}")
            return LocalEmbedding(model_name=NAME)

        # Build config from credential if linked, otherwise fall back to env vars""",
    },
]


def _log_line(message: str) -> None:
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(HISTORY_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# versions
# --------------------------------------------------------------------------

_VER_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z][0-9A-Za-z.-]*))?(?:\+.*)?$"
)


def parse_version(text: str):
    """Semantic-version key, or None if the string is not a plain version.

    Build metadata (+...) is ignored and a final release sorts above any
    prerelease of the same core version, per semver.
    """
    m = _VER_RE.match((text or "").strip())
    if not m:
        return None
    core = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    pre = m.group(4)
    if not pre:
        return (core, (1,))
    return (core, (0, tuple(pre.split("."))))


def read_version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


def write_version(text: str) -> None:
    VERSION_FILE.write_text(text, encoding="utf-8")


def version_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return candidate != current
    return a > b


# --------------------------------------------------------------------------
# channel state (main channel tracks the upstream commit)
# --------------------------------------------------------------------------


def _state_file() -> Path:
    return UPDATE_DIR / "channel-state.json"


def _read_state() -> dict:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    _state_file().write_text(json.dumps(state, indent=1), encoding="utf-8")


def _current_sha() -> str:
    """The upstream commit the install currently matches (main channel)."""
    m = re.search(r"\+git\.([0-9a-f]+)", read_version())
    return m.group(1) if m else _read_state().get("sha", "")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _http_get(url: str, timeout: int = 30, headers: dict | None = None) -> bytes:
    request = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _http_get_json(url: str, timeout: int = 30) -> dict:
    return json.loads(_http_get(url, timeout, {"Accept": "application/vnd.github+json"}))


def _download(url: str, dest: Path, log) -> None:
    request = urllib.request.Request(url, headers=UA)
    started = time.time()
    with urllib.request.urlopen(request, timeout=60) as response, open(dest, "wb") as f:
        total = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
            if total % (20 * 1024 * 1024) < 1024 * 1024:
                log(f"  已下载 {total / (1024 * 1024):.0f} MB …")
    log(f"  下载完成:{total / (1024 * 1024):.1f} MB,用时 {time.time() - started:.0f} 秒")


# --------------------------------------------------------------------------
# update check
# --------------------------------------------------------------------------


def _check_enabled() -> bool:
    setting = os.environ.get("OPEN_NOTEBOOK_UPDATE_CHECK", "daily").strip().lower()
    if setting in ("off", "no", "0", "false"):
        return False
    if setting in ("always", "every"):
        return True
    try:
        return time.time() - LAST_CHECK.stat().st_mtime > 20 * 3600
    except OSError:
        return True


def _mark_checked() -> None:
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        LAST_CHECK.touch()
    except OSError:
        pass


def channel() -> str:
    return os.environ.get("OPEN_NOTEBOOK_UPDATE_CHANNEL", "release").strip().lower()


def check(force: bool = False) -> dict | None:
    """Ask upstream whether a newer version exists.

    Returns an info dict {available, channel, current, target, ref, sha,
    date, url} or None when the check could not be performed. When available
    is False the dict still describes the current state (so callers can
    report "already up to date").
    """
    if not force and not _check_enabled():
        return None
    _mark_checked()
    current = read_version()
    if channel() == "main":
        return _check_main(current)
    return _check_release(current)


def _check_release(current: str) -> dict | None:
    target = ref = url = None
    try:
        release = _http_get_json(API_LATEST_RELEASE)
        ref = release.get("tag_name")
        target = (ref or "").lstrip("v")
        url = release.get("html_url")
        date = (release.get("published_at") or "")[:10]
    except Exception:
        try:  # api.github.com unreachable - fall back to PyPI metadata
            target = _http_get_json(PYPI_JSON)["info"]["version"]
            ref = f"v{target}"
            date = ""
        except Exception:
            return None
    newer = version_newer(target, current)
    return {
        "available": newer,
        "channel": "release",
        "current": current,
        "target": target,
        "ref": ref,
        "sha": None,
        "date": date,
        "url": url,
    }


def _check_main(current: str) -> dict | None:
    try:
        head = _http_get_json(API_MAIN_HEAD)
    except Exception:
        return None
    commit = head.get("sha") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    sha = commit[:12]
    date = (head.get("commit", {}).get("committer", {}).get("date") or "")[:10]
    return {
        "available": bool(sha) and sha != _current_sha(),
        "channel": "main",
        "current": current,
        "target": f"main@{sha[:7] if sha else '?'}",
        "ref": commit,
        "sha": sha,
        "date": date,
        "url": f"https://github.com/{REPO}/commits/main",
    }


# --------------------------------------------------------------------------
# staging (download -> patch -> pip sync -> frontend build)
# --------------------------------------------------------------------------


def _source_zip_url(ref: str, kind: str) -> str:
    if kind == "release":
        return f"{CODELOAD_BASE}/refs/tags/{ref}"
    # Build the exact commit we offered, even if main moved during the prompt.
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        raise ValueError("Expected the full upstream commit SHA")
    return f"{CODELOAD_BASE}/{ref}"


CODELOAD_BASE = f"https://codeload.github.com/{REPO}/zip"


def _unpack_source(zip_path: Path, dest: Path) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dest)
    entries = [p for p in dest.iterdir() if p.is_dir()]
    if len(entries) != 1:
        raise RuntimeError("下载的源码包结构异常(顶层目录数不为 1)")
    return entries[0]


def _lock_requirements(lock_path: Path, pyproject_path: Path) -> tuple[list[str], list[str]]:
    """Direct-URL requirements (with hashes) for this platform from uv.lock.

    uv already resolved the whole graph - including manifest overrides that
    pip cannot express (upstream pins pillow>=12 against moviepy's
    pillow<12 via [manifest].overrides). Installing the locked artifacts
    with --no-deps reproduces that resolution exactly, with zero solving on
    our side, and only needs files.pythonhosted.org to be reachable.
    Returns (lock_lines, pyproject_fallback_deps).
    """
    lines: list[str] = []
    try:
        with open(lock_path, "rb") as f:
            doc = tomllib.load(f)
    except Exception:
        return lines, []

    for pkg in doc.get("package", []):
        source = pkg.get("source") or {}
        if not isinstance(source, dict) or "registry" not in source:
            continue  # the project itself / local path packages
        pick_url = pick_hash = None
        platform_pick = None
        for wheel in pkg.get("wheels") or []:
            url = wheel.get("url") or ""
            fname = url.rsplit("/", 1)[-1]
            if not fname.endswith(".whl"):
                continue
            try:
                _rest, pytag, abitag, plattag = fname[:-4].rsplit("-", 3)
            except ValueError:
                continue
            plats = plattag.lower().split(".")
            if not any(p in ("any", "win_amd64") for p in plats):
                continue
            pys = pytag.lower().split(".")
            ok_py = any(p in ("py3", "py2.py3", "cp312") for p in pys) or abitag.lower() == "abi3"
            if not ok_py:
                continue
            is_platform = "win_amd64" in plats
            if pick_url is None or (is_platform and not platform_pick):
                pick_url, pick_hash = url, wheel.get("hash")
                platform_pick = is_platform
        if pick_url is None:
            sdist = pkg.get("sdist") or {}
            if sdist.get("url"):
                pick_url, pick_hash = sdist["url"], sdist.get("hash")
            else:
                _log_line(f"lock: no usable artifact for {pkg['name']} {pkg.get('version')}")
                continue
        line = pick_url
        if pick_hash:
            line += f" --hash={pick_hash}"
        lines.append(line)

    fallback: list[str] = []
    try:
        with open(pyproject_path, "rb") as f:
            fallback = tomllib.load(f)["project"]["dependencies"]
    except Exception:
        pass
    return lines, fallback


def _run(cmd: list[str], cwd: Path, env: dict, log, what: str, timeout: int = 3600) -> None:
    log(f"{what} …")
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{what} 超时({timeout} 秒)") from exc
    tail = "\n".join((proc.stdout or "").splitlines()[-6:])
    tail_err = "\n".join((proc.stderr or "").splitlines()[-10:])
    if proc.returncode != 0:
        _log_line(f"{what} 失败 rc={proc.returncode}\n{tail}\n{tail_err}")
        raise RuntimeError(
            f"{what} 失败(退出码 {proc.returncode})。\n{tail_err or tail}"
        )
    log(f"  完成,用时 {time.time() - started:.0f} 秒")


def _copytree(src: Path, dest: Path, ignore_names: tuple = ("__pycache__",)) -> None:
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns(*ignore_names),
        dirs_exist_ok=True,
    )


def _apply_patch(staged_app: Path, patch: dict, log) -> None:
    path = staged_app / patch["file"]
    text = path.read_text(encoding="utf-8")
    if patch["replace"] in text:
        return  # already patched (e.g. upstream adopted it)
    if patch["anchor"] not in text:
        raise RuntimeError(
            f"无法打便携补丁:上游 {patch['file']} 中找不到锚点行"
            f"「{patch['anchor']}」。上游结构可能已变化,需要人工适配。"
        )
    path.write_text(text.replace(patch["anchor"], patch["replace"]), encoding="utf-8")
    log(f"  已打补丁:{patch['file']}")


def _patch_audio_uris(staged_app: Path, log) -> None:
    """Adapt only the known legacy file URI parser, leaving new implementations alone."""
    path = staged_app / "open_notebook/podcasts/audio_paths.py"
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    old = "        raw = unquote(urlparse(raw).path)"
    if old not in text or "from urllib.parse import unquote, urlparse" not in text:
        return
    text = text.replace("from urllib.parse import unquote, urlparse",
                        "from urllib.request import url2pathname")
    text = text.replace(old, r"""        # Accept both file:///C:/... and the legacy file://C:\... form.
        # Reject remote authorities before attempting filesystem access.
        local = raw.removeprefix("file://")
        if not local.startswith("/") and not (os.name == "nt" and Path(local).drive.endswith(":")):
            raise ValueError("Expected a local file URI")
        raw = url2pathname(local)
        if raw.startswith(("//", "\\\\")):
            raise ValueError("Expected a local file URI")""")
    path.write_text(text, encoding="utf-8")
    log("  已适配 Windows 播客文件路径")


def _across_sources(what: str, args: list[str], log, timeout: int = 3600) -> None:
    """Run a pip command, retrying across well-known indexes.

    This network sometimes TLS-fails or 403s a given host, so one candidate
    is not enough. Users can pin their own with PIP_INDEX_URL.
    """
    env = os.environ.copy()
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    user_pinned = bool(os.environ.get("PIP_INDEX_URL"))
    candidates: list[tuple[str, dict]] = [
        ("当前配置的 pip 源", env),
        ("官方 PyPI", {**env, "PIP_INDEX_URL": "https://pypi.org/simple"}),
        ("清华镜像", {**env, "PIP_INDEX_URL": "https://pypi.tuna.tsinghua.edu.cn/simple"}),
        ("npmmirror 镜像", {**env, "PIP_INDEX_URL": "https://registry.npmmirror.com/simple"}),
    ]
    if user_pinned:
        candidates = candidates[:1]  # the user knows their network best
    last = None
    for name, candidate_env in candidates:
        try:
            _run(args, cwd=ROOT, env=candidate_env, log=log, what=f"{what}(源:{name})", timeout=timeout)
            return
        except RuntimeError as exc:
            last = exc
            log(f"  源 {name} 失败:{str(exc).strip().splitlines()[-1][:200] if str(exc).strip() else exc}")
            log("  尝试下一个源…")
    raise last  # type: ignore[misc]


def _pip_install(pins: list[str], log) -> None:
    """pip-sync the pinned dependencies.

    Embedded-Python quirk: the `._pth` sys.path config makes pip's build
    isolation unable to import setuptools (PYTHONPATH is ignored by the hook
    subprocess), so setuptools+wheel are preinstalled and builds run with
    --no-build-isolation.
    """
    _across_sources(
        "安装构建工具(setuptools/wheel)",
        [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
         "--retries", "5", "--timeout", "30", "setuptools", "wheel"],
        log,
    )
    _across_sources(
        f"pip install({len(pins)} 个包)",
        [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
         "--retries", "5", "--timeout", "30", "--no-build-isolation", *pins],
        log,
    )


def _npm_cmd(*args: str) -> list[str]:
    """npm through node + npm-cli.js - sidesteps cmd.exe quoting quirks with
    space-containing install paths (npm.cmd via `cmd /c` is unreliable)."""
    return [str(NODE_EXE), str(NODE_DIR / "node_modules" / "npm" / "bin" / "npm-cli.js"), *args]


def _node_env() -> dict:
    env = os.environ.copy()
    env["PATH"] = str(NODE_DIR) + os.pathsep + env.get("PATH", "")
    env["NEXT_TELEMETRY_DISABLED"] = "1"
    env["INTERNAL_API_URL"] = "http://127.0.0.1:5055"
    env["npm_config_update_notifier"] = "false"
    env["npm_config_cache"] = str(NPM_CACHE)
    registry = os.environ.get("NPM_REGISTRY", "").strip()
    if registry:
        env["npm_config_registry"] = registry
    return env


def _find_standalone_server(standalone: Path) -> Path | None:
    """Locate the standalone server.js inside the standalone output.

    Normally it sits directly in standalone\\; when Next infers a workspace
    root above the project (stray package-lock.json in a parent folder), the
    output is mirrored under that relative path instead.
    """
    direct = standalone / "server.js"
    if direct.is_file():
        return direct
    candidates = [
        p
        for p in sorted(standalone.rglob("server.js"))
        if (p.parent / "package.json").is_file()
        and (p.parent / "node_modules").is_dir()
    ]
    return candidates[0] if candidates else None


def _check_python_compat(src: Path) -> None:
    """Refuse to update to a release that no longer matches the bundled Python."""
    try:
        from pip._vendor.packaging.specifiers import SpecifierSet  # type: ignore

        with open(src / "pyproject.toml", "rb") as f:
            requires = tomllib.load(f).get("project", {}).get("requires-python")
        if requires and f"{sys.version_info.major}.{sys.version_info.minor}" not in SpecifierSet(requires):
            raise RuntimeError(
                f"新版要求 Python {requires},而内置运行时是 "
                f"{sys.version_info.major}.{sys.version_info.minor},无法自动升级。"
            )
    except ModuleNotFoundError:
        pass  # pip always vendors packaging, but never say never


def stage_update(info: dict, log) -> None:
    """Download, patch, sync dependencies and build everything into staging.

    Raises on any problem; on failure the running install is untouched.
    """
    for stale in (STAGE_DIR, SRC_DIR, PENDING):
        if stale.exists():
            shutil.rmtree(stale, ignore_errors=True)
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)

    ref, kind = info["ref"], ("release" if info["channel"] == "release" else "main")
    log(f"下载上游源码({ref})…")
    _download(_source_zip_url(ref, kind), SRC_ZIP, log)
    src = _unpack_source(SRC_ZIP, SRC_DIR)
    if not (src / "pyproject.toml").is_file() or not (src / "frontend").is_dir():
        raise RuntimeError("源码包内容不符合预期(缺少 pyproject.toml 或 frontend)")
    _check_python_compat(src)

    staged_app = STAGE_DIR / "app"
    staged_app.mkdir(parents=True)
    log("复制后端源码…")
    for item in UPSTREAM_APP_ITEMS:
        s = src / item
        if not s.exists():
            raise RuntimeError(f"上游源码缺少 {item}")
        if s.is_dir():
            _copytree(s, staged_app / item)
        else:
            shutil.copy2(s, staged_app / item)
    _apply_patch(staged_app, PATCH_DATA_FOLDER, log)
    _patch_audio_uris(staged_app, log)
    for patch in PATCH_EMBEDDINGS:
        _apply_patch(staged_app, patch, log)

    log("从 uv.lock 生成本平台依赖清单…")
    lock_lines, fallback_deps = _lock_requirements(src / "uv.lock", src / "pyproject.toml")
    if lock_lines:
        (STAGE_DIR / "requirements-lock.txt").write_text("\n".join(lock_lines), encoding="utf-8")
    if fallback_deps:
        (STAGE_DIR / "requirements-pins.txt").write_text("\n".join(fallback_deps), encoding="utf-8")

    build = STAGE_DIR / "build"
    log("准备前端构建…")
    _copytree(src / "frontend", build, ignore_names=("__pycache__", "node_modules", ".next", "out"))
    npm_ci = _npm_cmd("ci", "--no-audit", "--no-fund")
    try:
        _run(npm_ci, cwd=build, env=_node_env(), log=log, what="npm ci(安装前端依赖)", timeout=3600)
    except RuntimeError:
        log("  npmjs 失败,改用 npmmirror 镜像重试…")
        mirror_env = _node_env()
        mirror_env.setdefault("npm_config_registry", "https://registry.npmmirror.com")
        _run(npm_ci, cwd=build, env=mirror_env, log=log, what="npm ci 重试(npmmirror)", timeout=3600)
    _run(_npm_cmd("run", "build"), cwd=build, env=_node_env(), log=log,
         what="next build(构建前端)", timeout=3600)

    server = _find_standalone_server(build / ".next" / "standalone")
    if server is None:
        raise RuntimeError("前端构建没有产出 standalone/server.js")
    if server.parent != (build / ".next" / "standalone"):
        # Next inferred a workspace root above the project (e.g. a stray
        # package-lock.json in the user profile) and mirrored the output
        # under that relative path - the bundle itself is fine.
        log(f"  standalone 产物位于推断的 workspace 路径下:{server.parent.name}/…")
    log("组装前端运行目录…")
    frontend = STAGE_DIR / "frontend"
    _copytree(server.parent, frontend, ignore_names=())
    _copytree(build / ".next" / "static", frontend / ".next" / "static", ignore_names=())
    if (build / "public").is_dir():
        _copytree(build / "public", frontend / "public", ignore_names=())
    if (build / "start-server.js").is_file():
        shutil.copy2(build / "start-server.js", frontend / "start-server.js")

    version = _staged_version(src, info)
    manifest = {
        "version": version,
        "channel": info["channel"],
        "ref": ref,
        "sha": info.get("sha"),
        "staged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (STAGE_DIR / "update.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    if PENDING.exists():
        shutil.rmtree(PENDING)
    STAGE_DIR.rename(PENDING)

    shutil.rmtree(SRC_DIR, ignore_errors=True)
    SRC_ZIP.unlink(missing_ok=True)
    shutil.rmtree(NPM_CACHE, ignore_errors=True)
    log(f"更新已就绪:{version}(下次启动生效)")
    _log_line(f"staged {version} ({info['channel']} {ref})")


def _staged_version(src: Path, info: dict) -> str:
    try:
        with open(src / "pyproject.toml", "rb") as f:
            version = tomllib.load(f)["project"]["version"].strip()
    except Exception:
        version = str(info.get("target") or "unknown")
    if info["channel"] == "main" and info.get("sha"):
        version = f"{version}+git.{info['sha'][:12]}"
    return version


# --------------------------------------------------------------------------
# apply / rollback (renames only - must run BEFORE services start)
# --------------------------------------------------------------------------

PIP_MARKER = UPDATE_DIR / "pip-interrupted.json"


_FREEZE_LINE = re.compile(r"^[A-Za-z0-9._\[\]-]+\s*==\s*[A-Za-z0-9.!+*<>=^-]+\s*$")


def _sanitize_freeze(text: str) -> str:
    """Make a pip freeze snapshot re-installable.

    Keep plain name==version pins AND name @ https://... direct-URL lines
    (the lock install registers its wheels as direct URLs - pip can
    reinstall those verbatim). Only drop local-path references (file:///,
    editables): the original packaging installed the project from a drive
    that no longer exists, and such lines abort the whole restore.
    """
    keep = []
    for ln in text.splitlines():
        s = ln.strip()
        if _FREEZE_LINE.match(s):
            keep.append(s)
        elif " @" in s and re.match(r"^[A-Za-z0-9._\[\]-]+\s*@\s*https?://", s):
            keep.append(s)
    return "\n".join(keep) + "\n"


def _pip_freeze() -> Path:
    proc = subprocess.run(
        [str(PYTHON_EXE), "-m", "pip", "freeze", "--all"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=CREATE_NO_WINDOW, timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pip freeze 失败:{(proc.stderr or '')[-300:]}")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = UPDATE_DIR / f"pip-env-{stamp}.txt"
    path.write_text(_sanitize_freeze(proc.stdout or ""), encoding="utf-8")
    return path


def _pip_restore(freeze_path: Path, log) -> None:
    pins = [ln.strip() for ln in _sanitize_freeze(freeze_path.read_text(encoding="utf-8")).splitlines() if ln.strip()]
    if not pins:
        log("依赖快照为空,跳过恢复。")
        return
    log(f"恢复更新前的依赖环境({len(pins)} 个包)…")
    _across_sources(
        "安装构建工具(setuptools/wheel)",
        [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
         "--retries", "5", "--timeout", "30", "setuptools", "wheel"],
        log,
    )
    _across_sources(
        "恢复依赖环境",
        [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
         "--retries", "5", "--timeout", "30", "--no-build-isolation", *pins],
        log,
    )


def _recover_interrupted_pip(log) -> None:
    """Best-effort convergence of site-packages after a killed pip run.

    take_pending_update writes PIP_MARKER before it touches pip and removes
    it after everything is swapped in. If the marker is still here at
    startup, the previous run died mid-way - try to restore the snapshotted
    environment so the (old) code and the (old) dependencies match again.
    A failed restore must NOT block the boot: the next apply converges the
    environment to the new pins anyway.
    """
    if not PIP_MARKER.is_file():
        return
    freeze = None
    try:
        freeze = Path(json.loads(PIP_MARKER.read_text(encoding="utf-8"))["freeze"])
    except Exception:
        pass
    if freeze and freeze.is_file():
        try:
            _pip_restore(freeze, log)
            freeze.unlink(missing_ok=True)
            PIP_MARKER.unlink(missing_ok=True)
            _log_line("recovered interrupted pip")
        except Exception as exc:
            log(f"  依赖环境恢复未完成:{str(exc).strip().splitlines()[-1][:200]}")
            log("  继续启动(稍后的更新应用会重新对齐依赖)。")
    else:
        log("检测到上次更新中断,但找不到依赖快照,跳过恢复。")
        PIP_MARKER.unlink(missing_ok=True)


def _remove_stale_installed_package(staged_app: Path, log) -> None:
    """Delete any pip-installed copy of the app package from site-packages.

    The original packaging installed the project from a local path; that copy
    shadows the portable app\\ tree (site-packages precedes ..\\..\\app on the
    ._pth sys.path) and silently breaks imports of newer code. The app
    directory must stay the single source of truth.
    """
    try:
        with open(staged_app / "pyproject.toml", "rb") as f:
            name = tomllib.load(f)["project"]["name"]
    except Exception:
        return
    pkg_dir = name.replace("-", "_")
    sp = PYTHON_EXE.parent / "Lib" / "site-packages"
    removed = []
    candidates = [sp / pkg_dir, *sp.glob(f"{pkg_dir}-*.dist-info"),
                  *sp.glob(f"{pkg_dir}-*.egg-info"), *sp.glob(f"{pkg_dir}-*.egg-link")]
    for candidate in candidates:
        if candidate.is_dir():
            shutil.rmtree(candidate, ignore_errors=True)
            removed.append(candidate.name)
        elif candidate.is_file():
            try:
                candidate.unlink()
                removed.append(candidate.name)
            except OSError:
                pass
    if removed:
        log(f"  已移除 site-packages 中的旧安装副本:{', '.join(sorted(set(removed)))}")
        _log_line(f"removed stale installed package: {', '.join(sorted(set(removed)))}")


def take_pending_update(log=print, force: bool = False) -> str | None:
    """Apply a staged update. Returns the new version, or None if none.

    Runs BEFORE any service starts. Order matters: dependencies are synced
    while the OLD code is still in place but nothing is imported yet, and
    the code swap itself is a handful of same-volume renames. Any failure
    leaves (or restores) the previous code + dependency state.
    """
    manifest_path = PENDING / "update.json"
    if not manifest_path.is_file():
        return None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = manifest.get("version", "unknown")
    if not force and manifest.get("apply_failures", 0) >= 3:
        log(f"更新 {version} 已连续失败 {manifest['apply_failures']} 次,暂停自动应用"
            "(可用 CLI 强制重试)。")
        return None
    log(f"应用待定更新:{version}")

    _recover_interrupted_pip(log)

    # Snapshot the current environment so an interrupted pip or a failed
    # smoke test can restore it.
    freeze = _pip_freeze()
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    PIP_MARKER.write_text(json.dumps({"freeze": str(freeze)}), encoding="utf-8")

    # Build tools must live in the main env: build isolation is broken on
    # the embeddable Python (._pth ignores PYTHONPATH in hook subprocesses).
    _across_sources(
        "安装构建工具(setuptools/wheel)",
        [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
         "--retries", "5", "--timeout", "30", "setuptools", "wheel"],
        log,
    )

    lockfile = PENDING / "requirements-lock.txt"
    if lockfile.is_file():
        # Exact locked artifacts (uv.lock) with --no-deps: reproduces the
        # upstream resolution including overrides pip cannot express.
        _run(
            [str(PYTHON_EXE), "-m", "pip", "install", "--no-warn-script-location",
             "--retries", "5", "--timeout", "30", "--no-build-isolation",
             "--no-deps", "-r", str(lockfile)],
            cwd=ROOT, env=os.environ.copy(), log=log,
            what=f"pip 安装锁定依赖({sum(1 for _ in open(lockfile, encoding='utf-8'))} 个包)",
            timeout=3600,
        )
    else:
        pins_file = PENDING / "requirements-pins.txt"
        if pins_file.is_file():
            pins = [ln.strip() for ln in pins_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            _pip_install(pins, log)
        else:
            log("  暂存更新缺少依赖清单,跳过依赖同步。")
    _remove_stale_installed_package(PENDING / "app", log)

    backup = UPDATE_DIR / f"backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    backup.mkdir(parents=True)

    moved = []  # (original path, backup path)
    try:
        for item in UPSTREAM_APP_ITEMS:
            target = APP_DIR / item
            if target.exists():
                dest = backup / "app" / item
                dest.parent.mkdir(parents=True, exist_ok=True)
                target.rename(dest)
                moved.append((target, dest))
        if FRONTEND_DIR.exists():
            dest = backup / "frontend"
            FRONTEND_DIR.rename(dest)
            moved.append((FRONTEND_DIR, dest))
        if VERSION_FILE.exists():
            dest = backup / "version.txt"
            VERSION_FILE.rename(dest)
            moved.append((VERSION_FILE, dest))

        for item in UPSTREAM_APP_ITEMS:
            source = PENDING / "app" / item
            if source.is_dir():
                source.rename(APP_DIR / item)
            elif source.is_file():
                shutil.copy2(source, APP_DIR / item)
        if (PENDING / "frontend").is_dir():
            (PENDING / "frontend").rename(FRONTEND_DIR)
        if (PENDING / "update.json").is_file():
            write_version(manifest.get("version", "unknown"))

        log("后端模块导入自检…")
        # Insert the app dir at position 0 explicitly: the ._pth sys.path
        # puts ..\..\app AFTER site-packages, so any shadowing copy there
        # (or a resolution surprise) must not win over the freshly swapped
        # code this smoke test is meant to validate.
        smoke = (
            "import sys; sys.path.insert(0, r'" + str(APP_DIR) + "'); "
            "import api.main; import open_notebook.database.migrate"
        )
        smoke_env = os.environ.copy()
        smoke_env.setdefault("OPEN_NOTEBOOK_ENCRYPTION_KEY", "smoke-test-only")
        # config.py creates DATA_FOLDER subdirs at import time - keep that
        # out of the real data folder (and out of app\) during the check.
        smoke_data = UPDATE_DIR / "smoke-data"
        smoke_data.mkdir(parents=True, exist_ok=True)
        smoke_env["OPEN_NOTEBOOK_DATA_FOLDER"] = str(smoke_data)
        _run(
            [str(PYTHON_EXE), "-X", "utf8", "-c", smoke],
            cwd=APP_DIR,
            env=smoke_env,
            log=log,
            what="后端模块导入自检",
            timeout=600,
        )
    except Exception:
        log("应用更新失败,正在回滚…")
        _restore(moved)
        try:
            _pip_restore(freeze, log)
        except Exception as exc:
            log(f"依赖环境恢复失败:{exc}(旧代码通常仍可运行)")
        PIP_MARKER.unlink(missing_ok=True)
        # Keep the staged update so the next startup can retry (network
        # hiccups are the usual cause); give up auto-retrying after 3.
        try:
            manifest["apply_failures"] = manifest.get("apply_failures", 0) + 1
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
        raise

    shutil.rmtree(PENDING, ignore_errors=True)
    PIP_MARKER.unlink(missing_ok=True)
    freeze.unlink(missing_ok=True)

    if manifest.get("channel") == "main" and manifest.get("sha"):
        state = _read_state()
        state["sha"] = manifest["sha"]
        _write_state(state)

    _prune_backups(keep=2)
    _log_line(f"applied {version}")
    return version


def _restore(moved: list[tuple[Path, Path]]) -> None:
    for original, saved in reversed(moved):
        try:
            if original.is_dir():
                shutil.rmtree(original, ignore_errors=True)
            elif original.is_file():
                original.unlink(missing_ok=True)
            saved.rename(original)
        except OSError:
            pass


def restore_last_backup(log=print) -> bool:
    """Move the newest backup contents back (rollback after failed boot)."""
    backups = sorted(UPDATE_DIR.glob("backup-*"), reverse=True)
    if not backups:
        return False
    backup = backups[0]
    log(f"回滚到更新前版本({backup.name})…")
    moved = []
    for saved in sorted(backup.rglob("*")):
        rel = saved.relative_to(backup)
        original = ROOT / rel
        if saved.is_dir() and not original.exists():
            saved.rename(original)
            moved.append((original, saved))
        elif saved.is_file():
            original.parent.mkdir(parents=True, exist_ok=True)
            if original.is_dir():
                shutil.rmtree(original, ignore_errors=True)
            elif original.is_file():
                original.unlink()
            saved.rename(original)
            moved.append((original, saved))
    shutil.rmtree(backup, ignore_errors=True)
    _log_line("rolled back")
    return True


def _prune_backups(keep: int) -> None:
    backups = sorted(UPDATE_DIR.glob("backup-*"), reverse=True)
    for stale in backups[keep:]:
        shutil.rmtree(stale, ignore_errors=True)


# --------------------------------------------------------------------------
# single-instance guard for CLI use
# --------------------------------------------------------------------------


def app_running() -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Global\\OpenNotebook-SingleInstance")
    already = ctypes.get_last_error() == 183 and handle
    if handle:
        kernel32.CloseHandle(handle)
    return bool(already)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _cli() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action != "status" and app_running():
        print("应用正在运行,请先退出 OpenNotebook 再执行更新操作。")
        return 1

    def log(message: str) -> None:
        print(message, flush=True)

    if action == "status":
        print(f"当前版本: {read_version()}")
        print(f"更新通道: {channel()}")
        print(f"待应用更新: {'有 → ' + PENDING.as_posix() if PENDING.is_dir() else '无'}")
        print(f"前端模式: {'standalone (8502)' if (FRONTEND_DIR / 'server.js').is_file() else '未安装，请重新组装 runtime'}")
        return 0
    if action == "check":
        info = check(force=True)
        if info is None:
            print("无法连接更新源,请稍后再试。")
            return 1
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    if action == "stage":
        info = check(force=True)
        if not info or not info.get("available"):
            print("没有可用的更新。")
            return 0
        stage_update(info, log)
        return 0
    if action == "apply":
        version = take_pending_update(log, force=True)
        print(f"已应用:{version}" if version else "没有待应用的更新。")
        return 0 if version else 0
    if action == "rollback":
        print("已回滚" if restore_last_backup(log) else "没有可回滚的备份。")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
