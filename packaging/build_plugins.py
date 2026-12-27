#!/usr/bin/env python3
"""从仓库单一源构建两套插件产物，不改动仓库内容。

产物：
  dist/agent-plugins/                 Agent Plugins 1.1 插件目录
  dist/claude-marketplace/            Claude Code 市场目录（含插件本体）
  dist/anti-cheating-assistant-*.zip  两套产物对应的压缩包

用法：
  python3 packaging/build_plugins.py            # 只构建
  python3 packaging/build_plugins.py --check    # 构建并做 Agent Plugins schema 校验
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
META_PATH = ROOT / "packaging" / "plugin-meta.json"
DIST = ROOT / "dist"

AP_PLUGIN_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
AP_MCP_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json"
CLAUDE_MARKETPLACE_NAME = "jshdcn-plugins"

# 随 skill 一起打进插件包的内容（相对仓库根）
SKILL_ITEMS = ("SKILL.md", "references", "scripts")
COPY_IGNORE = ("__pycache__", ".DS_Store", "*.pyc")


def fail(msg: str) -> "NoReturn":
    raise SystemExit(f"[build-plugins] {msg}")


def load_meta() -> dict:
    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    for key in ("name", "displayName", "version", "description", "author", "homepage", "repository", "license", "keywords", "mcpServers"):
        if key not in meta:
            fail(f"plugin-meta.json 缺少字段 {key}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", meta["version"]):
        fail(f"version 不是 X.Y.Z 形式: {meta['version']}")
    return meta


def read_skill_frontmatter() -> dict:
    text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        fail("SKILL.md 缺少 YAML frontmatter")
    out = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip().strip("'\"")
    if not out.get("name") or not out.get("description"):
        fail("SKILL.md frontmatter 需要 name 与 description")
    return out


def resolve_version(meta: dict) -> str:
    """版本只有一个来源：plugin-meta.json；tag 构建时必须与 tag 一致。"""
    version = meta["version"]
    ref = os.environ.get("GITHUB_REF", "")
    if ref.startswith("refs/tags/"):
        tag = ref[len("refs/tags/") :]
        if not tag.startswith("v") or tag[1:] != version:
            fail(f"git tag {tag} 与 plugin-meta.json 的 version {version} 不一致")
    return version


def copy_skill(dest_skill_dir: Path) -> None:
    dest_skill_dir.mkdir(parents=True, exist_ok=True)
    for item in SKILL_ITEMS:
        src = ROOT / item
        dst = dest_skill_dir / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*COPY_IGNORE))
        else:
            shutil.copy2(src, dst)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def display_fields(meta: dict, version: str) -> dict:
    fields = {
        "name": meta["name"],
        "displayName": meta["displayName"],
        "version": version,
        "description": meta["description"],
        "author": meta["author"],
        "homepage": meta["homepage"],
        "repository": meta["repository"],
        "license": meta["license"],
        "keywords": meta["keywords"],
    }
    if meta.get("privacyPolicyUrl"):
        fields["privacyPolicyUrl"] = meta["privacyPolicyUrl"]
    return fields


def build_agent_plugins(meta: dict, version: str, skill_name: str) -> Path:
    out = DIST / "agent-plugins"
    if out.exists():
        shutil.rmtree(out)
    plugin = {"$schema": AP_PLUGIN_SCHEMA_URL, **display_fields(meta, version)}
    write_json(out / "plugin.json", plugin)
    write_json(out / "mcp.json", {"$schema": AP_MCP_SCHEMA_URL, "mcpServers": meta["mcpServers"]})
    copy_skill(out / "skills" / skill_name)
    (out / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "assets" / "icon.png", out / "assets" / "icon.png")
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    return out


def build_claude_marketplace(meta: dict, version: str, skill_name: str) -> Path:
    out = DIST / "claude-marketplace"
    if out.exists():
        shutil.rmtree(out)
    plugin_dir = out / "plugins" / meta["name"]

    # 插件清单：name 之外都是展示字段
    write_json(plugin_dir / ".claude-plugin" / "plugin.json", display_fields(meta, version))
    # Claude 的 .mcp.json 与 Agent Plugins 的 mcpServers 同构，streamable-http 是 http 的合法别名
    write_json(plugin_dir / ".mcp.json", {"mcpServers": meta["mcpServers"]})
    copy_skill(plugin_dir / "skills" / skill_name)
    (plugin_dir / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "assets" / "icon.png", plugin_dir / "assets" / "icon.png")
    shutil.copy2(ROOT / "LICENSE", plugin_dir / "LICENSE")

    # 市场清单：相对路径 source 指向同一市场内的插件目录
    write_json(
        out / ".claude-plugin" / "marketplace.json",
        {
            "name": CLAUDE_MARKETPLACE_NAME,
            "description": "韩冬 / 北京挹江科技插件市场",
            "owner": {"name": meta["author"]["name"], "url": meta["author"]["url"]},
            "plugins": [
                {
                    "name": meta["name"],
                    "displayName": meta["displayName"],
                    "source": f"./plugins/{meta['name']}",
                    "description": meta["description"],
                    "author": meta["author"],
                    "homepage": meta["homepage"],
                    "repository": meta["repository"],
                    "license": meta["license"],
                    "keywords": meta["keywords"],
                }
            ],
        },
    )
    return out


def zip_dir(src: Path, dest: Path) -> None:
    if dest.exists():
        dest.unlink()
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(src).as_posix())


def check_agent_plugins(out: Path, meta: dict, skill_name: str) -> None:
    """Agent Plugins 1.1 schema 校验 + 关键结构断言。"""
    try:
        import jsonschema
    except ImportError:
        fail("--check 需要 jsonschema：python3 -m pip install jsonschema")

    def fetch(url: str) -> dict:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    jsonschema.validate(json.loads((out / "plugin.json").read_text(encoding="utf-8")), fetch(AP_PLUGIN_SCHEMA_URL))
    jsonschema.validate(json.loads((out / "mcp.json").read_text(encoding="utf-8")), fetch(AP_MCP_SCHEMA_URL))

    expected = [
        out / "plugin.json",
        out / "mcp.json",
        out / "assets" / "icon.png",
        out / "LICENSE",
        out / "skills" / skill_name / "SKILL.md",
    ]
    for p in expected:
        if not p.is_file():
            fail(f"Agent Plugins 产物缺少 {p.relative_to(out)}")
    if json.loads((out / "plugin.json").read_text(encoding="utf-8"))["name"] != meta["name"]:
        fail("plugin.json name 与 meta 不一致")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="构建后做 Agent Plugins schema 校验（需 jsonschema）")
    args = ap.parse_args()

    meta = load_meta()
    skill = read_skill_frontmatter()
    if skill["name"] != meta["name"]:
        fail(f"SKILL.md name={skill['name']} 与 plugin-meta.json name={meta['name']} 不一致")
    if not (ROOT / "assets" / "icon.png").is_file():
        fail("缺少 assets/icon.png")

    version = resolve_version(meta)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    ap_dir = build_agent_plugins(meta, version, skill["name"])
    cl_dir = build_claude_marketplace(meta, version, skill["name"])

    suffix = f"-{version}"
    zip_dir(ap_dir, DIST / f"{meta['name']}-agent-plugins{suffix}.zip")
    zip_dir(cl_dir, DIST / f"{meta['name']}-claude-marketplace{suffix}.zip")

    if args.check:
        check_agent_plugins(ap_dir, meta, skill["name"])

    print(f"[build-plugins] 版本 {version}")
    for p in sorted(DIST.glob("*.zip")):
        print(f"[build-plugins] {p.relative_to(ROOT)} ({p.stat().st_size} bytes)")


if __name__ == "__main__":
    main()