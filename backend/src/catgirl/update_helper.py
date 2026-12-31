from __future__ import annotations

import ctypes
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from uuid import uuid4


def write_status(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def extract_release(archive: Path, destination: Path, package_name: str, version: str) -> Path:
    zipped = archive.name.endswith(".zip")
    with zipfile.ZipFile(archive) if zipped else tarfile.open(archive, "r:gz") as source:
        members = source.infolist() if zipped else source.getmembers()
        total = 0
        for member in members:
            name = member.filename if zipped else member.name
            relative = PurePosixPath(name.replace("\\", "/"))
            linked = stat.S_ISLNK(member.external_attr >> 16) if zipped else not (member.isfile() or member.isdir())
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                    or any(":" in part for part in relative.parts)
                    or relative.parts[0] != package_name or linked):
                raise ValueError("更新包包含不安全的文件路径")
            total += member.file_size if zipped else member.size
        if len(members) > 15000 or total > 2 * 1024**3:
            raise ValueError("更新包解压大小超出限制")
        if shutil.disk_usage(destination.parent).free < total * 2 + 32 * 1024**2:
            raise OSError("磁盘空间不足，无法解压并备份程序")
        if zipped:
            source.extractall(destination)
        else:
            source.extractall(destination, filter="data")
    payload = destination / package_name
    if (payload / "VERSION.txt").read_text("utf-8-sig").strip() != version:
        raise ValueError("更新包版本与发布版本不一致")
    return payload


def program_files(payload: Path, edition: str) -> list[Path]:
    directories = {"runtime"} if edition == "windows-x64" else {"backend", "plugins", "deploy", "docs"}
    files = {"A Cat Girl.exe", "VERSION.txt", "README.md", "THIRD_PARTY_NOTICES.md", "WEBVIEW-README.txt"}
    if edition != "windows-x64":
        files = {"VERSION.txt", "README.md", "THIRD_PARTY_NOTICES.md", "pyproject.toml", "uv.lock",
                 "启动一只猫娘.cmd", "WEB-SERVER-README.txt", "start.sh", "README-LINUX.txt", ".env.example"}
    files.add("reset-password.sh" if edition == "linux" else "重置密码.bat")
    result = []
    for source in sorted(payload.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(payload)
        parts = relative.parts
        if parts[0] not in directories and relative.as_posix() not in files and parts[:2] != ("frontend", "dist"):
            continue
        if any(part in {"__pycache__", "memory_records", "uploads"} for part in parts):
            continue
        if "sticker_reply" in parts and "assets" in parts:
            continue
        result.append(relative)
    return result


def restore_program(root: Path, backup: Path, changed: list[tuple[Path, bool]]) -> None:
    for relative, existed in reversed(changed):
        if existed:
            shutil.copy2(backup / relative, root / relative)
        else:
            (root / relative).unlink(missing_ok=True)


def replace_program(root: Path, payload: Path, backup: Path, edition: str) -> list[tuple[Path, bool]]:
    root = root.resolve()
    files = program_files(payload, edition)
    for relative in files:
        if (root / relative).resolve() != root / relative:
            raise ValueError("程序文件通过链接指向其他目录，无法自动替换")
    changed = []
    try:
        for relative in files:
            target, saved = root / relative, backup / relative
            existed = target.exists()
            if existed:
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)
            changed.append((relative, existed))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(payload / relative, target)
    except Exception:
        restore_program(root, backup, changed)
        raise
    return changed


def wait_for_exit(pid: int) -> None:
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if handle:
            try:
                if kernel.WaitForSingleObject(handle, 120000) != 0:
                    raise TimeoutError("原程序未退出，已取消替换")
            finally:
                kernel.CloseHandle(handle)
        elif ctypes.get_last_error() != 87:
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.25)
        raise TimeoutError("原程序未退出，已取消替换")


def main(plan_path: str) -> int:
    plan_file = Path(plan_path).resolve()
    plan = json.loads(plan_file.read_text("utf-8"))
    root, payload = Path(plan["root"]).resolve(), Path(plan["payload"]).resolve()
    job = plan_file.parent
    status_path = Path(plan["status_path"])
    if not job.is_relative_to(root / "backups") or not payload.is_relative_to(job):
        raise ValueError("更新暂存目录越界")
    status = {"status": "restarting", "progress": 100, "error": "", "target_version": plan["version"]}
    backup = job / "previous"
    process_options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    environment = {**os.environ, "CATGIRL_DATA_DIR": plan["data_dir"], "UV_LINK_MODE": "copy",
                   "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    parent_exited = False
    changed = []
    try:
        (job / "ready").write_text("ready", encoding="ascii")
        wait_for_exit(int(plan["pid"]))
        parent_exited = True
        changed = replace_program(root, payload, backup, plan["edition"])
        if plan["edition"] != "windows-x64":
            with (job / "dependencies.log").open("wb") as log:
                subprocess.run([plan["uv"], "sync", "--frozen", "--no-dev", "--python", "3.12"],
                               cwd=root, env=environment, stdout=log, stderr=log, check=True, **process_options)
        status["status"] = "success"
    except Exception as exc:
        status.update(status="error", error=f"更新失败：{exc}；可前往 GitHub 手动下载。")
        if changed:
            try:
                restore_program(root, backup, changed)
                if plan["edition"] != "windows-x64":
                    with (job / "dependencies-restore.log").open("wb") as log:
                        subprocess.run([plan["uv"], "sync", "--frozen", "--no-dev", "--python", "3.12"],
                                       cwd=root, env=environment, stdout=log, stderr=log, check=True, **process_options)
            except Exception as restore_error:
                status["error"] += f" 旧程序恢复失败：{restore_error}；备份位于 {backup}。"
    write_status(status_path, status)
    if parent_exited:
        try:
            with (job / "restart.log").open("ab") as log:
                subprocess.Popen(plan["restart"], cwd=root, env=environment, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, **process_options)
        except OSError as exc:
            status.update(status="error", error=f"程序文件已处理，但重启失败：{exc}。请手动启动程序。")
    write_status(status_path, status)
    return 0 if status["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
