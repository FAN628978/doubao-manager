from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import stat
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile
import ctypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


CHROME_METADATA_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
CHROME_OFFICIAL_BASE = "https://storage.googleapis.com/chrome-for-testing-public/"
CHROME_MIRROR_BASE = "https://cdn.npmmirror.com/binaries/chrome-for-testing/"


class ChromeInstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChromeInstallation:
    executable: Path
    version: str
    platform: str
    source_url: str
    sha256: str
    installed: bool


def chrome_platform(system: str | None = None, machine: str | None = None) -> str:
    system_name = (system or platform.system()).lower()
    architecture = (machine or platform.machine()).lower()
    if system_name == "windows":
        return "win64" if architecture in {"amd64", "x86_64", "arm64", "aarch64"} else "win32"
    if system_name == "darwin":
        return "mac-arm64" if architecture in {"arm64", "aarch64"} else "mac-x64"
    if system_name == "linux" and architecture in {"amd64", "x86_64"}:
        return "linux64"
    raise ChromeInstallError(f"当前操作系统或架构不受 Chrome for Testing 支持：{system_name}/{architecture}")


def _executable_name() -> str:
    system_name = platform.system().lower()
    if system_name == "windows":
        return "chrome.exe"
    if system_name == "darwin":
        return "Google Chrome for Testing"
    return "chrome"


def _ensure_executable(path: Path) -> None:
    if platform.system().lower() == "windows":
        return
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError as exc:
        raise ChromeInstallError(f"Chrome 程序无法设置执行权限：{exc}") from exc


def _read_manifest(project_root: Path) -> dict:
    manifest = project_root / "browser" / "chrome" / "install.json"
    if not manifest.is_file():
        return {}
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def resolve_project_chrome(project_root: Path) -> Path | None:
    """Resolve the legacy portable Chrome first, then the managed CfT install."""
    root = Path(project_root).resolve()
    legacy = root / "browser" / "chrome.exe"
    if legacy.is_file():
        return legacy
    manifest = _read_manifest(root)
    relative = str(manifest.get("executable") or "").strip()
    if relative:
        candidate = (root / relative).resolve()
        managed_root = (root / "browser" / "chrome").resolve()
        if candidate.is_file() and (candidate == managed_root or managed_root in candidate.parents):
            return candidate
    managed_root = root / "browser" / "chrome"
    if managed_root.is_dir():
        candidates = sorted(managed_root.glob(f"*/**/{_executable_name()}"), reverse=True)
        if candidates:
            return candidates[0]
    return None


def extension_launch_args(project_root: Path) -> list[str]:
    extension = Path(project_root).resolve() / "browser" / "extension"
    if not (extension / "manifest.json").is_file():
        return []
    path = str(extension)
    return [f"--disable-extensions-except={path}", f"--load-extension={path}"]


