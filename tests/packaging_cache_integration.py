"""Explicit packaging check. Run with UV_CACHE_DIR from the locked CI sync."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PackagingCacheIntegration(unittest.TestCase):
    def test_warm_uv_cache_refresh_package_rebuilds_py_and_dashboard_assets(self) -> None:
        uv = shutil.which("uv")
        if uv is None:
            raise AssertionError("Refresh-package regression verification requires uv")

        with TemporaryDirectory(prefix="b43-uv-refresh-") as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            for filename in ("pyproject.toml", "uv.lock"):
                shutil.copy2(ROOT / filename, project / filename)
            shutil.copytree(
                ROOT / "adaptive_planning",
                project / "adaptive_planning",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            shutil.copytree(ROOT / "assets" / "dashboard", project / "assets" / "dashboard")

            cache_dir = os.environ["UV_CACHE_DIR"]
            base_env = {
                name: os.environ[name]
                for name in ("PATH", "SYSTEMROOT", "TMPDIR", "UV_PYTHON", "SSL_CERT_FILE", "SSL_CERT_DIR")
                if name in os.environ
            }
            base_env.update(
                UV_NO_CONFIG="1",
                UV_PYTHON_DOWNLOADS="never",
                UV_LINK_MODE="copy",
                UV_CACHE_DIR=cache_dir,
                PYTHONDONTWRITEBYTECODE="1",
            )

            def run_uv(*args: str) -> subprocess.CompletedProcess[str]:
                proc = subprocess.run(
                    [uv, *args],
                    cwd=project,
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if proc.returncode != 0:
                    raise AssertionError(f"uv command failed ({proc.returncode}): {args!r}\n{proc.stdout}\n{proc.stderr}")
                return proc

            # Use only the locked dependencies already provisioned by CI.
            run_uv("sync", "--frozen", "--no-dev", "--no-editable", "--no-install-project", "--compile-bytecode", "--offline",
                   "--python", sys.executable)
            # uv rejects --offline with --refresh-package. Preinstall the
            # backend from the same cache, then disable indexes for both builds.
            # Keep these temporary build dependencies out of the product image.
            backend = tomllib.loads((project / "pyproject.toml").read_text())["build-system"]["requires"]
            run_uv("pip", "install", "--offline", *backend)
            refresh = (
                "sync", "--frozen", "--no-dev", "--no-editable", "--compile-bytecode",
                "--refresh-package", "adaptive-planning", "--python", sys.executable,
                "--no-index", "--no-build-isolation-package", "adaptive-planning", "--inexact",
            )
            deps_only_venv = root / "deps-only-venv"
            shutil.copytree(project / ".venv", deps_only_venv, symlinks=True)

            # Build 1: install adaptive-planning into .venv and populate the warm uv wheel cache.
            run_uv(*refresh)

            # Edit both a Python module and a dashboard static asset without touching pyproject.toml/uv.lock.
            py_sentinel = "B43_REFRESH_DASHBOARD_PY_SENTINEL"
            asset_sentinel = "// B43_REFRESH_DASHBOARD_APP_JS_SENTINEL"
            dashboard_py = project / "adaptive_planning" / "dashboard.py"
            dashboard_py.write_text(
                dashboard_py.read_text(encoding="utf-8") + f"\n_B43_SENTINEL = {py_sentinel!r}\n",
                encoding="utf-8",
            )
            app_js = project / "assets" / "dashboard" / "app.js"
            app_js.write_text(
                app_js.read_text(encoding="utf-8") + f"\n{asset_sentinel}\n",
                encoding="utf-8",
            )

            # Simulate BuildKit restoring the cached Layer 1 .venv with the same warm UV_CACHE_DIR.
            shutil.rmtree(project / ".venv")
            shutil.copytree(deps_only_venv, project / ".venv", symlinks=True)
            third_party_init = next((project / ".venv").rglob("starlette/__init__.py"))
            before_dep_stat = third_party_init.stat()

            rebuild = run_uv(*refresh)
            combined = rebuild.stdout + "\n" + rebuild.stderr
            self.assertIn("Built adaptive-planning", combined)
            self.assertIn("Installed 1 package", combined)
            self.assertNotIn("Downloaded ", combined)
            self.assertNotIn("Downloading ", combined)

            # Third-party wheels in the restored layer must stay untouched (not reinstalled).
            after_dep_stat = third_party_init.stat()
            self.assertEqual((before_dep_stat.st_ino, before_dep_stat.st_mtime_ns),
                             (after_dep_stat.st_ino, after_dep_stat.st_mtime_ns))

            venv_python = project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            probe_work = root / "probe-work"
            probe_work.mkdir()
            probe = (
                "from importlib import resources; "
                "from pathlib import Path; "
                "import sys; "
                "import adaptive_planning.dashboard as d; "
                "venv_root = Path(sys.argv[1]).resolve(); "
                "assert d._B43_SENTINEL == sys.argv[2]; "
                "assert Path(d.__file__).resolve().is_relative_to(venv_root); "
                "assert Path(d.__cached__).is_file(); "
                "js = resources.files('adaptive_planning').joinpath('assets', 'dashboard', 'app.js').read_text(encoding='utf-8'); "
                "assert sys.argv[3] in js"
            )
            checked = subprocess.run(
                [str(venv_python), "-I", "-B", "-c", probe, str(project / ".venv"), py_sentinel, asset_sentinel],
                cwd=probe_work,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(checked.returncode, 0, checked.stdout + "\n" + checked.stderr)


if __name__ == "__main__":
    unittest.main()
