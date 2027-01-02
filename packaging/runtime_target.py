#!/usr/bin/env python3
"""运行时目标的命名与锁文件定位：arch + Python 版本（如 x86_64-cp314）。

带原生Python扩展的运行时依赖按架构和Python ABI绑定，因此每个目标平台使用
独立锁文件 plugins/<name>/runtime.lock.<arch>-cp<py>.json；完全没有Python
运行时锁的插件视为通用插件（arch/python 均为 any），同一份zip适用于所有平台。
"""
from __future__ import annotations

import json
import platform
import re
import sys
from pathlib import Path

PLATFORM_TO_PIP = {
    "x86_64": "manylinux2014_x86_64",
    "aarch64": "manylinux2014_aarch64",
}

# 目标平台不在仓库里声明：由构建主机实测（platform.machine() + 解释器版本），
# 仓库里实际存在哪些 runtime.lock.<arch>-cp<py>.json 就是当前支持的目标集合。

LOCK_NAME_RE = re.compile(r"^runtime\.lock\.([a-z0-9_]+)-(cp\d+)\.json$")
TARGET_ID_RE = re.compile(r"^([a-z0-9_]+)-(cp\d+)$")


def py_tag(py_version: str) -> str:
    return "cp" + str(py_version).strip().replace(".", "")


def py_version_from_tag(tag: str) -> str:
    m = re.fullmatch(r"cp(\d)(\d{1,2})", str(tag))
    if not m:
        raise ValueError(f"无法解析Python ABI标签：{tag!r}")
    return f"{m.group(1)}.{m.group(2)}"


def target_id(arch: str, py_version: str) -> str:
    return f"{arch}-{py_tag(py_version)}"


def parse_target_id(value: str) -> tuple[str, str]:
    m = TARGET_ID_RE.fullmatch(str(value).strip())
    if not m:
        raise ValueError(f"目标格式应为 <arch>-cp<py>（如 x86_64-cp314）：{value!r}")
    arch, abi = m.group(1), m.group(2)
    if arch not in PLATFORM_TO_PIP:
        raise ValueError(f"不支持的架构 {arch!r}（支持：{sorted(PLATFORM_TO_PIP)}）")
    py_version = py_version_from_tag(abi)
    if py_tag(py_version) != abi:
        raise ValueError(f"非法Python ABI标签：{abi!r}")
    return arch, py_version


def pip_platform(arch: str) -> str:
    if arch not in PLATFORM_TO_PIP:
        raise ValueError(f"不支持的架构：{arch!r}")
    return PLATFORM_TO_PIP[arch]


def lock_name(arch: str, py_version: str) -> str:
    return f"runtime.lock.{arch}-{py_tag(py_version)}.json"


def abi_args(py_version: str) -> list[str]:
    """pip download 的 --abi 参数：目标 ABI + abi3（abi3 wheel 同样可跨版本加载）。"""
    return ["--abi", py_tag(py_version), "--abi", "abi3"]


def host_arch() -> str:
    return platform.machine()


def host_py_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def host_target() -> str:
    """当前构建主机的目标标识，如 aarch64-cp314。"""
    return target_id(host_arch(), host_py_version())


def find_lock_files(plugin_dir: Path) -> list[Path]:
    out = []
    for p in sorted(plugin_dir.glob("runtime.lock.*.json")):
        if LOCK_NAME_RE.match(p.name):
            out.append(p)
    return out


def find_lock_targets(plugin_dir: Path) -> list[tuple[str, str]]:
    targets = []
    for p in find_lock_files(plugin_dir):
        m = LOCK_NAME_RE.match(p.name)
        targets.append((m.group(1), py_version_from_tag(m.group(2))))
    return sorted(targets)


def load_lock(plugin_dir: Path, arch: str, py_version: str) -> dict:
    path = plugin_dir / lock_name(arch, py_version)
    if not path.is_file():
        return {}
    label = f"{plugin_dir.name}/{path.name}"
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"[runtime] {label} 不是合法JSON：{exc}")
    if not isinstance(lock, dict):
        raise SystemExit(f"[runtime] {label} 顶层必须是对象")
    return lock
