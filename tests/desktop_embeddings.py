"""Run with OpenNotebook/runtime/python/python.exe -X utf8 tests/desktop_embeddings.py."""

import asyncio
import os
import tempfile
import time
from pathlib import Path

import httpx
import desktop_app as desktop


def verify():
    desktop.DB_PORT, desktop.API_PORT = 18765, 18766
    assert not any(desktop.port_open(p) for p in (desktop.DB_PORT, desktop.API_PORT))
    os.environ.pop("OPEN_NOTEBOOK_PASSWORD", None)
    desktop.configure_env()
    # Block external HTTP in test subprocesses. Internal services use loopback.
    os.environ.update(
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
        NO_PROXY="localhost,127.0.0.1",
    )
    processes = []
    try:
        processes.append(
            desktop.spawn(
                "db.log",
                desktop.SURREAL_EXE,
                [
                    "start",
                    "--bind",
                    f"127.0.0.1:{desktop.DB_PORT}",
                    "--user",
                    os.environ["SURREAL_USER"],
                    "--pass",
                    os.environ["SURREAL_PASSWORD"],
                    "memory",
                ],
                desktop.ROOT,
            )
        )
        assert desktop.wait_for_port(desktop.DB_PORT, 20)
        processes.append(
            desktop.spawn(
                "api.log",
                desktop.PYTHONW,
                [
                    "-X",
                    "utf8",
                    "-m",
                    "uvicorn",
                    "api.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(desktop.API_PORT),
                ],
                desktop.APP_DIR,
            )
        )
        assert desktop.wait_for_api(90)
        processes.append(
            desktop.spawn(
                "worker.log",
                desktop.PYTHONW,
                ["-X", "utf8", "portable_worker.py"],
                desktop.APP_DIR,
            )
        )
        with httpx.Client(
            base_url=f"http://127.0.0.1:{desktop.API_PORT}/api/",
            trust_env=False,
            timeout=30,
        ) as client:
            model = (
                client.get("models/defaults")
                .raise_for_status()
                .json()["default_embedding_model"]
            )
            assert model
            test = client.post(f"models/{model}/test").raise_for_status().json()
            print(test, flush=True)
            assert test["success"] and "512" in test["message"]
            for text in ("苹果和香蕉富含维生素", "计算机网络通信协议"):
                client.post(
                    "notes", json={"title": text, "content": text}
                ).raise_for_status()
            for _ in range(45):
                time.sleep(1)
                response = (
                    client.post(
                        "search",
                        json={
                            "query": "哪些水果有营养",
                            "type": "vector",
                            "minimum_score": 0,
                        },
                    )
                    .raise_for_status()
                    .json()
                )
                if response["total_count"] == 2:
                    print(response, flush=True)
                    assert "香蕉" in str(response["results"][0])
                    from portable_embedding import register_local_embedding

                    asyncio.run(register_local_embedding())
                    assert len(client.get("models?type=embedding").json()) == 1
                    other = (
                        client.post(
                            "models",
                            json={
                                "name": "another-model",
                                "type": "embedding",
                                "provider": "ollama",
                            },
                        )
                        .raise_for_status()
                        .json()["id"]
                    )
                    client.put(
                        "models/defaults", json={"default_embedding_model": other}
                    ).raise_for_status()
                    asyncio.run(register_local_embedding())
                    assert (
                        client.get("models/defaults").json()["default_embedding_model"]
                        == other
                    )
                    print("No duplicate registration. Custom default preserved.")
                    return
            raise AssertionError(response)
    finally:
        for process in reversed(processes):
            desktop.kill_process(process)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        desktop.DATA = Path(tmp)
        desktop.LOGS = desktop.DATA / "logs"
        try:
            verify()
        except Exception:
            for log in desktop.LOGS.glob("*.log"):
                print(log.read_text(encoding="utf8", errors="replace")[-1800:])
            raise
