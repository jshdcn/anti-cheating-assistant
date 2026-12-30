#!/usr/bin/env python3
"""从仓库单一源构建全部插件产物，不改动仓库内容。

每个插件位于 plugins/<name>/，源码包含：
  plugin-meta.json   插件元数据与 mcpServers 配置
  SKILL.md           Agent Skill 主文件（frontmatter name 必须等于插件名）
  references/ scripts/ assets/   随 skill 打包的内容
  assets/icon.png    插件图标（512×512）

产物：
  dist/agent-plugins/<name>/                 每个插件的 Agent Plugins 1.1 目录
  dist/claude-marketplace/                   Claude Code 市场目录（含全部插件）
  dist/<name>-agent-plugins-<version>.zip    各插件对应的压缩包
  dist/nopass-agent-plugins-claude-marketplace.zip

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
PLUGINS_DIR = ROOT / "plugins"
DIST = ROOT / "dist"

AP_PLUGIN_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
AP_MCP_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json"
CLAUDE_MARKETPLACE_NAME = "jshdcn-plugins"

# 随 skill 一起打进插件包的内容（相对插件目录）
SKILL_ITEMS = ("SKILL.md", "references", "scripts")
COPY_IGNORE = ("__pycache__", ".DS_Store", "*.pyc")
REQUIRED_META_FIELDS = (
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
)
TAG_RE = re.compile(r"^(?P<name>[a-z0-9][a-z0-9.-]*)-v(?P<version>\d+\.\d+\.\d+)$")


def fail(msg: str) -> "NoReturn":
    raise SystemExit(f"[build-plugins] {msg}")


def load_meta(plugin_dir: Path) -> dict:
    meta_path = plugin_dir / "plugin-meta.json"
    if not meta_path.is_file():
        fail(f"{plugin_dir.name} 缺少 plugin-meta.json")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"{meta_path.relative_to(ROOT)} 不是合法 JSON：{exc}")
    if not isinstance(meta, dict):
        fail(f"{meta_path.relative_to(ROOT)} 顶层必须是对象")
    for key in REQUIRED_META_FIELDS:
        if key not in meta:
            fail(f"{meta_path.relative_to(ROOT)} 缺少字段 {key}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", meta["version"]):
        fail(f"{meta_path.relative_to(ROOT)} 的 version 不是 X.Y.Z 形式: {meta['version']}")
    if meta["name"] != plugin_dir.name:
        fail(f"{meta_path.relative_to(ROOT)} name={meta['name']} 与目录名 {plugin_dir.name} 不一致")
    if meta.get("mcpServers") is not None and not isinstance(meta["mcpServers"], dict):
        fail(f"{meta_path.relative_to(ROOT)} 的 mcpServers 必须是对象")
    return meta


def read_skill_frontmatter(plugin_dir: Path) -> dict:
    skill_md = plugin_dir / "SKILL.md"
    if not skill_md.is_file():
        fail(f"{plugin_dir.name} 缺少 SKILL.md")
    text = skill_md.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        fail(f"{plugin_dir.name}/SKILL.md 缺少 YAML frontmatter")
    out = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip().strip("'\"")
    if not out.get("name") or not out.get("description"):
        fail(f"{plugin_dir.name}/SKILL.md frontmatter 需要 name 与 description")
    return out


def load_plugins() -> list[tuple[dict, dict]]:
    """扫描 plugins/*，返回 [(meta, skill)]，按插件名排序。"""
    if not PLUGINS_DIR.is_dir():
        fail("缺少 plugins/ 目录")
    plugins: list[tuple[dict, dict]] = []
    seen: set[str] = set()
    for plugin_dir in sorted(p for p in PLUGINS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")):
        meta = load_meta(plugin_dir)
        skill = read_skill_frontmatter(plugin_dir)
        if skill["name"] != meta["name"]:
            fail(f"{plugin_dir.name}/SKILL.md name={skill['name']} 与插件名 {meta['name']} 不一致")
        if not (plugin_dir / "assets" / "icon.png").is_file():
            fail(f"{plugin_dir.name} 缺少 assets/icon.png")
        if meta["name"] in seen:
            fail(f"插件名重复：{meta['name']}")
        seen.add(meta["name"])
        plugins.append((meta, skill))
    if not plugins:
        fail("plugins/ 下没有插件")
    return plugins


def validate_tag(plugins: list[tuple[dict, dict]]) -> str | None:
    """tag 构建时校验 tag 为 <插件名>-v<版本>，且与 plugin-meta.json 一致。"""
    ref = os.environ.get("GITHUB_REF", "")
    if not ref.startswith("refs/tags/"):
        return None
    tag = ref[len("refs/tags/") :]
    match = TAG_RE.match(tag)
    if not match:
        fail(f"tag {tag} 不符合 <插件名>-v<版本> 格式（例如 anti-cheating-assistant-v1.1.0）")
    by_name = {meta["name"]: meta for meta, _ in plugins}
    meta = by_name.get(match.group("name"))
    if meta is None:
        fail(f"tag {tag} 对应的插件 {match.group('name')} 不存在")
    if meta["version"] != match.group("version"):
        fail(f"tag {tag} 与插件 {meta['name']} 的 version {meta['version']} 不一致")
    return tag


def copy_skill(plugin_dir: Path, dest_skill_dir: Path) -> None:
    dest_skill_dir.mkdir(parents=True, exist_ok=True)
    for item in SKILL_ITEMS:
        src = plugin_dir / item
        dst = dest_skill_dir / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*COPY_IGNORE))
        elif src.is_file():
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


def build_agent_plugins(plugin_dir: Path, meta: dict, version: str, skill_name: str) -> Path:
    out = DIST / "agent-plugins" / meta["name"]
    if out.exists():
        shutil.rmtree(out)
    plugin = {"$schema": AP_PLUGIN_SCHEMA_URL, **display_fields(meta, version)}
    write_json(out / "plugin.json", plugin)
    if meta.get("mcpServers"):
        write_json(out / "mcp.json", {"$schema": AP_MCP_SCHEMA_URL, "mcpServers": meta["mcpServers"]})
    copy_skill(plugin_dir, out / "skills" / skill_name)
    (out / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_dir / "assets" / "icon.png", out / "assets" / "icon.png")
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    return out


def build_claude_marketplace(plugins: list[tuple[dict, dict]]) -> Path:
    out = DIST / "claude-marketplace"
    if out.exists():
        shutil.rmtree(out)
    entries = []
    owner = None
    for meta, skill in plugins:
        plugin_dir = PLUGINS_DIR / meta["name"]
        version = meta["version"]
        plugin_dir_out = out / "plugins" / meta["name"]

        # 插件清单：name 之外都是展示字段
        write_json(plugin_dir_out / ".claude-plugin" / "plugin.json", display_fields(meta, version))
        # Claude 的 .mcp.json 与 Agent Plugins 的 mcpServers 同构，streamable-http 是 http 的合法别名
        if meta.get("mcpServers"):
            write_json(plugin_dir_out / ".mcp.json", {"mcpServers": meta["mcpServers"]})
        copy_skill(plugin_dir, plugin_dir_out / "skills" / skill["name"])
        (plugin_dir_out / "assets").mkdir(parents=True, exist_ok=True)
        shutil.copy2(plugin_dir / "assets" / "icon.png", plugin_dir_out / "assets" / "icon.png")
        shutil.copy2(ROOT / "LICENSE", plugin_dir_out / "LICENSE")

        owner = owner or meta["author"]
        entries.append(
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
        )

    # 市场清单：相对路径 source 指向同一市场内的插件目录
    write_json(
        out / ".claude-plugin" / "marketplace.json",
        {
            "name": CLAUDE_MARKETPLACE_NAME,
            "description": "NoPass Agent 扩展仓库插件市场（韩冬 / 北京挹江科技）",
            "owner": {"name": owner["name"], "url": owner["url"]},
            "plugins": entries,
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


def check_agent_plugins(plugins: list[tuple[dict, dict]]) -> None:
    """Agent Plugins 1.1 schema 校验 + 关键结构断言。"""
    try:
        import jsonschema
    except ImportError:
        fail("--check 需要 jsonschema：python3 -m pip install jsonschema")

    def fetch(url: str) -> dict:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    plugin_schema = fetch(AP_PLUGIN_SCHEMA_URL)
    mcp_schema = fetch(AP_MCP_SCHEMA_URL)

    for meta, _skill in plugins:
        out = DIST / "agent-plugins" / meta["name"]
        manifest = json.loads((out / "plugin.json").read_text(encoding="utf-8"))
        jsonschema.validate(manifest, plugin_schema)
        if manifest["name"] != meta["name"]:
            fail(f"{meta['name']} 的 plugin.json name 与 meta 不一致")
        if manifest["version"] != meta["version"]:
            fail(f"{meta['name']} 的 plugin.json version 与 meta 不一致")
        if meta.get("mcpServers"):
            mcp = json.loads((out / "mcp.json").read_text(encoding="utf-8"))
            jsonschema.validate(mcp, mcp_schema)
        expected = [
            out / "plugin.json",
            out / "assets" / "icon.png",
            out / "LICENSE",
            out / "skills" / meta["name"] / "SKILL.md",
        ]
        for p in expected:
            if not p.is_file():
                fail(f"Agent Plugins 产物缺少 {p.relative_to(DIST)}")
        if (out / "mcp.json").exists() and not meta.get("mcpServers"):
            fail(f"{meta['name']} 未配置 mcpServers 却生成了 mcp.json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="构建后做 Agent Plugins schema 校验（需 jsonschema）")
    args = ap.parse_args()

    plugins = load_plugins()
    validate_tag(plugins)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    for meta, skill in plugins:
        plugin_dir = PLUGINS_DIR / meta["name"]
        version = meta["version"]
        ap_dir = build_agent_plugins(plugin_dir, meta, version, skill["name"])
        zip_dir(ap_dir, DIST / f"{meta['name']}-agent-plugins-{version}.zip")

    cl_dir = build_claude_marketplace(plugins)
    zip_dir(cl_dir, DIST / "nopass-agent-plugins-claude-marketplace.zip")

    if args.check:
        check_agent_plugins(plugins)

    print(f"[build-plugins] 插件数 {len(plugins)}")
    for meta, _skill in plugins:
        print(f"[build-plugins] {meta['name']} {meta['version']}")
    for p in sorted(DIST.glob("*.zip")):
        print(f"[build-plugins] {p.relative_to(ROOT)} ({p.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
