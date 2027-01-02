#!/usr/bin/env python3
"""生成/更新按目标平台拆分的运行时锁文件 runtime.lock.<arch>-cp<py>.json。

可在任意架构的开发机上跨平台生成（pip download --platform --python-version
只下载对应wheel，不在本机执行其二进制代码）；真正解包构建用 vendor_runtime.py。

用法（建议在已升级 pip 的虚拟环境里运行）：
  python3 packaging/lock_runtime.py                         # 全部默认目标
  python3 packaging/lock_runtime.py --targets x86_64-cp314 aarch64-cp314
  python3 packaging/lock_runtime.py --plugin mcp-server-fetch --targets aarch64-cp314
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from runtime_target import (
    host_target,
    abi_args,
    find_lock_files,
    lock_name,
    parse_target_id,
    pip_platform,
    py_tag,
)

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"


def fail(msg: str) -> "NoReturn":
    raise SystemExit(f"[lock-runtime] {msg}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def existing_upstream(plugin_dir: Path) -> dict:
    for p in find_lock_files(plugin_dir):
        try:
            lock = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as exc:
            fail(f"{p.name} 不是合法JSON：{exc}")
        upstream = lock.get("upstream") or {}
        if upstream.get("package") and upstream.get("version"):
            return dict(upstream)
    return {}


def generate_lock(plugin_dir: Path, target: str, upstream: dict) -> Path:
    arch, py_version = parse_target_id(target)
    package = upstream.get("package")
    version = upstream.get("version")
    if not package or not version:
        fail(f"{plugin_dir.name} 缺少 upstream.package/version，请先提供或指定 --package/--version")

    with tempfile.TemporaryDirectory(prefix="nopass-lock-") as tmp:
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
            "-d",
            tmp,
            f"{package}=={version}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            fail(f"{plugin_dir.name} {target} 依赖解析失败：\n{proc.stderr[-1500:]}")

        wheels = []
        for wheel in sorted(Path(tmp).glob("*.whl"), key=lambda p: p.name):
            wheels.append({
                "filename": wheel.name,
                "sha256": sha256_file(wheel),
                "size": wheel.stat().st_size,
            })
        if not wheels:
            fail(f"{plugin_dir.name} {target} 未下载到任何wheel")

    dest = plugin_dir / lock_name(arch, py_version)
    lock = {
        "platform": {
            "os": "linux",
            "arch": arch,
            "python": py_version,
            "abi": py_tag(py_version),
        },
        "upstream": upstream,
        "wheels": wheels,
    }
    dest.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[lock-runtime] 写出 {dest.relative_to(ROOT)}（{len(wheels)} 个wheel）")
    return dest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--targets", nargs="+", default=[host_target()],
                    help="目标列表，默认当前主机实测目标（如 aarch64-cp314）；"
                         "要加别的平台再显式指定")
    ap.add_argument("--plugin", action="append", default=None, help="只处理指定插件（可重复）")
    ap.add_argument("--package", default=None, help="覆盖/首次指定上游包名")
    ap.add_argument("--version", default=None, help="覆盖/首次指定上游版本")
    args = ap.parse_args()

    for target in args.targets:
        parse_target_id(target)  # 提前校验格式

    for plugin_dir in sorted(PLUGINS_DIR.iterdir()):
        if not plugin_dir.is_dir():
            continue
        if args.plugin and plugin_dir.name not in args.plugin:
            continue
        upstream = existing_upstream(plugin_dir)
        if args.package:
            upstream["package"] = args.package
        if args.version:
            upstream["version"] = args.version
        if not upstream.get("package") and not args.plugin:
            # 未配置运行时依赖的插件（如纯远程MCP插件）跳过
            continue
        for target in args.targets:
            generate_lock(plugin_dir, target, upstream)


if __name__ == "__main__":
    main()
