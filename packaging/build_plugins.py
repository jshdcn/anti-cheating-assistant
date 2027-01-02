#!/usr/bin/env python3
"""从仓库单一源构建全部插件产物，不改动仓库内容。

每个插件位于 plugins/<name>/，源码包含：
  plugin-meta.json   插件元数据与 mcpServers 配置
  SKILL.md           Agent Skill 主文件（frontmatter name 必须等于插件名）
  references/ scripts/ assets/   随 skill 打包的内容
  assets/icon.png    插件图标（512×512）
  assets.lock.json   可选：随包注入的外部产物锁（见下）

外部产物：插件可以只锁上游产物、不把大体积内容存进本仓库。assets.lock.json 记录
上游仓库、目录、commit 与每个文件的 sha256，构建时按 commit 下载并校验后注入
skills/<name>/<dest>/，缓存落在 .cache/assets/。更新锁文件用 --update-lock。

产物（单次 --target 构建，产出一个目标的分片）：
  dist/agent-plugins/<name>/                 当前目标的 Agent Plugins 1.1 目录
  dist/claude-marketplace/                   Claude Code 市场目录（仅 --with-claude 时生成）
  dist/packages/<name>-agent-plugins-<version>-<arch>-cp<py>.zip
                                             带运行时依赖插件的目标包（arch 对应架构、cp<py>对应Python）
  dist/packages/<name>-agent-plugins-<version>.zip
                                             无运行时依赖插件的通用包（各平台通用）
  dist/packages/nopass-agent-plugins-claude-marketplace.zip（--with-claude 时）
  dist/fragment.json                         当前目标分片清单（含每项 zip 的 arch/python/asset/bytes/sha256）

产物（--merge 汇总多个目标分片）：
  <out>/<asset>.zip                          汇总后的全部插件 zip
  <out>/nopass-marketplace.json              schema=nopass-plugin-marketplace/2，每插件含 artifacts 列表

用法：
  python3 packaging/build_plugins.py --target x86_64-cp314 --check --with-claude
  python3 packaging/build_plugins.py --merge legs --out merged
  python3 packaging/build_plugins.py --update-lock  # 更新 assets.lock.json（外部资料产物）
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

from check_site_packages import check_plugin_dir
from runtime_target import (
    find_lock_targets,
    host_arch,
    host_py_version,
    parse_target_id,
    py_tag,
    target_id,
)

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
RUNTIME_ITEMS = ("bin", "site-packages", "licenses")
COPY_IGNORE = ("__pycache__", ".DS_Store", "*.pyc")
NOPASS_MARKETPLACE_SCHEMA = "nopass-plugin-marketplace/2"
FRAGMENT_SCHEMA = "nopass-plugin-build-fragment/1"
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


def check_runtime_for_target(plugin_dir: Path, target: tuple[str, str]) -> bool:
    """校验当前插件对目标平台的锁与已解包依赖是否齐备，返回是否为带锁运行时插件。

    没有任何运行时锁文件的插件视为通用插件；有锁但缺当前目标锁、或未先运行
    vendor_runtime.py 解包依赖的，直接报错中止，绝不产出“空 site-packages”包。
    """
    arch, py_version = target
    lock_targets = find_lock_targets(plugin_dir)
    if not lock_targets:
        return False
    if (arch, py_version) not in lock_targets:
        available = ", ".join(target_id(a, p) for a, p in lock_targets)
        fail(f"{plugin_dir.name} 缺少目标 {target_id(arch, py_version)} 的运行时锁文件"
             f"（已有：{available}）；不能降级为空依赖包")
    sp = plugin_dir / "site-packages"
    if not sp.is_dir() or not any(sp.iterdir()):
        fail(f"{plugin_dir.name} 缺少已解包的 site-packages，请先运行 packaging/vendor_runtime.py")
    return True


def prepare_runtime(plugin_dir: Path, dest_root: Path) -> None:
    """复制插件自带运行时目录：启动脚本、vendor依赖和许可证。"""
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
    target: tuple[str, str],
) -> Path:
    check_runtime_for_target(plugin_dir, target)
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
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    return out


def build_claude_marketplace(
    plugins: list[tuple[dict, dict]], offline: bool, target: tuple[str, str]
) -> Path:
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
        check_runtime_for_target(plugin_dir, target)
        prepare_skill(plugin_dir, plugin_dir_out / "skills" / skill["name"], offline=offline)
        prepare_runtime(plugin_dir, plugin_dir_out)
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


def build_target(
    arch: str,
    py_version: str,
    offline: bool,
    check: bool,
    with_claude: bool,
    dist_dir: Path = DIST,
) -> Path:
    """构建单个目标平台的分片：插件目录、zip、fragment.json，返回分片路径。"""
    global DIST
    old_dist = DIST
    DIST = dist_dir
    done = False
    try:
        target = (arch, py_version)
        host = (host_arch(), host_py_version())
        if target != host:
            fail(
                f"拒绝在 {target_id(*host)} 机器上构建 {target_id(arch, py_version)} 分片："
                "分片必须在目标原生环境构建并逐个加载 .so，跨平台只能生成锁"
                "（packaging/lock_runtime.py），不能跨目标打包"
            )
        plugins = load_plugins()
        validate_tag(plugins)

        if DIST.exists():
            shutil.rmtree(DIST)
        (DIST / "packages").mkdir(parents=True)

        frag_plugins = []
        for meta, skill in plugins:
            name = meta["name"]
            version = meta["version"]
            plugin_dir = PLUGINS_DIR / name
            has_runtime = check_runtime_for_target(plugin_dir, target)
            ap_dir = build_agent_plugins(plugin_dir, meta, version, skill["name"], offline, target)
            # 版本/平台校验不通过就到此为止：直接拒绝打包，不留任何产物
            check_plugin_dir(str(ap_dir))
            if has_runtime:
                zip_name = f"{name}-agent-plugins-{version}-{arch}-{py_tag(py_version)}.zip"
                art_meta = {
                    "arch": arch,
                    "python": py_version,
                    "abi": py_tag(py_version),
                    "asset": zip_name,
                    "bytes": 0,
                    "sha256": "",
                }
            else:
                zip_name = f"{name}-agent-plugins-{version}.zip"
                art_meta = {
                    "arch": "any",
                    "python": "any",
                    "abi": "any",
                    "asset": zip_name,
                    "bytes": 0,
                    "sha256": "",
                }
            zip_path = DIST / "packages" / zip_name
            zip_dir(ap_dir, zip_path)
            art_meta["bytes"] = zip_path.stat().st_size
            art_meta["sha256"] = sha256_file(zip_path)
            frag_plugins.append({
                "name": name,
                "displayName": meta["displayName"],
                "version": version,
                "description": meta["description"],
                "artifact": art_meta,
            })

        if with_claude:
            cl_dir = build_claude_marketplace(plugins, offline, target)
            zip_dir(cl_dir, DIST / "packages" / "nopass-agent-plugins-claude-marketplace.zip")

        if check:
            check_agent_plugins(plugins)

        fragment = {
            "schema": FRAGMENT_SCHEMA,
            "target": {
                "arch": arch,
                "python": py_version,
                "abi": py_tag(py_version),
            },
            "plugins": frag_plugins,
        }
        frag_path = DIST / "fragment.json"
        frag_path.write_text(json.dumps(fragment, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[build-plugins] {target_id(arch, py_version)} 分片 {frag_path}")
        for item in frag_plugins:
            a = item["artifact"]
            print(f"[build-plugins] {item['name']} {item['version']} -> {a['asset']} ({a['arch']}, py={a['python']})")
        done = True
        return frag_path
    finally:
        if not done:
            shutil.rmtree(DIST, ignore_errors=True)
            print("[build-plugins] 构建中止，已清空本次产物目录")
        DIST = old_dist


def merge_fragments(roots: list[Path], out_dir: Path, plugins_root: Path | None = None) -> Path:
    """合并多个目标分片并产出总清单 nopass-marketplace.json（schema /2）。

    fail-closed 规则：
      - 每个分片必须包含仓库中全部插件，且版本一致；
      - 带运行时锁的插件：合并后的 (arch, python) 集合必须与仓库里该插件的
        runtime.lock.*.json 目标集合完全一致，少一个目标或多一个目标都中止；
      - 无运行时锁的通用插件：必须只有一个 arch=any 的通用产物；
      - 每个 zip 重新计算 sha256/bytes 并与分片记录核对。
    """
    frag_files: list[Path] = []
    for root in roots:
        frag_files.extend(sorted(root.rglob("fragment.json")))
    if not frag_files:
        fail(f"--merge 在 {roots} 下没有找到 fragment.json")

    fragments: list[tuple[Path, dict]] = []
    for fp in frag_files:
        data = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != FRAGMENT_SCHEMA:
            fail(f"分片格式不符：{fp}")
        t = data.get("target") or {}
        t_arch, t_py = t.get("arch") or "", t.get("python") or ""
        if not t_arch or not t_py or t.get("abi") != py_tag(t_py):
            fail(f"分片 target 字段不合法：{fp} {t}")
        fragments.append((fp.parent, data))

    base_plugins = plugins_root if plugins_root is not None else ROOT / "plugins"
    plugin_dirs = [p for p in sorted(base_plugins.iterdir()) if p.is_dir() and (p / "plugin-meta.json").is_file()]
    repo_plugins: dict[str, dict] = {}
    for pdir in plugin_dirs:
        meta = json.loads((pdir / "plugin-meta.json").read_text(encoding="utf-8"))
        repo_plugins[meta["name"]] = meta
    expected_names = set(repo_plugins)

    # 按插件名聚合产物
    by_plugin: dict[str, dict] = {name: {} for name in expected_names}
    seen_targets: dict[tuple, str] = {}
    for frag_dir, data in fragments:
        items = data.get("plugins") or []
        names = [item.get("name") for item in items]
        if len(names) != len(set(names)) or set(names) != expected_names:
            fail(f"分片 {frag_dir} 插件集合与仓库不一致：期望 {sorted(expected_names)}，实际 {sorted(n for n in names if n)}")
        for item in items:
            name = item["name"]
            meta = repo_plugins[name]
            if item.get("version") != meta["version"]:
                fail(f"插件 {name} 分片版本 {item.get('version')} 与仓库 {meta['version']} 不一致")
            a = item.get("artifact") or {}
            for key in ("arch", "python", "abi", "asset", "sha256"):
                if not isinstance(a.get(key), str) or not a[key]:
                    fail(f"插件 {name} 分片 artifact 缺少 {key}")
            if os.path.basename(a["asset"]) != a["asset"]:
                fail(f"插件 {name} artifact 资产名不合法：{a['asset']!r}")
            is_universal = a["arch"] == "any"
            if is_universal and not (a["python"] == "any" and a["abi"] == "any"):
                fail(f"插件 {name} 通用产物必须 arch/python/abi 均为 any：{a}")
            if not is_universal:
                key_t = (a["arch"], a["python"])
                if a["abi"] != py_tag(a["python"]):
                    fail(f"插件 {name} artifact abi 与 python 不符：{a}")
                ukey = (name, a["arch"], a["python"])
                if ukey in seen_targets:
                    fail(f"插件 {name} 目标 {key_t} 在多个分片中重复出现")
                seen_targets[ukey] = str(frag_dir)
            key = ("any", "any") if is_universal else (a["arch"], a["python"])
            by_plugin[name].setdefault(key, []).append((frag_dir, item, a))

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.zip"):
        old.unlink()

    entries = []
    owner = None
    for name in sorted(expected_names):
        meta = repo_plugins[name]
        owner = owner or meta.get("author", "")
        plugin_dir = base_plugins / name
        lock_targets = set(find_lock_targets(plugin_dir))
        groups = by_plugin[name]
        if lock_targets:
            if ("any", "any") in groups:
                fail(f"插件 {name} 有运行时锁，不应出现通用 any 产物")
            got_targets = {k for k in groups if k != ("any", "any")}
            if got_targets != lock_targets:
                missing = sorted(lock_targets - got_targets)
                extra = sorted(got_targets - lock_targets)
                fail(f"插件 {name} 目标产物不完整：缺少目标 {missing}，多出目标 {extra}；已中止")
        else:
            if set(groups) != {("any", "any")}:
                fail(f"无运行时锁的通用插件 {name} 必须只有一个 any 产物，实际键：{list(groups)}")

        artifacts = []
        used_assets = set()
        for key in sorted(groups, key=lambda k: ("" if k[0] == "any" else k[0], "" if k[1] == "any" else k[1])):
            occurrences = groups[key]
            frag_dir, item, a = occurrences[0]
            asset_name = a["asset"]
            zip_path = frag_dir / "packages" / asset_name
            if not zip_path.is_file():
                fail(f"分片 {frag_dir} 缺少产物 zip：{zip_path}")
            real_bytes = zip_path.stat().st_size
            real_sha = sha256_file(zip_path)
            if real_bytes != a["bytes"] or real_sha != a["sha256"]:
                fail(f"{asset_name} 与分片记录的 bytes/sha256 不一致（文件损坏或分片不匹配）")
            for other_frag, other_item, other_a in occurrences[1:]:
                if other_a["asset"] != asset_name:
                    fail(f"通用插件 {name} 在不同分片产出了不同文件名：{asset_name} vs {other_a['asset']}")
            if asset_name in used_assets:
                fail(f"产物文件名冲突：{asset_name}")
            used_assets.add(asset_name)
            shutil.copy2(zip_path, out_dir / asset_name)
            out_art = {
                "arch": a["arch"],
                "python": a["python"],
                "abi": a["abi"],
                "asset": asset_name,
                "bytes": real_bytes,
                "sha256": real_sha,
            }
            artifacts.append(out_art)

        entry = {
            "name": name,
            "displayName": meta["displayName"],
            "version": meta["version"],
            "description": meta["description"],
            "artifacts": artifacts,
        }
        entries.append(entry)

    manifest = {
        "schema": NOPASS_MARKETPLACE_SCHEMA,
        "name": CLAUDE_MARKETPLACE_NAME,
        "description": "NoPass Agent 扩展仓库插件清单（韩冬 / 北京挹江科技）",
        "owner": {"name": owner["name"], "url": owner["url"]},
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {"repo": _repo_slug(), "commit": _git_commit()},
        "plugins": entries,
    }
    dest = out_dir / "nopass-marketplace.json"
    dest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[build-plugins] 合并完成：{dest}（{len(entries)} 个插件，{len(list(out_dir.glob('*.zip')))} 个 zip）")
    return dest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default=None,
                    help="构建目标 <arch>-cp<py>（默认当前机器架构 + 当前Python版本）")
    ap.add_argument("--check", dest="check", action="store_true", default=True,
                    help="构建后做 Agent Plugins schema 校验（默认开启，需 jsonschema）")
    ap.add_argument("--no-check", dest="check", action="store_false",
                    help="跳过 schema 校验（不推荐，版本/结构不符的包会被放过）")
    ap.add_argument("--with-claude", action="store_true", help="同时构建 Claude 市场目录与 zip")
    ap.add_argument("--offline", action="store_true", help="只使用本地缓存，不联网下载外部产物")
    ap.add_argument("--update-lock", action="store_true", help="把插件的 assets.lock.json 更新到上游最新产物")
    ap.add_argument("--merge", nargs="+", default=None, metavar="DIR",
                    help="合并模式：指定一个或多个包含 fragment.json 的目录，产出总清单与全部 zip")
    ap.add_argument("--out", default=str(DIST / "release-packages"),
                    help="--merge 模式的输出目录（默认 dist/release-packages）")
    args = ap.parse_args()

    if args.merge:
        merge_fragments([Path(d) for d in args.merge], Path(args.out))
        return

    if args.update_lock:
        changed = False
        for plugin_dir in find_plugin_dirs():
            if lock_path(plugin_dir).is_file():
                if update_lock(plugin_dir):
                    print(f"[build-plugins] {plugin_dir.name} 锁文件已更新")
                    changed = True
        print("[build-plugins] " + ("锁文件有变化，请提交并开 PR" if changed else "锁文件已是最新"))
        return

    if args.target:
        arch, py_version = parse_target_id(args.target)
    else:
        arch, py_version = host_arch(), host_py_version()
        print(f"[build-plugins] 未指定 --target，按当前环境构建 {target_id(arch, py_version)}")
    build_target(arch, py_version, args.offline, args.check, args.with_claude)


if __name__ == "__main__":
    main()
