#!/usr/bin/env python3
"""按runtime.lock.json下载并解包插件自带Python运行时依赖。

锁文件记录当前构建目标平台的wheel文件名、sha256和体积；本脚本不解析或改写
依赖范围，只负责下载、校验、解包和归集许可证。跨平台/跨Python版本构建前，
需要重新生成对应锁文件，不能直接复用cp312 wheel。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
LOCK_NAME = "runtime.lock.json"
PLATFORM_TO_PIP = {
    "x86_64": "manylinux2014_x86_64",
    "aarch64": "manylinux2014_aarch64",
}


def fail(msg: str) -> "NoReturn":
    raise SystemExit(f"[vendor-runtime] {msg}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_lock(plugin_dir: Path) -> dict:
    lock_path = plugin_dir / LOCK_NAME
    if not lock_path.is_file():
        return {}
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"{lock_path.relative_to(ROOT)} 不是合法JSON：{exc}")
    if not isinstance(lock, dict):
        fail(f"{lock_path.relative_to(ROOT)} 顶层必须是对象")
    return lock


def lock_constraints(expected: dict) -> list:
    """把锁定wheel的文件名还原成 name==version 约束，钉住整棵依赖树。

    只钉根包时，传递依赖会被解析到 PyPI 当天的最新版本：上游一发新版
    （pycparser 3.12→3.13、regex 2026.12.32→2027.1.1），锁文件整体失效。
    这里按锁里的文件名反推约束，让解析结果必须落在锁定的版本上。
    """
    lines = []
    for filename in expected:
        stem = filename[:-4] if filename.endswith(".whl") else filename
        parts = stem.split("-")
        if len(parts) not in (5, 6) or not parts[0] or not parts[1]:
            fail(f"wheel文件名无法解析：{filename}")
        name = parts[0].replace("_", "-")
        lines.append(f"{name}=={parts[1]}")
    return sorted(lines)


def vendor_plugin(plugin_dir: Path) -> None:
    lock = load_lock(plugin_dir)
    if not lock:
        return

    platform = lock.get("platform") or {}
    py_version = platform.get("python")
    arch = platform.get("arch")
    if py_version != f"{sys.version_info.major}.{sys.version_info.minor}":
        fail(f"{plugin_dir.name} 锁文件目标Python={py_version}，当前Python={sys.version_info.major}.{sys.version_info.minor}")
    if arch not in PLATFORM_TO_PIP:
        fail(f"{plugin_dir.name} 暂不支持架构 {arch!r}")

    upstream = lock.get("upstream") or {}
    package = upstream.get("package")
    version = upstream.get("version")
    if not package or not version:
        fail(f"{plugin_dir.name} runtime.lock.json 缺少 upstream.package/version")

    expected = {item["filename"]: item for item in lock.get("wheels", [])}
    if not expected:
        fail(f"{plugin_dir.name} runtime.lock.json 缺少wheels清单")

    site_packages = plugin_dir / "site-packages"
    licenses = plugin_dir / "licenses"
    shutil.rmtree(site_packages, ignore_errors=True)
    shutil.rmtree(licenses, ignore_errors=True)
    site_packages.mkdir(parents=True)
    licenses.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix="nopass-plugin-wheels-") as tmp:
        tmp_dir = Path(tmp)
        constraints = tmp_dir / "constraints.txt"
        constraints.write_text(
            "\n".join(lock_constraints(expected)) + "\n", encoding="utf-8")
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--only-binary=:all:",
            "--python-version",
            py_version,
            "--platform",
            PLATFORM_TO_PIP[arch],
            "-c",
            str(constraints),
            "-d",
            str(tmp_dir),
            f"{package}=={version}",
        ]
        subprocess.run(cmd, check=True)

        wheels = sorted(tmp_dir.glob("*.whl"))
        got = {wheel.name: wheel for wheel in wheels}
        missing = sorted(set(expected) - set(got))
        extra = sorted(set(got) - set(expected))
        if missing:
            fail(f"{plugin_dir.name} 缺少锁定wheel：{missing}")
        if extra:
            fail(f"{plugin_dir.name} 出现未锁定wheel：{extra}")

        for filename, meta in expected.items():
            wheel = got[filename]
            digest = sha256_file(wheel)
            if digest != meta["sha256"]:
                fail(f"{filename} sha256不符：期望 {meta['sha256']}，实际 {digest}")
            if wheel.stat().st_size != meta["size"]:
                fail(f"{filename} 体积不符：期望 {meta['size']}，实际 {wheel.stat().st_size}")
            with zipfile.ZipFile(wheel) as zf:
                zf.extractall(site_packages)

    for dist in site_packages.glob("*.dist-info"):
        for name in dist.rglob("*"):
            if name.is_file() and ("LICENSE" in name.name.upper() or name.name == "METADATA"):
                shutil.copy2(name, licenses / f"{dist.name}__{name.name}")

    print(f"[vendor-runtime] {plugin_dir.name}: {len(expected)} wheels")


def main() -> None:
    for plugin_dir in sorted(PLUGINS_DIR.iterdir()):
        if plugin_dir.is_dir():
            vendor_plugin(plugin_dir)


if __name__ == "__main__":
    main()
