from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import httpx
import pytest

from catgirl import update_helper, updater


def release_zip(files: dict[str, bytes], edition: str = "windows-x64") -> bytes:
    archive = BytesIO()
    with ZipFile(archive, "w") as output:
        for name, content in files.items():
            output.writestr(f"A-Cat-Girl-v1.2.1-{edition}/{name}", content)
    return archive.getvalue()


def test_update_replaces_program_files_and_preserves_user_data(tmp_path: Path) -> None:
    root, payload = tmp_path / "installed", tmp_path / "payload"
    protected = {
        "data/catgirl.db": b"presets, settings and chat history",
        "data/secret.key": b"retained key",
        ".env": b"CATGIRL_PORT=9000",
        "logs/catgirl.log": b"retained logs",
        "backups/retained.txt": b"retained backup",
        "runtime/plugins/memory_system/memory_records/bindings.json": b"retained memory",
        "runtime/plugins/baibai_book/ui/uploads/orb.png": b"retained image",
        "runtime/plugins/sticker_reply/assets/happy/user.png": b"retained sticker",
        ".venv/retained.txt": b"retained environment",
    }
    for name, content in {**protected, "A Cat Girl.exe": b"old program"}.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        replacement = payload / name
        replacement.parent.mkdir(parents=True, exist_ok=True)
        replacement.write_bytes(b"release content")
    (payload / "VERSION.txt").write_text("1.2.1", encoding="utf-8")
    backup = tmp_path / "program-backup"
    update_helper.replace_program(root, payload, backup, "windows-x64")
    assert (root / "A Cat Girl.exe").read_bytes() == b"release content"
    assert (backup / "A Cat Girl.exe").read_bytes() == b"old program"
    assert (root / "VERSION.txt").read_text("utf-8") == "1.2.1"
    assert all((root / name).read_bytes() == content for name, content in protected.items())


def test_update_copy_failure_restores_previous_program(tmp_path: Path, monkeypatch) -> None:
    root, payload, backup = [tmp_path / name for name in ("installed", "payload", "backup")]
    root.mkdir()
    payload.mkdir()
    for name in ("A Cat Girl.exe", "VERSION.txt"):
        (root / name).write_text("old", encoding="utf-8")
        (payload / name).write_text("new", encoding="utf-8")
    original_copy = update_helper.shutil.copy2

    def fail_second_file(source, destination, *args, **kwargs):
        if Path(source) == payload / "VERSION.txt":
            raise OSError("fixture copy failure")
        return original_copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(update_helper.shutil, "copy2", fail_second_file)
    with pytest.raises(OSError, match="fixture copy failure"):
        update_helper.replace_program(root, payload, backup, "windows-x64")
    assert (root / "A Cat Girl.exe").read_text("utf-8") == "old"
    assert (root / "VERSION.txt").read_text("utf-8") == "old"


@pytest.mark.parametrize("entry", ["../escape.txt", "/absolute.txt", "C:/escape.txt", "folder/../../escape.txt"])
def test_release_archive_rejects_escaping_paths(tmp_path: Path, entry: str) -> None:
    archive = tmp_path / "release.zip"
    with ZipFile(archive, "w") as output:
        output.writestr(entry, "bad")
    with pytest.raises(ValueError):
        update_helper.extract_release(archive, tmp_path / "extracted", "A-Cat-Girl-v1.2.1-windows-x64", "1.2.1")
    assert not (tmp_path / "escape.txt").exists()


def test_release_archive_rejects_symbolic_links(tmp_path: Path) -> None:
    archive = tmp_path / "release.zip"
    with ZipFile(archive, "w") as output:
        entry = ZipInfo("A-Cat-Girl-v1.2.1-windows-x64/link")
        entry.create_system = 3
        entry.external_attr = 0o120777 << 16
        output.writestr(entry, "../data")
    with pytest.raises(ValueError):
        update_helper.extract_release(archive, tmp_path / "extracted", "A-Cat-Girl-v1.2.1-windows-x64", "1.2.1")


@pytest.mark.parametrize("tag,available", [("v1.2.1", True), ("v1.10.0", True), ("v1.2.0", False), ("v1.1.9", False), ("v1.3.0-beta.1", False)])
def test_update_check_compares_release_versions(tmp_path: Path, monkeypatch, tag: str, available: bool) -> None:
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(200, json={"tag_name": tag, "prerelease": False, "draft": False, "assets": []})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(updater.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))
    manager = updater.AppUpdater(tmp_path, tmp_path / "data", "1.2.0", "windows-x64")

    async def check():
        first = await manager.check()
        await manager.check()
        return first

    result = asyncio.run(check())
    assert result["available"] is available
    assert result["current_version"] == "1.2.0"
    assert len(requests) == 1


