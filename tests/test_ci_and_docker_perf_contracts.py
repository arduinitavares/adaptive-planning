"""Contract verification for CI uv/bytecode caching and multi-stage layered Dockerfile."""
from __future__ import annotations

import compileall
import importlib.util
import os
from pathlib import Path
import py_compile
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "Dockerfile"
PYTHON_IMAGE = (
    "python:3.13.16-slim-bookworm@sha256:"
    "a1165e272e578941b84abc79e4ab38a0305cd12803a5c4247979ac7655f4d641"
)
UV_IMAGE = "ghcr.io/astral-sh/uv:0.10.12"


def _parse_dockerfile_stages(text: str) -> list[list[tuple[str, str]]]:
    logical = text.replace("\\\n", " ")
    stages: list[list[tuple[str, str]]] = []
    for raw_line in logical.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        instruction, _, value = line.partition(" ")
        item = (instruction.upper(), value.strip())
        if item[0] == "FROM":
            stages.append([])
        stages[-1].append(item)
    return stages


def _strip_run_flags(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens) and tokens[index].startswith("--"):
        index += 1
    return tokens[index:]


def _split_workflow_steps(text: str) -> list[str]:
    steps_match = re.search(r"(?m)^    steps:\s*$", text)
    if steps_match is None:
        raise AssertionError("Workflow is missing jobs.tests.steps")
    body = text[steps_match.end():]
    blocks = re.split(r"(?m)^      - ", body)
    return [block for block in blocks[1:] if block.strip()]


class TestCIWorkflowPerfContract(unittest.TestCase):
    def setUp(self) -> None:
        self.text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.steps = _split_workflow_steps(self.text)

    def test_permissions_and_pinned_checkout_and_node_steps_preserved(self) -> None:
        perm_match = re.search(r"(?m)^permissions:\n((?:  [^\n]+\n)+)", self.text)
        self.assertIsNotNone(perm_match)
        assert perm_match is not None
        self.assertEqual(perm_match.group(1).strip(), "contents: read")

        checkout = next(s for s in self.steps if "actions/checkout@" in s)
        self.assertIn("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", checkout)
        self.assertIn("persist-credentials: false", checkout)

        node_setup = next(s for s in self.steps if "actions/setup-node@" in s)
        self.assertIn("actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce", node_setup)
        self.assertIn("package-manager-cache: false", node_setup)

        node_tests = next(s for s in self.steps if "Check dashboard scripts" in s)
        for cmd in (
            "node --check assets/dashboard/app.js",
            "node --check tests/test_frontend_dom.js",
            "node --test tests/test_frontend_dom.js tests/test_issue_triage.mjs",
        ):
            self.assertIn(cmd, node_tests)

    def test_setup_uv_stays_pinned_and_enables_cache(self) -> None:
        uv_step = next(s for s in self.steps if "astral-sh/setup-uv@" in s)
        self.assertIn("astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d", uv_step)
        self.assertIn("version: '0.10.12'", uv_step)
        self.assertIn("enable-cache: true", uv_step)
        self.assertNotIn("enable-cache: false", uv_step)

    def test_python_test_step_enables_uv_bytecode_and_precompiles_before_workers(self) -> None:
        py_step = next(s for s in self.steps if "Run Python tests with locked dependencies" in s)
        self.assertIn("PR_BASE: ${{ github.event.pull_request.base.sha }}", py_step)
        self.assertIn("PR_HEAD: ${{ github.event.pull_request.head.sha }}", py_step)
        self.assertRegex(py_step, r'(?m)^\s+UV_COMPILE_BYTECODE:\s*["\']?1["\']?\s*$')

        compileall_cmd = "uv run --frozen --python 3.13 python -m compileall -q adaptive_planning scripts tests"
        ci_tests_cmd = "uv run --frozen --python 3.13 python -B -m scripts.ci_tests"
        self.assertIn(compileall_cmd, py_step)
        self.assertIn(ci_tests_cmd, py_step)
        self.assertLess(py_step.index(compileall_cmd), py_step.index(ci_tests_cmd))

    def test_packaging_check_uses_the_provisioned_cache_after_discovery(self) -> None:
        packages = next(s for s in self.steps if "tests.packaging_cache_integration" in s)
        provision = next(s for s in self.steps if "pip download" in s)
        self.assertLess(self.text.index(provision), self.text.index(packages))
        self.assertIn('["build-system"]["requires"]', provision)
        self.assertIn('--dest "$RUNNER_TEMP/build-wheels"', provision)
        self.assertIn('export BUILD_WHEELS="$RUNNER_TEMP/build-wheels"', packages)
        self.assertIn('export UV_CACHE_DIR="$(uv cache dir)"', packages)
        self.assertIn("python -B -m unittest tests.packaging_cache_integration", packages)
        self.assertLess(self.text.index("scripts.ci_tests"), self.text.index(packages))


