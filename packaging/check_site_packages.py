#!/usr/bin/env python3
"""逐个真实加载插件 site-packages 里的二进制扩展，验证平台与Python ABI匹配。

用法：
  python3 packaging/check_site_packages.py dist/agent-plugins
  python3 packaging/check_site_packages.py /opt/nopass-agent/plugins
"""
from __future__ import annotations

import ctypes
import importlib
import importlib.machinery
import os
import sys
from pathlib import Path


def _ext_items(site_dir: Path) -> list[tuple[str | None, str]]:
    """返回 [(模块全名或None, .so绝对路径)]：每个 .so 都占一项，绝不因同名覆盖漏检。"""
    items = []
    for dirpath, _dirs, files in os.walk(site_dir):
        if "__pycache__" in dirpath:
            continue
        for fname in sorted(files):
            if not fname.endswith(".so"):
                continue
            full = os.path.join(dirpath, fname)
            stem = fname.split(".")[0]
            if not stem.isidentifier():
                items.append((None, full))
                continue
            rel_dir = os.path.relpath(dirpath, site_dir)
            parts = [] if rel_dir == "." else rel_dir.split(os.sep)
            items.append((".".join(parts + [stem]), full))
    return sorted(items, key=lambda x: x[1])


def check_plugin_dir(plugin_path: str) -> int:
    """检查单个插件目录，返回实际加载的 .so 数量；失败抛 AssertionError。"""
    pname = os.path.basename(plugin_path.rstrip(os.sep))
    sp = os.path.join(plugin_path, "site-packages")
    if not os.path.isdir(sp):
        print(f"无二进制依赖目录，跳过依赖导入自检: {pname}")
        return 0
    items = _ext_items(sp)
    if not items:
        print(f"site-packages 内无二进制扩展，跳过导入自检: {pname}")
        return 0

    ext_suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    saved_modules = dict(sys.modules)
    top_names = {mod.split(".")[0] for mod, _so in items if mod}
    try:
        sys.path.insert(0, sp)
        for key in list(sys.modules):
            if key.split(".")[0] in top_names:
                del sys.modules[key]
        importlib.invalidate_caches()
        for mod, so_file in items:
            fname = os.path.basename(so_file)
            if mod is None:
                try:
                    ctypes.CDLL(so_file)
                except OSError as exc:
                    raise AssertionError(
                        f"插件共享库加载失败 plugin={pname} so={fname}: {exc}") from exc
                continue
            stem = mod.rsplit(".", 1)[-1]
            suffix_part = fname[len(stem):]
            if suffix_part not in ext_suffixes:
                raise AssertionError(
                    f"插件扩展 ABI/平台后缀不匹配 plugin={pname} "
                    f"so={fname} 当前解释器支持 {list(ext_suffixes)}")
            try:
                imported = importlib.import_module(mod)
            except Exception as exc:
                raise AssertionError(
                    f"插件依赖导入失败 plugin={pname} module={mod} "
                    f"so={fname}: {exc!r}") from exc
            got_file = os.path.realpath(getattr(imported, "__file__", "") or "")
            if got_file != os.path.realpath(so_file):
                raise AssertionError(
                    f"插件扩展未从包内加载 plugin={pname} module={mod} "
                    f"期望={so_file} 实际={got_file}")
    finally:
        if sp in sys.path:
            sys.path.remove(sp)
        sys.modules.clear()
        sys.modules.update(saved_modules)
        importlib.invalidate_caches()

    print(f"插件二进制依赖导入自检通过: {pname} ({len(items)} 个 .so)")
    return len(items)


def check_plugins_root(root: Path) -> int:
    if not root.is_dir():
        raise SystemExit(f"[check-site-packages] 目录不存在：{root}")
    total = 0
    for entry in sorted(root.iterdir()):
        if entry.is_dir():
            total += check_plugin_dir(str(entry))
    print(f"[check-site-packages] 共加载 {total} 个二进制扩展文件")
    return total


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法: check_site_packages.py <plugins根目录>")
    check_plugins_root(Path(sys.argv[1]))
