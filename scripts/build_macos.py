from __future__ import annotations

import argparse
import hashlib
import json
import plistlib
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PYTHON_RELEASE = "20261124"
PYTHON_VERSION = "3.12.16"
CHROME_VERSION = "158.0.8127.88"
MACOS_MINIMUM = "13.5"  # Minimum for Playwright's bundled Node executable.
TARGETS = {
    "arm64": (
        "aarch64",
        "9d6d9d0d85feda3f9cb4eb3e048f0fed21ed280feda087927eaa4fbc7124826f",
        "6caf16b007aafaf6d4a4db252262be8ebbf0d91a2af005257e388996dbe463d6",
    ),
    "x64": (
        "x86_64",
        "6d7ef4efa1adf65f312e6e865040ce03ef8a4bd7e1b45415193295c9ffc0dbdd",
        "4529a2bdbea10cf69f79b8b0ff43a5a23e8dc8b033da85cbe873afb81855579a",
    ),
}
CHROME_EXECUTABLE = "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
CURL = ["curl", "--fail", "--location", "--silent", "--show-error", "--retry", "2", "--connect-timeout", "20"]
APP_LAUNCHER = """#!/bin/sh
set -eu
resources=$(CDPATH= cd "$(dirname "$0")/../Resources" && pwd -P)
exec /usr/bin/open -a Terminal "$resources/Start Doubao.command"
"""
TERMINAL_LAUNCHER = """#!/bin/sh
set -eu
resources=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
export DOUBAO_MAC_DATA_HOME="${DOUBAO_MAC_DATA_HOME:-$HOME/Library/Application Support/Doubao Account Desk}"
export PYTHONPATH="$resources/dependencies"
unset PYTHONHOME
exec "$resources/python/bin/python3.12" -B -s "$resources/project/portable_main.py"
"""
README = """豆包管理台 macOS 便携版

1. 在 Mac 上解压 ZIP，将 Doubao Account Desk.app 拖到「应用程序」。
2. 双击应用。终端会启动本地服务，默认浏览器会打开 http://127.0.0.1:8765。
3. 使用期间保持终端窗口打开。按 Control+C 停止本地服务。
4. 数据保存在 ~/Library/Application Support/Doubao Account Desk/data，替换应用即可升级。

应用内置 Python、项目专用 Chrome 和浏览器扩展。
此版本未经 Developer ID 签名和 Apple 公证。如果系统阻止打开，请在确认压缩包来源后，
前往「系统设置 → 隐私与安全性」，对该应用选择「仍要打开」。
"""


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url: str, destination: Path, digest: str) -> Path:
    if destination.is_file() and sha256(destination) == digest:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        subprocess.run([*CURL, "--output", str(staging), url], check=True)
        if sha256(staging) != digest:
            raise ValueError(f"Download checksum mismatch: {url}")
        staging.replace(destination)
        return destination
    finally:
        staging.unlink(missing_ok=True)


def zip_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = mode << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def write_file(package: zipfile.ZipFile, source: Path, name: str, mode: int = 0o644) -> None:
    with source.open("rb") as contents, package.open(zip_info(name, stat.S_IFREG | mode), "w") as output:
        shutil.copyfileobj(contents, output)


def write_tree(package: zipfile.ZipFile, source: Path, prefix: str, exclude: tuple[str, ...] = ()) -> None:
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if not path.is_file() or relative.parts[0] in exclude:
            continue
        if "__pycache__" in relative.parts or path.name in {".DS_Store", ".lock"}:
            continue
        mode = 0o755 if relative.as_posix() == "playwright/driver/node" else 0o644
        write_file(package, path, f"{prefix}/{relative.as_posix()}", mode)


def write_python(package: zipfile.ZipFile, archive: Path, prefix: str) -> None:
    with tarfile.open(archive, "r:gz") as runtime:
        for member in runtime:
            mode = member.mode
            name = f"{prefix}/{member.name}"
            if member.isdir():
                package.writestr(zip_info(f"{name}/", stat.S_IFDIR | mode), b"")
            elif member.issym():
                package.writestr(zip_info(name, stat.S_IFLNK | mode), member.linkname.encode())
            elif member.isfile() or member.islnk():
                with runtime.extractfile(member) as contents, package.open(zip_info(name, stat.S_IFREG | mode), "w") as output:
                    shutil.copyfileobj(contents, output)