class TestDockerfileLayerPerfContract(unittest.TestCase):
    def setUp(self) -> None:
        self.text = DOCKERFILE.read_text(encoding="utf-8")
        self.stages = _parse_dockerfile_stages(self.text)

    def test_three_pinned_stages_in_exact_order(self) -> None:
        self.assertEqual(len(self.stages), 3)
        self.assertEqual(
            [stage[0] for stage in self.stages],
            [
                ("FROM", PYTHON_IMAGE + " AS sqlite-builder"),
                ("FROM", PYTHON_IMAGE + " AS venv-builder"),
                ("FROM", PYTHON_IMAGE),
            ],
        )

    def test_venv_builder_layer_ordering_cache_mounts_and_permissions(self) -> None:
        venv_stage = self.stages[1]
        env_vars = dict(
            item.split("=", 1)
            for name, value in venv_stage
            if name == "ENV"
            for item in shlex.split(value)
        )
        self.assertEqual(env_vars.get("UV_PYTHON_DOWNLOADS"), "never")
        self.assertEqual(env_vars.get("UV_LINK_MODE"), "copy")

        uv_copies = [
            shlex.split(value) for name, value in venv_stage
            if name == "COPY" and shlex.split(value)[0].startswith("--from=")
        ]
        self.assertEqual(uv_copies, [[f"--from={UV_IMAGE}", "/uv", "/usr/local/bin/uv"]])

        lock_copy_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "COPY" and shlex.split(value) == ["pyproject.toml", "uv.lock", "/app/"]
        )
        deps_sync_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "RUN"
            and "--mount=type=cache,target=/root/.cache/uv" in shlex.split(value)
            and _strip_run_flags(shlex.split(value)) == [
                "uv", "sync", "--frozen", "--no-dev", "--no-editable", "--no-install-project", "--compile-bytecode",
            ]
        )
        pkg_copy_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "COPY" and shlex.split(value) == ["adaptive_planning", "/app/adaptive_planning"]
        )
        assets_copy_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "COPY" and shlex.split(value) == ["assets/dashboard", "/app/assets/dashboard"]
        )
        chmod_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "RUN" and "0755" in value and "0644" in value
            and "/app/adaptive_planning" in value and "/app/assets/dashboard" in value
        )
        project_sync_idx = next(
            i for i, (name, value) in enumerate(venv_stage)
            if name == "RUN"
            and "--mount=type=cache,target=/root/.cache/uv" in shlex.split(value)
            and _strip_run_flags(shlex.split(value)) == [
                "uv", "sync", "--frozen", "--no-dev", "--no-editable", "--compile-bytecode",
                "--refresh-package", "adaptive-planning",
            ]
        )
        self.assertLess(lock_copy_idx, deps_sync_idx)
        self.assertLess(deps_sync_idx, pkg_copy_idx)
        self.assertLess(deps_sync_idx, assets_copy_idx)
        self.assertLess(pkg_copy_idx, chmod_idx)
        self.assertLess(assets_copy_idx, chmod_idx)
        self.assertLess(chmod_idx, project_sync_idx)

    def test_runtime_stage_excludes_uv_precompiles_stdlib_and_preserves_invariants(self) -> None:
        runtime_stage = self.stages[2]
        copies = [shlex.split(value) for name, value in runtime_stage if name == "COPY"]
        self.assertEqual(
            copies,
            [
                ["--from=sqlite-builder", "/sqlite-library/libsqlite3.so.0", "/usr/local/lib/libsqlite3.so.0"],
                ["--from=venv-builder", "/app/.venv", "/app/.venv"],
            ],
        )
        for name, value in runtime_stage:
            if name == "COPY":
                self.assertNotIn("astral-sh/uv", value)
                self.assertNotIn("/usr/local/bin/uv", value)
                self.assertNotIn("/root/.cache/uv", value)
            elif name == "RUN":
                self.assertNotIn("uv", shlex.split(value))
                self.assertNotIn("/root/.cache/uv", value)

        compileall_idx = next(
            i for i, (name, value) in enumerate(runtime_stage)
            if name == "RUN" and "python -m compileall -q /usr/local/lib/python3.13" in value
        )
        venv_copy_idx = next(
            i for i, (name, value) in enumerate(runtime_stage)
            if name == "COPY" and shlex.split(value) == ["--from=venv-builder", "/app/.venv", "/app/.venv"]
        )
        # Compiling stdlib before copying /app/.venv keeps stdlib bytecode cached across app edits.
        self.assertLess(compileall_idx, venv_copy_idx)

        self.assertTrue(
            any(name == "RUN" and "install -d -m 0700 -o 10001 -g 10001 /data" in value for name, value in runtime_stage),
            "Runtime stage must provision /data with 0700 permissions for UID/GID 10001",
        )
        env_vars = dict(
            item.split("=", 1)
            for name, value in runtime_stage
            if name == "ENV"
            for item in shlex.split(value)
        )
        self.assertEqual(env_vars.get("LD_LIBRARY_PATH"), "/usr/local/lib")
        self.assertEqual(env_vars.get("PYTHONDONTWRITEBYTECODE"), "1")
        self.assertEqual(env_vars.get("PYTHONUNBUFFERED"), "1")
        self.assertEqual(env_vars.get("ADAPTIVE_PLANNING_DATA_DIR"), "/data")
        self.assertEqual(env_vars.get("ADAPTIVE_PLANNING_BASE_URL"), "http://127.0.0.1:8790")
        self.assertIn(("WORKDIR", "/app"), runtime_stage)
        self.assertIn(("USER", "10001:10001"), runtime_stage)
        self.assertIn(("EXPOSE", "8790"), runtime_stage)
        self.assertIn(("ENTRYPOINT", '["/app/.venv/bin/adaptive-planning"]'), runtime_stage)
        self.assertIn(("CMD", '["serve"]'), runtime_stage)