def test_checksum_failure_keeps_installed_files_and_process_running(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "A Cat Girl.exe").write_bytes(b"running program")
    (tmp_path / "VERSION.txt").write_text("1.2.0", encoding="utf-8")
    closed = []
    package = release_zip({"VERSION.txt": b"1.2.1", "A Cat Girl.exe": b"new program"})
    asset = {
        "name": "A-Cat-Girl-v1.2.1-windows-x64.zip", "size": len(package),
        "digest": "sha256:" + "0" * 64,
        "browser_download_url": "https://github.com/MoEternal/A-Cat-Girl/releases/download/v1.2.1/A-Cat-Girl-v1.2.1-windows-x64.zip",
    }

    def respond(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"tag_name": "v1.2.1", "assets": [asset]})
        return httpx.Response(200, content=package)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(updater.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))
    manager = updater.AppUpdater(tmp_path, tmp_path / "data", "1.2.0", "windows-x64")
    manager.shutdown = lambda: closed.append(True)

    async def run():
        await manager.start()
        await manager.task
        return await manager.check()

    result = asyncio.run(run())
    assert result["status"] == "error"
    assert "校验" in result["error"]
    assert not closed
    assert (tmp_path / "A Cat Girl.exe").read_bytes() == b"running program"
    assert (tmp_path / "VERSION.txt").read_text("utf-8") == "1.2.0"


@pytest.mark.parametrize("edition", ["windows-x64", "windows-web-x64", "linux"])
def test_download_helper_replacement_and_restart_preserve_data(tmp_path: Path, monkeypatch, edition: str) -> None:
    root = tmp_path / "A-Cat-Girl-old-private"
    root.mkdir()
    data = tmp_path / "custom-data"
    data.mkdir()
    (data / "catgirl.db").write_bytes(b"original presets, settings, chats")
    (data / "secret.key").write_bytes(b"original key")
    (root / "VERSION.txt").write_text("1.2.0", encoding="utf-8")
    (root / "A Cat Girl.exe").write_bytes(b"old program")
    (root / ".env").write_bytes(b"user settings")
    # A local stand-in records dependency synchronization without installing packages.
    (root / "sync").write_text("from pathlib import Path; Path('dependencies-synced').touch()", encoding="utf-8")
    files = {
        "VERSION.txt": b"1.2.1", "A Cat Girl.exe": b"new program",
        "runtime/python312.dll": b"new runtime", "runtime/frontend/dist/index.html": b"new page",
        "pyproject.toml": b"new project", "uv.lock": b"new lockfile",
        "backend/src/catgirl/update_helper.py": Path(update_helper.__file__).read_bytes(),
        "backend/src/catgirl/__main__.py": b"# new entry",
        "frontend/dist/index.html": b"new page", "data/catgirl.db": b"must not copy",
        ".env": b"must not copy",
    }
    suffix = "tar.gz" if edition == "linux" else "zip"
    if edition == "linux":
        archive = BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as output:
            for name, content in files.items():
                entry = tarfile.TarInfo(f"A-Cat-Girl-v1.2.1-linux/{name}")
                entry.size = len(content)
                output.addfile(entry, BytesIO(content))
        package = archive.getvalue()
    else:
        package = release_zip(files, edition)
    asset = {
        "name": f"A-Cat-Girl-v1.2.1-{edition}.{suffix}", "size": len(package),
        "digest": "sha256:" + hashlib.sha256(package).hexdigest(),
        "browser_download_url": updater.DOWNLOAD_PREFIX + f"v1.2.1/release.{suffix}",
    }

    def respond(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"tag_name": "v1.2.1", "assets": [asset]})
        return httpx.Response(200, content=package)

    original_client, original_popen = httpx.AsyncClient, subprocess.Popen
    monkeypatch.setattr(updater.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs))
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    old = original_popen([sys.executable, "-c", "import time; time.sleep(60)"], **options)
    helpers, environments = [], []

    def launch_helper(command, **kwargs):
        plan_path = Path(command[-1])
        plan = json.loads(plan_path.read_text("utf-8"))
        assert plan["root"] == str(root.resolve())
        assert plan["data_dir"] == str(data.resolve())
        plan["pid"] = old.pid
        plan["restart"] = [sys.executable, "-c", "import os; from pathlib import Path; Path('restarted').write_text(os.environ['CATGIRL_DATA_DIR'], encoding='utf-8')"]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        environments.append(kwargs.get("env", {}))
        helper_path = str(update_helper.__file__) if edition == "windows-x64" else command[1]
        process = original_popen([sys.executable, helper_path, str(plan_path)], **kwargs)
        helpers.append(process)
        return process

    monkeypatch.setattr(updater.subprocess, "Popen", launch_helper)
    manager = updater.AppUpdater(root, data, "1.2.0", edition)
    manager.uv = sys.executable

    def shutdown():
        old.terminate()
        old.wait(timeout=5)

    manager.shutdown = shutdown

    async def run():
        assert (await manager.start())["status"] == "downloading"
        with pytest.raises(ValueError, match="正在进行"):
            await manager.start()
        await manager.task

    try:
        asyncio.run(run())
        assert len(helpers) == 1, manager.info()
        assert helpers[0].wait(timeout=15) == 0
        deadline = time.monotonic() + 5
        while not (root / "restarted").is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (root / "restarted").read_text("utf-8") == str(data.resolve())
        assert manager.info()["status"] == "success"
        assert environments[0].get("PYINSTALLER_RESET_ENVIRONMENT") == "1"
        assert (root / "VERSION.txt").read_text("utf-8") == "1.2.1"
        assert next((root / "backups").glob("update-*/previous/VERSION.txt")).read_text("utf-8") == "1.2.0"
        assert (data / "catgirl.db").read_bytes() == b"original presets, settings, chats"
        assert (data / "secret.key").read_bytes() == b"original key"
        assert (root / ".env").read_bytes() == b"user settings"
        assert not (root / "data/catgirl.db").exists()
        assert (root / "dependencies-synced").exists() is (edition != "windows-x64")
    finally:
        for process in [old, *helpers]:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