def _read_chrome_preferences(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Invalid Chrome {path.name}")
    return value


def set_doubao_zoom_preferences(profile_root: Path, zoom_percent: int) -> None:
    """Seed the account Chrome profile before its browser process starts."""
    state = _read_chrome_preferences(profile_root / "Local State")
    profile = state.get("profile")
    name = profile.get("last_used") if isinstance(profile, dict) else None
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        name = "Default"
    path = profile_root / name / "Preferences"
    if not path.resolve().is_relative_to(profile_root.resolve()):
        raise ValueError("Chrome Preferences escapes the account profile")
    preferences = _read_chrome_preferences(path)
    levels = preferences
    # Chromium encodes the empty relative path of the default storage partition as "x".
    for key in ("partition", "per_host_zoom_levels", "x"):
        levels = levels.setdefault(key, {})
        if not isinstance(levels, dict):
            raise ValueError(f"Invalid Chrome zoom preference: {key}")

    level = math.log(zoom_percent / 100, 1.2)
    # Chrome records preference timestamps in microseconds since 1601-01-01 UTC.
    last_modified = str(time.time_ns() // 1000 + 11_644_473_600_000_000)
    changed = False
    for host in ("doubao.com", "www.doubao.com"):
        entry = levels.get(host)
        entry = entry if isinstance(entry, dict) else {}
        current = entry.get("zoom_level")
        if type(current) in (int, float) and math.isclose(current, level, abs_tol=1e-9):
            continue
        levels[host] = {**entry, "zoom_level": level, "last_modified": last_modified}
        changed = True
    if not changed:
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".zoom-", dir=path.parent) as temp:
        temporary = Path(temp) / path.name
        temporary.write_text(json.dumps(preferences, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)


def browser_version(executable: Path) -> str:
    if platform.system().lower() == "windows":
        try:
            size = ctypes.windll.version.GetFileVersionInfoSizeW(str(executable), None)
            if not size:
                raise OSError("文件没有版本资源")
            buffer = ctypes.create_string_buffer(size)
            if not ctypes.windll.version.GetFileVersionInfoW(
                str(executable), 0, size, buffer
            ):
                raise OSError("无法读取版本资源")
            value = ctypes.c_void_p()
            length = ctypes.c_uint()
            if not ctypes.windll.version.VerQueryValueW(
                buffer, "\\", ctypes.byref(value), ctypes.byref(length)
            ):
                raise OSError("版本资源缺少固定信息")

            class FixedFileInfo(ctypes.Structure):
                _fields_ = [
                    ("signature", ctypes.c_uint32),
                    ("struct_version", ctypes.c_uint32),
                    ("file_version_ms", ctypes.c_uint32),
                    ("file_version_ls", ctypes.c_uint32),
                    ("product_version_ms", ctypes.c_uint32),
                    ("product_version_ls", ctypes.c_uint32),
                ]

            info = ctypes.cast(value, ctypes.POINTER(FixedFileInfo)).contents
            parts = (
                info.product_version_ms >> 16,
                info.product_version_ms & 0xFFFF,
                info.product_version_ls >> 16,
                info.product_version_ls & 0xFFFF,
            )
            if any(parts):
                return ".".join(str(part) for part in parts)
        except (AttributeError, OSError, ValueError):
            pass
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            check=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ChromeInstallError(f"无法检测项目 Chrome 版本：{exc}") from exc
    output = (completed.stdout or completed.stderr or "").strip()
    version = next((part for part in output.split() if part[:1].isdigit()), "")
    if not version:
        raise ChromeInstallError(f"项目 Chrome 返回了无法识别的版本信息：{output[:200]}")
    return version


def _read_json(url: str, opener: Callable = urllib.request.urlopen) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "doubao-manager-chrome-installer/1"})
    try:
        with opener(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise ChromeInstallError(f"无法获取 Chrome for Testing 版本信息：{exc}") from exc


def latest_stable_download(metadata: dict, target_platform: str) -> tuple[str, str]:
    stable = (metadata.get("channels") or {}).get("Stable") or {}
    version = str(stable.get("version") or "").strip()
    downloads = (stable.get("downloads") or {}).get("chrome") or []
    url = next(
        (str(item.get("url") or "") for item in downloads if item.get("platform") == target_platform),
        "",
    )
    if not version or not url:
        raise ChromeInstallError(f"稳定版元数据中没有 {target_platform} 的 Chrome 下载地址")
    return version, url


def _download_progress(downloaded: int, expected: int) -> str:
    size = f"{downloaded / 1_000_000:.1f} MB"
    if expected:
        return (f"Chrome 下载进度 {downloaded * 100 // expected}%  "
                f"{size} / {expected / 1_000_000:.1f} MB")
    return f"Chrome 已下载 {size}"


def _download(url: str, destination: Path, opener: Callable, progress: Callable[[str], None]) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "doubao-manager-chrome-installer/1"})
    digest = hashlib.sha256()
    downloaded = 0
    try:
        with opener(request, timeout=120) as response, destination.open("wb") as output:
            expected = int(response.headers.get("Content-Length") or 0)
            progress(_download_progress(downloaded, expected))
            last_report = time.monotonic()
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_report >= 1 and (not expected or downloaded < expected):
                    progress(_download_progress(downloaded, expected))
                    last_report = now
    except Exception as exc:
        raise ChromeInstallError(f"下载项目 Chrome 失败：{exc}") from exc
    if downloaded == 0:
        raise ChromeInstallError("下载项目 Chrome 失败：服务器返回了空文件")
    if expected and downloaded != expected:
        raise ChromeInstallError(f"项目 Chrome 下载不完整：应为 {expected} 字节，实际 {downloaded} 字节")
    progress(_download_progress(downloaded, expected))
    return digest.hexdigest()


