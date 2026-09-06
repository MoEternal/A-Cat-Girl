from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request

from .update_helper import extract_release, write_status


RELEASE_API = "https://api.github.com/repos/MoEternal/A-Cat-Girl/releases/latest"
RELEASE_PAGE = "https://github.com/MoEternal/A-Cat-Girl/releases/latest"
DOWNLOAD_PREFIX = "https://github.com/MoEternal/A-Cat-Girl/releases/download/"
router = APIRouter(prefix="/api/updates")


def version_tuple(value: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value)
    return tuple(map(int, match.groups())) if match else ()


class AppUpdater:
    def __init__(self, root: Path, data_dir: Path, version: str, edition: str):
        self.root, self.data_dir = root.resolve(), data_dir.resolve()
        self.version, self.edition = version, edition
        self.status_path = self.data_dir / "app-update.json"
        self.release: dict = {}
        self.checked_at = 0.0
        self.check_lock, self.start_lock = asyncio.Lock(), asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.shutdown = None
        candidate = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
        self.uv = shutil.which("uv") or (str(candidate) if candidate.is_file() else "")
        if self.info()["status"] in {"downloading", "restarting"}:
            write_status(self.status_path, {"status": "error", "progress": 0,
                                            "error": "上次更新未完成，请重试或前往 GitHub 手动下载。"})

    def info(self) -> dict:
        tag = str(self.release.get("tag_name") or "")
        latest = tag.removeprefix("v") if version_tuple(tag) else ""
        suffix = "tar.gz" if self.edition == "linux" else "zip"
        name = f"A-Cat-Girl-v{latest}-{self.edition}.{suffix}"
        asset = next((item for item in self.release.get("assets", []) if item.get("name") == name), {})
        available = bool(latest and not self.release.get("draft") and not self.release.get("prerelease")
                         and version_tuple(latest) > version_tuple(self.version))
        checksum = re.fullmatch(r"sha256:[0-9a-fA-F]{64}", str(asset.get("digest") or ""))
        supported = self.edition in {"windows-x64", "windows-web-x64", "linux"}
        supported = supported and (self.root / "VERSION.txt").is_file() and self.shutdown is not None
        supported = supported and (self.edition == "windows-x64" or bool(self.uv))
        try:
            state = json.loads(self.status_path.read_text("utf-8"))
        except (OSError, ValueError):
            state = {}
        return {"current_version": self.version, "latest_version": latest, "available": available,
                "can_update": bool(supported and checksum and asset.get("browser_download_url", "").startswith(DOWNLOAD_PREFIX)),
                "release_url": RELEASE_PAGE, "status": state.get("status", "idle"),
                "progress": state.get("progress", 0), "error": state.get("error", "")}

    async def check(self, *, force: bool = False) -> dict:
        async with self.check_lock:
            if force or not self.checked_at or time.monotonic() - self.checked_at >= 900:
                self.checked_at = time.monotonic()
                try:
                    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                        response = await client.get(RELEASE_API, headers={"Accept": "application/vnd.github+json"})
                        response.raise_for_status()
                        release = response.json()
                        self.release = release if isinstance(release, dict) else {}
                except (httpx.HTTPError, ValueError):
                    self.release = {}
        return self.info()

    async def start(self) -> dict:
        async with self.start_lock:
            if (self.task is not None and not self.task.done()) or self.info()["status"] == "restarting":
                raise ValueError("更新正在进行")
            info = await self.check(force=True)
            if not info["available"] or not info["can_update"]:
                raise ValueError("当前没有可自动安装的发布包，请前往 GitHub 下载。")
            write_status(self.status_path, {"status": "downloading", "progress": 0, "error": ""})
            self.task = asyncio.create_task(self._download(info["latest_version"]), name="app-update")
        return self.info()

    async def _download(self, version: str) -> None:
        process = None
        try:
            suffix = "tar.gz" if self.edition == "linux" else "zip"
            package_name = f"A-Cat-Girl-v{version}-{self.edition}"
            asset = next(item for item in self.release["assets"] if item.get("name") == f"{package_name}.{suffix}")
            size = int(asset["size"])
            if not 0 < size <= 512 * 1024**2:
                raise ValueError("更新包大小无效")
            job = self.root / "backups" / f"update-{version}-{uuid4().hex[:12]}"
            if not job.resolve().is_relative_to(self.root):
                raise ValueError("更新暂存目录越界")
            job.mkdir(parents=True)
            archive = job / f"release.{suffix}"
            digest, received = hashlib.sha256(), 0
            async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
                async with client.stream("GET", asset["browser_download_url"]) as response:
                    response.raise_for_status()
                    with archive.open("wb") as output:
                        async for chunk in response.aiter_bytes(1024 * 1024):
                            received += len(chunk)
                            if received > size:
                                raise ValueError("更新包大小与发布记录不一致")
                            output.write(chunk)
                            digest.update(chunk)
                            write_status(self.status_path, {"status": "downloading", "progress": received * 100 // size, "error": ""})
            if received != size or digest.hexdigest() != asset["digest"].split(":", 1)[1].lower():
                raise ValueError("更新包 SHA256 校验失败，原程序保持不变")
            payload = await asyncio.to_thread(extract_release, archive, job / "payload", package_name, version)
            if self.edition == "windows-x64":
                helper = [str(payload / "A Cat Girl.exe"), "--apply-update"]
                restart = [str(self.root / "A Cat Girl.exe")]
            else:
                helper = [sys.executable, str(payload / "backend/src/catgirl/update_helper.py")]
                python = self.root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
                restart = [str(python), "-m", "catgirl"]
            if not Path(helper[0]).is_file() or (self.edition != "windows-x64" and not Path(helper[1]).is_file()):
                raise ValueError("更新包缺少更新助手")
            plan_path = job / "plan.json"
            plan_path.write_text(json.dumps({"root": str(self.root), "payload": str(payload),
                                            "data_dir": str(self.data_dir), "status_path": str(self.status_path),
                                            "version": version, "edition": self.edition, "pid": os.getpid(),
                                            "restart": restart, "uv": self.uv}), encoding="utf-8")
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            with (job / "helper.log").open("wb") as log:
                process = subprocess.Popen([*helper, str(plan_path)], cwd=job, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log,
                                           env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}, **options)
            for _ in range(120):
                if (job / "ready").is_file():
                    break
                if process.poll() is not None:
                    raise RuntimeError("更新助手启动失败")
                await asyncio.sleep(0.25)
            else:
                process.terminate()
                raise TimeoutError("更新助手启动超时")
            write_status(self.status_path, {"status": "restarting", "progress": 100, "error": ""})
            await asyncio.sleep(0.5)
            self.shutdown()
        except Exception as exc:
            if process is not None and process.poll() is None:
                process.terminate()
            write_status(self.status_path, {"status": "error", "progress": 0, "error": str(exc)})


@router.get("")
async def check_update(request: Request) -> dict:
    return await request.app.state.updater.check()


@router.post("", status_code=202)
async def start_update(request: Request) -> dict:
    try:
        return await request.app.state.updater.start()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