@pytest.mark.parametrize("status", ["downloading", "restarting"])
def test_interrupted_update_can_be_retried_after_restart(tmp_path: Path, status: str) -> None:
    update_helper.write_status(tmp_path / "data/app-update.json", {"status": status, "progress": 42})
    manager = updater.AppUpdater(tmp_path, tmp_path / "data", "1.2.0", "windows-x64")
    assert manager.info()["status"] == "error"
    assert manager.info()["error"]


def test_dependency_failure_restores_program_and_old_dependencies(tmp_path: Path, monkeypatch) -> None:
    job = tmp_path / "backups/update-test"
    payload = job / "payload"
    payload.mkdir(parents=True)
    (tmp_path / "VERSION.txt").write_text("1.2.0", encoding="utf-8")
    (payload / "VERSION.txt").write_text("1.2.1", encoding="utf-8")
    plan = {"root": str(tmp_path), "payload": str(payload), "data_dir": str(tmp_path / "data"),
            "status_path": str(tmp_path / "data/app-update.json"), "version": "1.2.1",
            "edition": "windows-web-x64", "pid": 0, "restart": ["test-app"], "uv": "test-uv"}
    plan_path = job / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    versions, restarted = [], []

    def sync(command, **kwargs):
        versions.append((tmp_path / "VERSION.txt").read_text("utf-8"))
        if len(versions) == 1:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(update_helper, "wait_for_exit", lambda pid: None)
    monkeypatch.setattr(update_helper.subprocess, "run", sync)
    monkeypatch.setattr(update_helper.subprocess, "Popen", lambda *args, **kwargs: restarted.append(args))
    assert update_helper.main(str(plan_path)) == 1
    assert versions == ["1.2.1", "1.2.0"]
    assert (tmp_path / "VERSION.txt").read_text("utf-8") == "1.2.0"
    assert len(restarted) == 1
    assert json.loads(Path(plan["status_path"]).read_text("utf-8"))["status"] == "error"


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_tar_release_rejects_links_and_special_files(tmp_path: Path, kind: bytes) -> None:
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        entry = tarfile.TarInfo("A-Cat-Girl-v1.2.1-linux/link")
        entry.type, entry.linkname = kind, "../data"
        output.addfile(entry)
    with pytest.raises(ValueError):
        update_helper.extract_release(archive, tmp_path / "payload", "A-Cat-Girl-v1.2.1-linux", "1.2.1")


def test_update_api_requires_administrator_session(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from catgirl.main import create_app

    app = create_app(tmp_path / "data")

    async def check(**kwargs):
        return app.state.updater.info()

    monkeypatch.setattr(app.state.updater, "check", check)
    with TestClient(app) as client:
        assert client.get("/api/updates").status_code == 428
        assert client.post("/api/updates").status_code == 428
        assert client.post("/api/auth/setup", json={"username": "admin", "password": "test-update-password"}).status_code == 201
        assert client.get("/api/updates").status_code == 200
        assert client.post("/api/updates").status_code == 400
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/updates").status_code == 401
        assert client.post("/api/updates").status_code == 401