def _safe_extract(archive: Path, destination: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as package:
            corrupt = package.testzip()
            if corrupt:
                raise ChromeInstallError(f"项目 Chrome 压缩包校验失败：{corrupt}")
            destination_root = destination.resolve()
            directory_modes: list[tuple[Path, int]] = []
            for member in package.infolist():
                target = (destination / member.filename).resolve()
                if target != destination_root and destination_root not in target.parents:
                    raise ChromeInstallError("项目 Chrome 压缩包包含不安全路径，已停止安装")
                mode = (member.external_attr >> 16) & 0xFFFF
                is_directory = member.is_dir() or member.filename.endswith(("/", "\\"))
                if is_directory:
                    target.mkdir(parents=True, exist_ok=True)
                    if mode:
                        directory_modes.append((target, mode & 0o7777))
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(target):
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                is_symlink = platform.system().lower() != "windows" and stat.S_ISLNK(mode)
                if is_symlink:
                    link_target = os.fsdecode(package.read(member))
                    if os.path.isabs(link_target):
                        raise ChromeInstallError("项目 Chrome 压缩包包含不安全符号链接")
                    resolved_link = (target.parent / link_target).resolve()
                    if resolved_link != destination_root and destination_root not in resolved_link.parents:
                        raise ChromeInstallError("项目 Chrome 压缩包包含不安全符号链接")
                    os.symlink(link_target, target)
                    continue

                with package.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                if mode:
                    target.chmod(mode & 0o7777)
            for directory, mode in sorted(directory_modes, key=lambda item: len(item[0].parts), reverse=True):
                directory.chmod(mode)
    except ChromeInstallError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise ChromeInstallError(f"无法解压项目 Chrome：{exc}") from exc


def install_project_chrome(
    project_root: Path,
    *,
    force: bool = False,
    metadata_url: str = CHROME_METADATA_URL,
    opener: Callable = urllib.request.urlopen,
    version_probe: Callable[[Path], str] = browser_version,
    progress: Callable[[str], None] = lambda _message: None,
) -> ChromeInstallation:
    root = Path(project_root).resolve()
    target_platform = chrome_platform()
    progress("正在查询 Chrome 稳定版…")
    metadata = _read_json(metadata_url, opener)
    version, official_url = latest_stable_download(metadata, target_platform)
    current = resolve_project_chrome(root)
    if current is not None and not force:
        try:
            current_version = version_probe(current)
        except ChromeInstallError:
            current_version = ""
        if current_version == version or current == root / "browser" / "chrome.exe":
            manifest = _read_manifest(root)
            return ChromeInstallation(
                current,
                current_version or str(manifest.get("version") or "legacy"),
                str(manifest.get("platform") or target_platform),
                str(manifest.get("source_url") or "legacy"),
                str(manifest.get("sha256") or ""),
                False,
            )

    chrome_root = root / "browser" / "chrome"
    chrome_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".install-", dir=chrome_root))
    archive = work / "chrome.zip"
    sources = [official_url]
    if official_url.startswith(CHROME_OFFICIAL_BASE):
        sources.insert(0, CHROME_MIRROR_BASE + official_url.removeprefix(CHROME_OFFICIAL_BASE))
    try:
        for index, download_url in enumerate(sources):
            mirror = download_url != official_url
            source = "国内镜像 npmmirror" if mirror else "版本清单中的下载源"
            progress(f"正在从{source}下载 Chrome {version}…")
            extracted = work / f"unpacked-{index}"
            extracted.mkdir()
            try:
                sha256 = _download(download_url, archive, opener, progress)
                progress("下载完成，正在校验并解压 Chrome…")
                _safe_extract(archive, extracted)
                executable = next(extracted.glob(f"**/{_executable_name()}"), None)
                if executable is None or not executable.is_file():
                    raise ChromeInstallError("项目 Chrome 压缩包中缺少浏览器程序")
                _ensure_executable(executable)
                detected_version = version_probe(executable)
                if detected_version != version:
                    raise ChromeInstallError(
                        f"项目 Chrome 版本校验失败：期望 {version}，实际 {detected_version}"
                    )
            except ChromeInstallError as exc:
                if not mirror:
                    raise
                progress(f"国内镜像安装失败（{exc}），正在切换到同版本的 Google 官方源…")
                continue
            break
        version_dir = chrome_root / version
        if not version_dir.exists():
            os.replace(extracted, version_dir)
        installed_executable = next(version_dir.glob(f"**/{_executable_name()}"), None)
        if installed_executable is None:
            raise ChromeInstallError("项目 Chrome 安装完成后无法定位浏览器程序")
        relative = installed_executable.relative_to(root)
        manifest = {
            "version": version,
            "platform": target_platform,
            "source_url": download_url,
            "sha256": sha256,
            "executable": relative.as_posix(),
        }
        (chrome_root / "install.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return ChromeInstallation(
            installed_executable, version, target_platform, download_url, sha256, True
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
