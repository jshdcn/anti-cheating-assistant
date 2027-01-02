#!/usr/bin/env python3
"""按目标平台的 runtime.lock.<arch>-cp<py>.json 下载并解包插件Python运行时依赖。

锁文件记录目标平台（arch/python/abi）的wheel文件名、sha256和体积；本脚本按锁里
的文件名反推 name==version 约束钉住整棵依赖树，下载后严格比对“锁定集合 = 实下
集合”，再逐项校验sha256与体积并解包到 site-packages/，许可证归集到 licenses/。

不带任何运行时锁文件的插件视为通用插件，不会生成 site-packages/。某插件有其他
平台的锁但缺当前目标的锁时直接失败，绝不产出“空依赖”的运行时插件包。
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from runtime_target import (
    abi_args,
    find_lock_files,
    host_arch,
    host_py_version,
    load_lock,
    lock_name,
    pip_platform,
    py_tag,
    target_id,
)

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"


def fail(msg: str) -> "NoReturn":
    raise SystemExit(f"[vendor-runtime] {msg}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def lock_constraints(expected: dict) -> list:
    """把锁定wheel的文件名还原成 name==version 约束，钉住整棵依赖树。

    只钉根包时，传递依赖会被解析到 PyPI 当天的最新版本：上游一发新版
    （pycparser 3.12→3.13、regex 2026.12.32→2027.1.1），锁文件整体失效。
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


def vendor_plugin(plugin_dir: Path, arch: str | None = None, py_version: str | None = None) -> bool:
    """为指定目标解包依赖，返回是否产出了 site-packages/（通用插件返回 False）。"""
    arch = arch or host_arch()
    py_version = py_version or host_py_version()

    site_packages = plugin_dir / "site-packages"
    licenses = plugin_dir / "licenses"
    # 先清空，防止上一轮构建的目录残留进本目标的产物
    shutil.rmtree(site_packages, ignore_errors=True)
    shutil.rmtree(licenses, ignore_errors=True)

    if not find_lock_files(plugin_dir):
        return False

    lock = load_lock(plugin_dir, arch, py_version)
    if not lock:
        fail(
            f"{plugin_dir.name} 缺少目标锁文件 {lock_name(arch, py_version)}，"
            f"不能为 {arch}/{py_version} 构建运行时包；"
            f"如需支持该平台请先运行 packaging/lock_runtime.py"
        )

    plat = lock.get("platform") or {}
    expected_plat = {
        "os": "linux",
        "arch": arch,
        "python": py_version,
        "abi": py_tag(py_version),
    }
    for key, want in expected_plat.items():
        got = plat.get(key)
        if got != want:
            fail(f"{plugin_dir.name} 锁文件 platform.{key}={got!r}，与目标期望 {want!r} 不符")

    upstream = lock.get("upstream") or {}
    package = upstream.get("package")
    version = upstream.get("version")
    if not package or not version:
        fail(f"{plugin_dir.name} {lock_name(arch, py_version)} 缺少 upstream.package/version")

    expected = {item["filename"]: item for item in lock.get("wheels", [])}
    if not expected:
        fail(f"{plugin_dir.name} {lock_name(arch, py_version)} 缺少wheels清单")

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
            "--implementation",
            "cp",
            "--python-version",
            py_version,
            "--platform",
            pip_platform(arch),
            *abi_args(py_version),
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
        if missing or extra:
            fail(f"{plugin_dir.name} wheel集合与锁不一致：缺少 {missing}，多出 {extra}")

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

    print(f"[vendor-runtime] {plugin_dir.name} {target_id(arch, py_version)}: {len(expected)} wheels")
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arch", default=host_arch(), help="目标架构（默认当前机器架构）")
    ap.add_argument("--python", dest="py_version", default=host_py_version(),
                    help="目标Python版本 X.Y（默认当前解释器版本）")
    args = ap.parse_args()
    if args.arch not in ("x86_64", "aarch64"):
        fail(f"不支持的架构：{args.arch}")
    for plugin_dir in sorted(PLUGINS_DIR.iterdir()):
        if plugin_dir.is_dir():
            vendor_plugin(plugin_dir, args.arch, args.py_version)


if __name__ == "__main__":
    main()