def write_chrome(package: zipfile.ZipFile, archive: Path, project: str, target: str, url: str, digest: str) -> None:
    chrome_dir = f"browser/chrome/{CHROME_VERSION}"
    executable = f"{chrome_dir}/chrome-{target}/{CHROME_EXECUTABLE}"
    with zipfile.ZipFile(archive) as chrome:
        chrome.getinfo(f"chrome-{target}/{CHROME_EXECUTABLE}")
        for member in chrome.infolist():
            name = f"{project}/{chrome_dir}/{member.filename}"
            with chrome.open(member) as contents, package.open(zip_info(name, member.external_attr >> 16), "w") as output:
                shutil.copyfileobj(contents, output)
    manifest = {"version": CHROME_VERSION, "platform": target, "source_url": url, "sha256": digest, "executable": executable}
    package.writestr(f"{project}/browser/chrome/install.json", json.dumps(manifest, indent=2) + "\n")


def build(arch: str, cache: Path, dist: Path) -> Path:
    machine, python_digest, chrome_digest = TARGETS[arch]
    target = f"mac-{arch}"
    python_name = f"cpython-{PYTHON_VERSION}+{PYTHON_RELEASE}-{machine}-apple-darwin-install_only_stripped.tar.gz"
    python_url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{PYTHON_RELEASE}/{python_name}"
    python_archive = download(python_url, cache / python_name, python_digest)
    chrome_url = f"https://storage.googleapis.com/chrome-for-testing-public/{CHROME_VERSION}/{target}/chrome-{target}.zip"
    chrome_archive = download(chrome_url, cache / f"chrome-{CHROME_VERSION}-{target}.zip", chrome_digest)

    name = f"Doubao-Account-Desk-macOS-{arch}"
    contents = f"{name}/Doubao Account Desk.app/Contents"
    resources = f"{contents}/Resources"
    project = f"{resources}/project"
    destination = dist / f"{name}.zip"

    with tempfile.TemporaryDirectory(prefix=f"deps-{arch}-", dir=cache) as dependencies:
        subprocess.run([
            "uv", "pip", "install", "--python", "3.12", "--python-platform", f"{machine}-apple-darwin",
            "--only-binary", ":all:", "--target", dependencies, "-r", str(ROOT / "requirements.txt"),
        ], check=True)
        with tempfile.NamedTemporaryFile(dir=dist, suffix=".zip", delete=False) as temp:
            staging = Path(temp.name)
        try:
            with zipfile.ZipFile(staging, "w", compression=zipfile.ZIP_DEFLATED) as package:
                write_chrome(package, chrome_archive, project, target, chrome_url, chrome_digest)
                info = {
                    "CFBundleDevelopmentRegion": "zh_CN",
                    "CFBundleExecutable": "Doubao Account Desk",
                    "CFBundleIdentifier": "com.doubao-account-desk.local",
                    "CFBundleName": "Doubao Account Desk",
                    "CFBundlePackageType": "APPL",
                    "CFBundleShortVersionString": "0.3.0",
                    "CFBundleVersion": "0.3.0",
                    "LSMinimumSystemVersion": MACOS_MINIMUM,
                }
                package.writestr(f"{contents}/Info.plist", plistlib.dumps(info))
                package.writestr(zip_info(f"{contents}/MacOS/Doubao Account Desk", stat.S_IFREG | 0o755), APP_LAUNCHER)
                package.writestr(zip_info(f"{resources}/Start Doubao.command", stat.S_IFREG | 0o755), TERMINAL_LAUNCHER)
                write_python(package, python_archive, resources)
                write_tree(package, Path(dependencies), f"{resources}/dependencies", exclude=("bin", "include"))
                write_file(package, ROOT / "portable_main.py", f"{project}/portable_main.py")
                write_file(package, ROOT / "settings.defaults.json", f"{project}/settings.defaults.json")
                write_tree(package, ROOT / "src", f"{project}/src")
                write_tree(package, ROOT / "browser" / "extension", f"{project}/browser/extension")
                package.writestr(f"{name}/使用说明.txt", f"{README}\n系统要求：macOS {MACOS_MINIMUM} 或更新版本。\n")
            staging.replace(destination)
        finally:
            staging.unlink(missing_ok=True)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description="Build self-contained macOS ZIPs from the current working tree.")
    parser.add_argument("--arch", choices=("all", *TARGETS), default="all")
    args = parser.parse_args()
    cache = ROOT / ".tmp" / "macos-build"
    dist = ROOT / "dist"
    cache.mkdir(parents=True, exist_ok=True)
    dist.mkdir(exist_ok=True)
    for arch in TARGETS if args.arch == "all" else (args.arch,):
        print(build(arch, cache, dist), flush=True)


if __name__ == "__main__":
    main()
