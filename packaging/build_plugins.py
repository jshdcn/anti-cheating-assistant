#!/usr/bin/env python3
"""从仓库单一源构建全部插件产物，不改动仓库内容。

每个插件位于 plugins/<name>/，源码包含：
  plugin-meta.json   插件元数据与 mcpServers 配置
  SKILL.md           Agent Skill 主文件（frontmatter name 必须等于插件名）
  references/ scripts/ assets/   随 skill 打包的内容
  assets/icon.png    插件图标（512×512）
  bin/ lib/ NOTICE   可选：stdio MCP插件启动脚本、stdlib源码与上游声明
  assets.lock.json   可选：随包注入的外部产物锁（见下）

外部产物：插件可以只锁上游产物、不把大体积内容存进本仓库。assets.lock.json 记录
上游仓库、目录、commit 与每个文件的 sha256，构建时按 commit 下载并校验后注入
skills/<name>/<dest>/，缓存落在 .cache/assets/。更新锁文件用 --update-lock。

产物：
  dist/agent-plugins/<name>/                 每个插件的 Agent Plugins 1.1 目录
  dist/claude-marketplace/                   Claude Code 市场目录（含全部插件）
  dist/<name>-agent-plugins-<version>.zip    各插件对应的压缩包
  dist/nopass-agent-plugins-claude-marketplace.zip
  dist/nopass-marketplace/.nopass-plugin/marketplace.json
                                             本仓库自己的插件清单：集合、版本、zip与sha256
                                             （与 .claude-plugin 同构，条目指向Agent Plugins包）

用法：
  python3 packaging/build_plugins.py                # 构建（按锁文件拉取外部产物）
  python3 packaging/build_plugins.py --check        # 构建并做 Agent Plugins schema 校验（需系统包 python3-jsonschema）
  python3 packaging/build_plugins.py --offline      # 只用本地缓存，不联网
  python3 packaging/build_plugins.py --update-lock  # 把锁文件更新到上游最新产物
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
DIST = ROOT / "dist"
CACHE_DIR = ROOT / ".cache" / "assets"

AP_PLUGIN_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
AP_MCP_SCHEMA_URL = "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json"
CLAUDE_MARKETPLACE_NAME = "jshdcn-plugins"

# 随 skill 一起打进插件包的内容（相对插件目录）
SKILL_ITEMS = ("SKILL.md", "references", "scripts")
# 随插件运行时一起打包的内容（相对插件目录）
RUNTIME_ITEMS = ("bin", "lib", "licenses", "LICENSE", "NOTICE")
COPY_IGNORE = ("__pycache__", ".DS_Store", "*.pyc")
NOPASS_MARKETPLACE_SCHEMA = "nopass-plugin-marketplace/1"
LOCK_NAME = "assets.lock.json"
RAW_BASE = "https://raw.githubusercontent.com"
UA = "nopass-agent-plugins-build"
# SKILL.md 中的词典规模描述，构建时按注入产物重写
SIZE_RE = re.compile(r"\d+词条/约\d+KB")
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


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def http_get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        fail(f"下载失败 {url}：HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError) as exc:
        fail(f"下载失败 {url}：{exc}")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- 插件元数据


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


def find_plugin_dirs() -> list[Path]:
    if not PLUGINS_DIR.is_dir():
        fail("缺少 plugins/ 目录")
    dirs = sorted(p for p in PLUGINS_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not dirs:
        fail("plugins/ 下没有插件")
    return dirs


def load_plugins() -> list[tuple[dict, dict]]:
    """扫描 plugins/*，返回 [(meta, skill)]，按插件名排序。"""
    plugins: list[tuple[dict, dict]] = []
    seen: set[str] = set()
    for plugin_dir in find_plugin_dirs():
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


# ---------------------------------------------------------------- 外部产物锁


def lock_path(plugin_dir: Path) -> Path:
    return plugin_dir / LOCK_NAME


def load_lock(plugin_dir: Path, allow_incomplete: bool = False) -> dict | None:
    path = lock_path(plugin_dir)
    if not path.is_file():
        return None
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"{path.relative_to(ROOT)} 不是合法 JSON：{exc}")
    resources = lock.get("resources") if isinstance(lock, dict) else None
    if not isinstance(resources, list) or not resources:
        fail(f"{path.relative_to(ROOT)} 需要非空 resources 数组")
    for res in resources:
        for key in ("name", "repo", "path", "dest", "files"):
            if key not in res:
                fail(f"{path.relative_to(ROOT)} 的 {res.get('name', '?')} 缺少 {key}")
        if "/" not in res["repo"]:
            fail(f"{path.relative_to(ROOT)} 的 {res['name']} repo 需为 owner/name")
        if not isinstance(res["files"], dict) or not res["files"]:
            fail(f"{path.relative_to(ROOT)} 的 {res['name']} files 需为非空对象")
        if not res["commit"] and not allow_incomplete:
            fail(f"{path.relative_to(ROOT)} 的 {res['name']} 缺少 commit，请先运行 --update-lock")
        for name, meta in res["files"].items():
            if not isinstance(meta, dict):
                fail(f"{path.relative_to(ROOT)} 的 {res['name']} files.{name} 需为对象")
            sha = meta.get("sha256") or ""
            if not allow_incomplete and not re.fullmatch(r"[0-9a-f]{64}", sha):
                fail(f"{path.relative_to(ROOT)} 的 {res['name']} files.{name} 缺少 sha256，请先运行 --update-lock")
    return lock


def cache_path(res: dict) -> Path:
    return CACHE_DIR / res["repo"].replace("/", "_") / res["commit"] / res["path"].strip("/")


def ensure_resource(res: dict, offline: bool = False) -> dict[str, Path]:
    """按锁文件取得外部产物，返回 {文件名: 本地路径}。"""
    base = cache_path(res)
    out: dict[str, Path] = {}
    for name, meta in res["files"].items():
        target = base / name
        if target.is_file() and sha256_file(target) == meta["sha256"]:
            out[name] = target
            continue
        if offline:
            fail(
                f"离线模式下缺少 {res['name']}/{name} 缓存（{target.relative_to(ROOT)}）；"
                "去掉 --offline 或先运行 --update-lock"
            )
        url = f"{RAW_BASE}/{res['repo']}/{res['commit']}/{res['path'].strip('/')}/{name}"
        data = http_get(url)
        got = sha256_bytes(data)
        if got != meta["sha256"]:
            fail(f"{res['name']}/{name} sha256 不符：期望 {meta['sha256']}，实际 {got}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        out[name] = target
    return out


def resource_stats(res: dict, files: dict[str, Path]) -> tuple[int, int] | None:
    """从 stats 指定的文件里算出（词条数, 约KB）。"""
    stats = res.get("stats")
    if not stats or not isinstance(stats, dict):
        return None
    name = stats.get("file") or next(iter(files))
    path = files.get(name)
    if path is None:
        return None
    data = path.read_bytes()
    text = data.decode("utf-8", errors="replace")
    pattern = stats.get("countPattern")
    count = None
    if pattern:
        m = re.search(pattern, text)
        if m:
            count = int(m.group(1))
    if count is None:
        heading = stats.get("heading") or "### "
        count = text.count(f"\n{heading}")
    return count, len(data) // 1024


def upstream_head(repo: str, branch: str = "main") -> str:
    """用 git ls-remote 取分支头提交，避开 API 限流与令牌权限问题。"""
    try:
        out = subprocess.run(
            ["git", "ls-remote", f"https://github.com/{repo}.git", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        fail(f"查询 {repo} 失败：{exc}")
    if out.returncode != 0 or not out.stdout.strip():
        fail(f"查询 {repo} 的 {branch} 失败：{out.stderr.strip()[:200]}")
    return out.stdout.split()[0]


def update_lock(plugin_dir: Path) -> bool:
    """把锁文件更新到上游最新产物，返回是否有变化。"""
    lock = load_lock(plugin_dir, allow_incomplete=True)
    if not lock:
        return False
    changed = False
    for res in lock["resources"]:
        commit = upstream_head(res["repo"], res.get("branch") or "main")
        files: dict[str, dict] = {}
        for name, meta in res["files"].items():
            cached = cache_path({**res, "commit": commit}) / name
            if (
                res.get("commit") == commit
                and meta.get("sha256")
                and cached.is_file()
                and sha256_file(cached) == meta["sha256"]
            ):
                files[name] = meta
                continue
            url = f"{RAW_BASE}/{res['repo']}/{commit}/{res['path'].strip('/')}/{name}"
            data = http_get(url)
            files[name] = {"sha256": sha256_bytes(data), "size": len(data)}
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(data)
        if res.get("commit") != commit or res.get("files") != files:
            res["commit"] = commit
            res["files"] = files
            changed = True
        print(f"[build-plugins] {res['name']} 上游 {res['repo']}@{commit[:10]}")
    if changed:
        lock_path(plugin_dir).write_text(
            json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return changed


# ---------------------------------------------------------------- 产物构建


def prepare_skill(
    plugin_dir: Path,
    dest_skill_dir: Path,
    offline: bool = False,
) -> None:
    """复制 skill 内容，注入锁文件登记的外部产物，并按实际产物改写规模描述。"""
    dest_skill_dir.mkdir(parents=True, exist_ok=True)
    for item in SKILL_ITEMS:
        src = plugin_dir / item
        dst = dest_skill_dir / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*COPY_IGNORE))
        elif src.is_file():
            shutil.copy2(src, dst)
    lock = load_lock(plugin_dir)
    if not lock:
        return
    stats: tuple[int, int] | None = None
    for res in lock["resources"]:
        files = ensure_resource(res, offline=offline)
        dest = dest_skill_dir / res["dest"].strip("/")
        dest.mkdir(parents=True, exist_ok=True)
        for name, src in files.items():
            shutil.copy2(src, dest / name)
        if stats is None:
            stats = resource_stats(res, files)
    if stats:
        target = dest_skill_dir / "SKILL.md"
        text = target.read_text(encoding="utf-8")
        new_text = SIZE_RE.sub(f"{stats[0]}词条/约{stats[1]}KB", text)
        if new_text != text:
            target.write_text(new_text, encoding="utf-8")


def prepare_runtime(plugin_dir: Path, dest_root: Path) -> None:
    """复制插件运行时内容：启动脚本、stdlib源码、许可证与声明。"""
    for item in RUNTIME_ITEMS:
        src = plugin_dir / item
        if not src.exists():
            continue
        dst = dest_root / item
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


def build_agent_plugins(
    plugin_dir: Path,
    meta: dict,
    version: str,
    skill_name: str,
    offline: bool,
) -> Path:
    out = DIST / "agent-plugins" / meta["name"]
    if out.exists():
        shutil.rmtree(out)
    plugin = {"$schema": AP_PLUGIN_SCHEMA_URL, **display_fields(meta, version)}
    write_json(out / "plugin.json", plugin)
    if meta.get("mcpServers"):
        write_json(out / "mcp.json", {"$schema": AP_MCP_SCHEMA_URL, "mcpServers": meta["mcpServers"]})
    prepare_skill(plugin_dir, out / "skills" / skill_name, offline=offline)
    prepare_runtime(plugin_dir, out)
    (out / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_dir / "assets" / "icon.png", out / "assets" / "icon.png")
    if not (out / "LICENSE").exists():
        shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    return out


def build_claude_marketplace(plugins: list[tuple[dict, dict]], offline: bool) -> Path:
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
        prepare_skill(plugin_dir, plugin_dir_out / "skills" / skill["name"], offline=offline)
        prepare_runtime(plugin_dir, plugin_dir_out)
        (plugin_dir_out / "assets").mkdir(parents=True, exist_ok=True)
        shutil.copy2(plugin_dir / "assets" / "icon.png", plugin_dir_out / "assets" / "icon.png")
        if not (plugin_dir_out / "LICENSE").exists():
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
        fail("--check 需要系统包 python3-jsonschema：apt install python3-jsonschema")

    def fetch(url: str) -> dict:
        last: Exception | None = None
        for attempt in range(3):
            if attempt:
                time.sleep(2 * attempt)
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30
                ) as r:
                    return json.loads(r.read().decode("utf-8"))
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                last = exc
        fail(f"获取 schema 失败 {url}：{last}")
        raise AssertionError("unreachable")

    plugin_schema = fetch(AP_PLUGIN_SCHEMA_URL)
    mcp_schema = fetch(AP_MCP_SCHEMA_URL)

    for meta, _skill in plugins:
        plugin_dir = PLUGINS_DIR / meta["name"]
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
        lock = load_lock(plugin_dir)
        if lock:
            for res in lock["resources"]:
                for name, spec in res["files"].items():
                    p = out / "skills" / meta["name"] / res["dest"].strip("/") / name
                    if not p.is_file():
                        fail(f"Agent Plugins 产物缺少注入的 {p.relative_to(DIST)}")
                    if sha256_file(p) != spec["sha256"]:
                        fail(f"注入产物 {p.relative_to(DIST)} 与锁文件 sha256 不一致")


def _repo_slug() -> str:
    """插件仓库owner/name：优先CI环境变量，其次git remote。"""
    slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if slug:
        return slug
    try:
        out = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""
    for prefix in ("https://github.com/", "http://github.com/",
                   "git@github.com:"):
        if out.startswith(prefix):
            out = out[len(prefix):]
            break
    if out.endswith(".git"):
        out = out[:-4]
    return out.strip("/")


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def write_nopass_marketplace(plugins: list[tuple[dict, dict]]) -> Path:
    """写本仓库自己的插件清单：与 .claude-plugin 同构，条目指向 Agent Plugins 包。

    Claude 的市场清单描述的是 Claude 目录（.claude-plugin/、.mcp.json），与
    NoPass Agent 要打的 Agent Plugins zip 不是同一份东西，硬塞字段只会让两边都
    名实不符；这里用同一套结构单独描述 Agent Plugins 产物：集合、版本、zip与sha256。
    """
    out_dir = DIST / "nopass-marketplace" / ".nopass-plugin"
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    owner = None
    for meta, _skill in plugins:
        name = meta["name"]
        version = meta["version"]
        asset = DIST / f"{name}-agent-plugins-{version}.zip"
        if not asset.is_file():
            fail(f"清单缺少产物：{asset.relative_to(ROOT)}")
        owner = owner or meta["author"]
        entries.append({
            "name": name,
            "displayName": meta["displayName"],
            "version": version,
            "description": meta["description"],
            "asset": asset.name,
            "bytes": asset.stat().st_size,
            "sha256": sha256_file(asset),
        })
    manifest = {
        "schema": NOPASS_MARKETPLACE_SCHEMA,
        "name": CLAUDE_MARKETPLACE_NAME,
        "description": "NoPass Agent 扩展仓库插件清单（韩冬 / 北京挹江科技）",
        "owner": {"name": owner["name"], "url": owner["url"]},
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {"repo": _repo_slug(), "commit": _git_commit()},
        "plugins": sorted(entries, key=lambda item: item["name"]),
    }
    dest = out_dir / "marketplace.json"
    dest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"[build-plugins] {dest.relative_to(ROOT)} ({len(entries)} 个插件)")
    return dest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="构建后做 Agent Plugins schema 校验（需 jsonschema）")
    ap.add_argument("--offline", action="store_true", help="只使用本地缓存，不联网下载外部产物")
    ap.add_argument("--update-lock", action="store_true", help="把插件的 assets.lock.json 更新到上游最新产物")
    args = ap.parse_args()

    if args.update_lock:
        changed = False
        for plugin_dir in find_plugin_dirs():
            if lock_path(plugin_dir).is_file():
                if update_lock(plugin_dir):
                    print(f"[build-plugins] {plugin_dir.name} 锁文件已更新")
                    changed = True
        print("[build-plugins] " + ("锁文件有变化，请提交并开 PR" if changed else "锁文件已是最新"))
        return

    plugins = load_plugins()
    validate_tag(plugins)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    for meta, skill in plugins:
        plugin_dir = PLUGINS_DIR / meta["name"]
        version = meta["version"]
        ap_dir = build_agent_plugins(plugin_dir, meta, version, skill["name"], args.offline)
        zip_dir(ap_dir, DIST / f"{meta['name']}-agent-plugins-{version}.zip")

    cl_dir = build_claude_marketplace(plugins, args.offline)
    zip_dir(cl_dir, DIST / "nopass-agent-plugins-claude-marketplace.zip")

    write_nopass_marketplace(plugins)

    if args.check:
        check_agent_plugins(plugins)

    print(f"[build-plugins] 插件数 {len(plugins)}")
    for meta, _skill in plugins:
        print(f"[build-plugins] {meta['name']} {meta['version']}")
    for p in sorted(DIST.glob("*.zip")):
        print(f"[build-plugins] {p.relative_to(ROOT)} ({p.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