class TestBytecodePrecompilationContract(unittest.TestCase):
    def test_all_ci_compileall_targets_compile_cleanly_without_mutating_checkout(self) -> None:
        targets = [
            path
            for directory in ("adaptive_planning", "scripts", "tests")
            for path in sorted((ROOT / directory).rglob("*.py"))
        ]
        self.assertGreaterEqual(len(targets), 80)
        with TemporaryDirectory(prefix="b43-pyc-check-") as temp_dir:
            out_dir = Path(temp_dir)
            for index, source in enumerate(targets):
                py_compile.compile(str(source), cfile=str(out_dir / f"{index}.pyc"), doraise=True)

    def test_python_dash_b_reads_precompiled_pyc_without_writes(self) -> None:
        with TemporaryDirectory(prefix="b43-ro-pyc-") as temp_dir:
            root = Path(temp_dir)
            pkg = root / "sample_pkg"
            pkg.mkdir()
            source = pkg / "mod.py"
            source.write_text("VALUE = 43\n", encoding="utf-8")
            self.assertTrue(compileall.compile_dir(str(pkg), quiet=1))
            pyc = Path(importlib.util.cache_from_source(str(source)))
            self.assertTrue(pyc.is_file())
            before = {p.relative_to(root) for p in root.rglob("*")}

            # Simulate non-root container reads where package directories are read-only.
            if os.name == "posix":
                os.chmod(pyc.parent, 0o555)
                os.chmod(pkg, 0o555)
            try:
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(root)}
                probe = (
                    "import importlib.util, pathlib, sys; "
                    "import sample_pkg.mod as m; "
                    "assert m.VALUE == 43; "
                    "assert sys.dont_write_bytecode is True; "
                    "assert pathlib.Path(m.__cached__).is_file()"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", probe],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                after = {p.relative_to(root) for p in root.rglob("*")}
                self.assertEqual(before, after)
            finally:
                if os.name == "posix":
                    os.chmod(pkg, 0o755)
                    os.chmod(pyc.parent, 0o755)


if __name__ == "__main__":
    unittest.main()
