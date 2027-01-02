"""多架构运行时锁、依赖自检与分片合并的单元测试。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))

import build_plugins as bp  # noqa: E402
import check_site_packages as csp  # noqa: E402
import runtime_target as rt  # noqa: E402
import vendor_runtime as vr  # noqa: E402


class RuntimeTargetTests(unittest.TestCase):
    def test_target_roundtrip(self) -> None:
        self.assertEqual(rt.py_tag("3.14"), "cp314")
        self.assertEqual(rt.py_version_from_tag("cp314"), "3.14")
        self.assertEqual(rt.target_id("aarch64", "3.14"), "aarch64-cp314")
        self.assertEqual(rt.parse_target_id("x86_64-cp314"), ("x86_64", "3.14"))
        self.assertEqual(rt.pip_platform("aarch64"), "manylinux2014_aarch64")
        self.assertIn("abi3", rt.abi_args("3.14"))

    def test_rejects_unknown_arch_or_target(self) -> None:
        with self.assertRaises(ValueError):
            rt.pip_platform("armv7l")
        with self.assertRaises(ValueError):
            rt.parse_target_id("x86_64-py312")


class VendorLockTests(unittest.TestCase):
    def test_pure_plugin_is_any_target(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pdir = Path(d)
            self.assertEqual(rt.find_lock_targets(pdir), [])
            self.assertFalse(vr.vendor_plugin(pdir, "x86_64", "3.14"))

    def test_missing_target_lock_refuses_build(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pdir = Path(d)
            (pdir / rt.lock_name("x86_64", "3.14")).write_text(
                json.dumps({"platform": {"arch": "x86_64", "python": "3.14"}, "wheels": []}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit):
                vr.vendor_plugin(pdir, "aarch64", "3.14")


class SitePackagesCheckTests(unittest.TestCase):
    def test_wrong_abi_extension_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sp = root / "site-packages" / "pkg"
            sp.mkdir(parents=True)
            bad = sp / "_native.cpython-312-aarch64-linux-gnu.so"
            bad.write_bytes(b"not an elf")
            with self.assertRaises(AssertionError) as ctx:
                csp.check_plugin_dir(str(root))
            self.assertIn("ABI/平台后缀不匹配", str(ctx.exception))

    def test_pure_python_site_packages_passes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sp = root / "site-packages" / "purepkg"
            sp.mkdir(parents=True)
            (sp / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
            self.assertEqual(csp.check_plugin_dir(str(root)), 0)


def _make_zip(directory: Path, name: str, marker: str) -> Path:
    zp = directory / name
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("plugin.json", json.dumps({"name": marker, "version": "1.0.0"}))
    return zp


def _frag_from_zip(zp: Path, name: str, version: str, arch: str, py: str) -> dict:
    raw = zp.read_bytes()
    abi = rt.py_tag(py) if arch != "any" else "any"
    return {
        "schema": bp.FRAGMENT_SCHEMA,
        "target": {"arch": arch, "python": py, "abi": abi},
        "claude_asset": None,
        "plugins": [
            {
                "name": name,
                "displayName": name,
                "version": version,
                "description": "test",
                "artifact": {
                    "arch": arch,
                    "python": py,
                    "abi": abi,
                    "asset": zp.name,
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                },
            }
        ],
    }


class MergeFragmentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.plugins_root = base / "plugins"
        self.pdir = self.plugins_root / "demo"
        self.pdir.mkdir(parents=True)
        (self.pdir / "plugin-meta.json").write_text(
            json.dumps({"name": "demo", "displayName": "Demo", "version": "1.2.3", "description": "test", "author": {"name": "t", "url": "https://example.com"}}), encoding="utf-8"
        )
        for arch in ("x86_64", "aarch64"):
            (self.pdir / rt.lock_name(arch, "3.14")).write_text(
                json.dumps({"platform": {"arch": arch, "python": "3.14"}, "wheels": []}),
                encoding="utf-8",
            )
        self.base = base

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_frag(self, sub: str, frag: dict, zip_src: Path) -> Path:
        root = self.base / sub
        (root / "packages").mkdir(parents=True)
        shutil.copy(zip_src, root / "packages" / zip_src.name)
        (root / "fragment.json").write_text(json.dumps(frag), encoding="utf-8")
        return root

    def test_merge_two_targets(self) -> None:
        roots = []
        for arch in ("x86_64", "aarch64"):
            sub = self.base / arch
            sub.mkdir()
            zp = _make_zip(sub, f"demo-agent-plugins-1.2.3-{arch}-cp314.zip", "demo")
            roots.append(self._write_frag(f"frag_{arch}", _frag_from_zip(zp, "demo", "1.2.3", arch, "3.14"), zp))
        out = self.base / "merged"
        manifest = json.loads(bp.merge_fragments(roots, out, plugins_root=self.plugins_root).read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "nopass-plugin-marketplace/2")
        arts = manifest["plugins"][0]["artifacts"]
        self.assertEqual({a["arch"] for a in arts}, {"x86_64", "aarch64"})

    def test_missing_target_leg_fails(self) -> None:
        sub = self.base / "only_x86"
        sub.mkdir()
        zp = _make_zip(sub, "demo-agent-plugins-1.2.3-x86_64-cp314.zip", "demo")
        root = self._write_frag("only_x86_frag", _frag_from_zip(zp, "demo", "1.2.3", "x86_64", "3.14"), zp)
        shutil.copy(sub / zp.name, root / "packages" / zp.name)
        with self.assertRaises(SystemExit):
            bp.merge_fragments([root], self.base / "merged", plugins_root=self.plugins_root)

    def test_version_mismatch_fails(self) -> None:
        roots = []
        for arch, ver in (("x86_64", "1.2.3"), ("aarch64", "1.2.4")):
            sub = self.base / arch
            sub.mkdir()
            zp = _make_zip(sub, f"demo-{arch}.zip", "demo")
            roots.append(self._write_frag(f"frag_{arch}", _frag_from_zip(zp, "demo", ver, arch, "3.14"), zp))
        with self.assertRaises(SystemExit):
            bp.merge_fragments(roots, self.base / "merged", plugins_root=self.plugins_root)


class CrossTargetBuildTests(unittest.TestCase):
    def test_cross_target_build_refused(self) -> None:
        """非本机目标一律拒绝打包，不产出任何分片。"""
        other_arch = "aarch64" if rt.host_arch() != "aarch64" else "x86_64"
        with tempfile.TemporaryDirectory() as d:
            dist = Path(d) / "dist"
            with self.assertRaises(SystemExit) as ctx:
                bp.build_target(other_arch, rt.host_py_version(), offline=True,
                                check=False, with_claude=False, dist_dir=dist)
            self.assertIn("拒绝在", str(ctx.exception))
            self.assertFalse(dist.exists(), "被拒绝时不应残留产物目录")


if __name__ == "__main__":
    unittest.main()
