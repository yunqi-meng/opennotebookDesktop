"""Build a fresh Windows x64 runtime next to the checked-in desktop launcher."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "open-notebook-main/open-notebook-main"
WEB = SOURCE / "frontend"
TARGET = ROOT / "OpenNotebook/runtime"


def download(url, dest, digest):
    print(f"Downloading {dest.name}", flush=True)
    urllib.request.urlretrieve(url, dest)
    with dest.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise RuntimeError(f"SHA256 mismatch: {dest.name}")


def build(runtime):
    node = shutil.which("node.exe")
    uv = shutil.which("uv.exe") or Path.home() / ".local/bin/uv.exe"
    if not node or not Path(uv).is_file():
        raise RuntimeError("Install Node.js with npm and uv first.")
    npm = Path(node).parent / "node_modules/npm"
    cli = npm / "bin/npm-cli.js"
    if not cli.is_file():
        raise RuntimeError(f"Missing {cli}")
    py = runtime / "python"
    archive = runtime.parent / "python.zip"
    download("https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip",
             archive, "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3")
    with zipfile.ZipFile(archive) as z:
        z.extractall(py)
    shutil.copy2(py / "pythonw.exe", py / "OpenNotebook.exe")
    (py / "python312._pth").write_text(
        "python312.zip\n.\nLib/site-packages\n../../app\nimport site\n", encoding="ascii")
    download("https://github.com/surrealdb/surrealdb/releases/download/v2.7.0/surreal-v2.7.0.windows-amd64.exe",
             runtime / "surreal.exe", "55c7e05ee2b68ec0d8b86c4b588e9b9807f257af8c15c05d17074514c64d8c91")
    deps = runtime.parent / "requirements.txt"
    packages = py / "Lib/site-packages"
    subprocess.run([uv, "export", "--frozen", "--no-dev", "--no-emit-project",
                    "--output-file", deps, "--quiet"], cwd=SOURCE, check=True)
    install = [uv, "pip", "install", "--python", "3.12", "--target", packages, "--link-mode", "copy"]
    subprocess.run([*install, "--no-deps", "-r", deps], check=True)
    subprocess.run([*install, "pywebview==6.2.1", "pythonnet==3.2.1", "onnxruntime==1.32.0", "pip"], check=True)
    # Cache upstream's token counter at build time for offline first use.
    subprocess.run(
        [py / "python.exe", "-X", "utf8", "-c",
         "import tiktoken; tiktoken.get_encoding('o200k_base')"],
        env=dict(os.environ, TIKTOKEN_CACHE_DIR=str(runtime / "tiktoken-cache")),
        check=True,
    )
    subprocess.run(
        [py / "python.exe", "-X", "utf8", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "from portable_embedding import LocalEmbedding; "
         "assert len(LocalEmbedding().embed(['test'])[0]) == 512",
         TARGET.parent / "app"],
        check=True,
    )
    shutil.copy2(next((packages / "imageio_ffmpeg/binaries").glob("ffmpeg*.exe")), runtime / "ffmpeg.exe")
    shutil.copytree(npm, runtime / "node/node_modules/npm")
    shutil.copy2(node, runtime / "node/node.exe")
    shutil.copy2(WEB / "src/app/favicon.ico", runtime / "opennotebook.ico")
    env = dict(os.environ, NEXT_TELEMETRY_DISABLED="1", INTERNAL_API_URL="http://127.0.0.1:5055")
    for args in (["ci", "--no-audit", "--no-fund"], ["run", "build"]):
        subprocess.run([node, cli, *args], cwd=WEB, env=env, check=True)
    out = runtime / "frontend"
    shutil.copytree(WEB / ".next/standalone", out)
    shutil.copytree(WEB / ".next/static", out / ".next/static", dirs_exist_ok=True)
    shutil.copytree(WEB / "public", out / "public", dirs_exist_ok=True)
    if not (out / "server.js").is_file():
        raise RuntimeError("Missing standalone/server.js. Check Next.js workspace root.")
    subprocess.run([py / "python.exe", "-X", "utf8", "-c", "import webview, clr, uvicorn, onnxruntime, tokenizers"], check=True)


if __name__ == "__main__":
    if TARGET.exists():
        raise SystemExit("OpenNotebook/runtime already exists. Move it aside before rebuilding.")
    with tempfile.TemporaryDirectory(dir=TARGET.parent, prefix=".build-") as tmp:
        stage = Path(tmp) / "runtime"
        build(stage)
        stage.rename(TARGET)
    print("Ready: OpenNotebook/OpenNotebook.exe")
