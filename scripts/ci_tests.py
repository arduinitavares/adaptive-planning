"""Select and run the Python checks for the merge commit checked out by CI."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Sequence


# Keep this list narrow. New paths, including changes to this selector or its
# workflow, always run full discovery. The Node checks run on every change.
GUIDANCE = {
    b"README.md", b"SKILL.md",
    b"references/live-dashboard.md", b"references/measurements.md", b"references/superpowers-planning.md",
    b"docs/operations.md", b"docs/release-verification.md", b"docs/agents/triage-labels.md",
    b"docs/clients/codex.md", b"docs/clients/antigravity.md", b"docs/clients/copilot.md",
    b".github/ai-config.json", b".github/workflows/issue-triage.yml", b"tests/test_issue_triage.mjs",
}
GUIDANCE_TESTS = (
    "tests.test_ci_scope", "tests.test_service_instructions", "tests.test_service_core",
    "tests.test_service_imports", "tests.test_service_interop", "tests.test_visible_roadmap",
    "tests.test_planning_scenarios", "tests.test_roadmap_contract",
)

# Known heaviest modules start at t=0 so no slow module creates a tail.
_PRIORITY_SLOW_MODULES = frozenset({
    "tests.test_service_admin",
    "tests.test_service_reviews",
    "tests.test_service_acceptance",
    "tests.test_service_interop",
    "tests.test_live_plan",
    "tests.test_service_availability",
    "tests.test_service_packaging",
    "tests.test_db_indexes_and_scans",
})

# Modules with tight wall-clock / multi-process scheduling assertions run
# isolated after the parallel pool drains so sibling workers never cause jitter.
_ISOLATED_TIMING_MODULES = frozenset({
    "tests.test_lock_contention_perf_parity",
    "tests.test_service_measurements",
})

_RAN_RE = re.compile(r"^Ran (\d+) tests? in ([0-9.]+)s$", re.MULTILINE)
_SKIPPED_RE = re.compile(r"\bskipped=(\d+)")
_FAILURES_RE = re.compile(r"\bfailures=(\d+)")
_ERRORS_RE = re.compile(r"\berrors=(\d+)")
_XFAIL_RE = re.compile(r"\bexpected failures=(\d+)")
_XPASS_RE = re.compile(r"\bunexpected successes=(\d+)")


@dataclass(frozen=True)
class ModuleResult:
    module: str
    returncode: int
    elapsed: float
    tests_run: int
    skipped: int
    failures: int
    errors: int
    expected_failures: int
    unexpected_successes: int
    stdout: str
    stderr: str


def guidance_only(paths: bytes) -> bool:
    return paths.endswith(b"\0") and all(path in GUIDANCE for path in paths[:-1].split(b"\0"))


def focused(event: str, base: str, head: str) -> bool:
    if event != "pull_request" or not base or not head:
        return False
    try:
        parents = subprocess.check_output(["git", "show", "-s", "--format=%P", "HEAD"]).split()
        if parents != [base.encode(), head.encode()]:
            return False
        # Count both sides of a rename. A deletion outside the list must never
        # look like a guidance-only edit, even with unusual file names.
        paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD", "--"])
    except (OSError, subprocess.CalledProcessError):
        return False
    return guidance_only(paths)


def default_jobs() -> int:
    return min(max(os.cpu_count() or 1, 1), 8)


def resolve_jobs(cli_jobs: int | None = None, env_jobs: str | None = None) -> int:
    if cli_jobs is not None:
        if cli_jobs < 1:
            raise ValueError(f"--jobs must be a positive integer, got {cli_jobs}")
        return cli_jobs
    raw_env = os.getenv("CI_TEST_JOBS") if env_jobs is None else env_jobs
    if raw_env is not None and raw_env.strip():
        try:
            parsed = int(raw_env.strip())
        except ValueError as exc:
            raise ValueError(f"CI_TEST_JOBS must be a positive integer, got {raw_env!r}") from exc
        if parsed < 1:
            raise ValueError(f"CI_TEST_JOBS must be a positive integer, got {parsed}")
        return parsed
    return default_jobs()


def discover_test_modules(
    start_dir: str | Path = "tests",
    pattern: str = "test_*.py",
    top_level_dir: str | Path | None = None,
) -> tuple[list[tuple[str, Path]], Path]:
    """Discover unittest modules without importing them in the parent process."""
    start_path = Path(start_dir).resolve()
    if not start_path.is_dir():
        raise FileNotFoundError(f"Test directory not found: {start_path}")

    if top_level_dir is None:
        base_dir = start_path.parent if (start_path / "__init__.py").is_file() else start_path
    else:
        base_dir = Path(top_level_dir).resolve()

    discovered: list[tuple[str, Path]] = []

    def _walk(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_dir():
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                if (entry / "__init__.py").is_file():
                    _walk(entry)
            elif entry.is_file() and entry.suffix == ".py" and fnmatch.fnmatch(entry.name, pattern):
                rel = entry.relative_to(base_dir).with_suffix("")
                parts = rel.parts
                if parts and all(part.isidentifier() for part in parts):
                    discovered.append((".".join(parts), entry))

    _walk(start_path)
    return discovered, base_dir


def _module_file_size(module: str, base_dir: Path, path_map: dict[str, Path]) -> int:
    path = path_map.get(module)
    if path is None:
        candidate = base_dir.joinpath(*module.split(".")).with_suffix(".py")
        if candidate.is_file():
            path = candidate
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def order_modules(
    modules: Sequence[str],
    base_dir: Path,
    path_map: dict[str, Path] | None = None,
) -> list[str]:
    """Schedule known heavy and largest modules first to minimize straggler tail."""
    lookup = path_map or {}
    return sorted(
        modules,
        key=lambda mod: (
            0 if mod in _PRIORITY_SLOW_MODULES else 1,
            -_module_file_size(mod, base_dir, lookup),
            mod,
        ),
    )


def parse_unittest_summary(stderr: str) -> tuple[int, int, int, int, int, int]:
    """Extract (tests_run, skipped, failures, errors, xfail, xpass) from unittest stderr."""
    matches = list(_RAN_RE.finditer(stderr))
    if not matches:
        return 0, 0, 0, 0, 0, 0
    last = matches[-1]
    tests_run = int(last.group(1))
    tail = stderr[last.end():]

    def _extract(regex: re.Pattern[str]) -> int:
        m = regex.search(tail)
        return int(m.group(1)) if m else 0

    return (
        tests_run,
        _extract(_SKIPPED_RE),
        _extract(_FAILURES_RE),
        _extract(_ERRORS_RE),
        _extract(_XFAIL_RE),
        _extract(_XPASS_RE),
    )


def _format_module_line(result: ModuleResult) -> str:
    status = "PASS" if result.returncode == 0 else "FAIL"
    details = [f"{result.tests_run} tests"]
    if result.returncode != 0:
        details.insert(0, f"rc={result.returncode}")
    if result.failures:
        details.append(f"failures={result.failures}")
    if result.errors:
        details.append(f"errors={result.errors}")
    if result.skipped:
        details.append(f"skipped={result.skipped}")
    if result.expected_failures:
        details.append(f"expected failures={result.expected_failures}")
    if result.unexpected_successes:
        details.append(f"unexpected successes={result.unexpected_successes}")
    return f"[{status}] {result.module} ({', '.join(details)} in {result.elapsed:.2f}s)"


def _run_single_module(module: str, cwd: Path) -> ModuleResult:
    cmd = [sys.executable, "-B", "-m", "unittest", module]
    t0 = time.monotonic()
    completed = subprocess.run(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.monotonic() - t0
    tests_run, skipped, failures, errors, xfail, xpass = parse_unittest_summary(completed.stderr)
    return ModuleResult(
        module=module,
        returncode=completed.returncode,
        elapsed=elapsed,
        tests_run=tests_run,
        skipped=skipped,
        failures=failures,
        errors=errors,
        expected_failures=xfail,
        unexpected_successes=xpass,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def run_modules_parallel(
    modules: Sequence[str],
    *,
    jobs: int,
    cwd: Path,
    path_map: dict[str, Path] | None = None,
) -> int:
    """Run test modules concurrently in isolated unittest subprocesses."""
    ordered = order_modules(modules, cwd, path_map)
    if not ordered:
        sys.stderr.write("No Python test modules discovered.\n")
        return 1

    parallel_modules = [mod for mod in ordered if mod not in _ISOLATED_TIMING_MODULES]
    isolated_modules = [mod for mod in ordered if mod in _ISOLATED_TIMING_MODULES]
    workers = min(jobs, len(parallel_modules)) if parallel_modules else 1
    print_lock = threading.Lock()
    results: list[ModuleResult] = []
    wall_start = time.monotonic()

    def _report_result(res: ModuleResult) -> None:
        with print_lock:
            line = _format_module_line(res)
            if res.returncode == 0:
                print(line, flush=True)
            else:
                sys.stdout.flush()
                sys.stderr.write(f"{line}\n")
                if res.stdout:
                    sys.stderr.write(f"--- stdout ({res.module}) ---\n{res.stdout}")
                    if not res.stdout.endswith("\n"):
                        sys.stderr.write("\n")
                if res.stderr:
                    sys.stderr.write(f"--- stderr ({res.module}) ---\n{res.stderr}")
                    if not res.stderr.endswith("\n"):
                        sys.stderr.write("\n")
                sys.stderr.write(f"--- end {res.module} ---\n")
                sys.stderr.flush()

    if parallel_modules:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_module = {executor.submit(_run_single_module, mod, cwd): mod for mod in parallel_modules}
            for future in as_completed(future_to_module):
                res = future.result()
                results.append(res)
                _report_result(res)

    for mod in isolated_modules:
        res = _run_single_module(mod, cwd)
        results.append(res)
        _report_result(res)

    wall_elapsed = time.monotonic() - wall_start
    total_tests = sum(r.tests_run for r in results)
    total_skipped = sum(r.skipped for r in results)
    total_failures = sum(r.failures for r in results)
    total_errors = sum(r.errors for r in results)
    total_xfail = sum(r.expected_failures for r in results)
    total_xpass = sum(r.unexpected_successes for r in results)
    failed_modules = sorted(r.module for r in results if r.returncode != 0)

    slowest = sorted(results, key=lambda r: (-r.elapsed, r.module))[:10]
    print("\nSlowest test modules", flush=True)
    print("-" * 70, flush=True)
    for r in slowest:
        print(f"{r.elapsed:6.3f}s    {r.module} ({r.tests_run} tests)", flush=True)
    print("-" * 70, flush=True)
    print(
        f"Ran {total_tests} tests across {len(results)} modules in {wall_elapsed:.3f}s (jobs={workers})",
        flush=True,
    )

    extras: list[str] = []
    if failed_modules:
        extras.append(f"failed_modules={len(failed_modules)}")
    if total_failures:
        extras.append(f"failures={total_failures}")
    if total_errors:
        extras.append(f"errors={total_errors}")
    if total_skipped:
        extras.append(f"skipped={total_skipped}")
    if total_xfail:
        extras.append(f"expected failures={total_xfail}")
    if total_xpass:
        extras.append(f"unexpected successes={total_xpass}")
    suffix = f" ({', '.join(extras)})" if extras else ""

    if failed_modules:
        print(f"\nFAILED{suffix}: {', '.join(failed_modules)}", flush=True)
        return 1
    print(f"\nOK{suffix}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Select and run Python CI tests.")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        help="Parallel worker count (default: CI_TEST_JOBS or min(cpu_count, 8); 1 runs serial unittest).",
    )
    parser.add_argument(
        "--start-dir",
        default=None,
        help="Directory to discover test modules in (default: tests).",
    )
    parser.add_argument(
        "--pattern",
        default="test_*.py",
        help="Filename pattern for test module discovery (default: test_*.py).",
    )
    parser.add_argument(
        "modules",
        nargs="*",
        help="Optional explicit test module names to run instead of auto-selection.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    try:
        jobs = resolve_jobs(ns.jobs)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    repo_root = Path(__file__).resolve().parents[1]
    if ns.start_dir is not None:
        start_dir = Path(ns.start_dir).resolve()
    else:
        cwd_tests = Path("tests")
        start_dir = cwd_tests.resolve() if cwd_tests.is_dir() else (repo_root / "tests").resolve()

    if ns.modules:
        modules = list(ns.modules)
        if ns.start_dir is not None:
            base_dir = start_dir.parent if (start_dir / "__init__.py").is_file() else start_dir
        else:
            base_dir = Path.cwd().resolve()
        path_map: dict[str, Path] = {}
        serial_args = tuple(modules)
    elif ns.start_dir is None and focused(
        os.getenv("GITHUB_EVENT_NAME", ""),
        os.getenv("PR_BASE", ""),
        os.getenv("PR_HEAD", ""),
    ):
        print("Running guidance and client contract tests", flush=True)
        modules = list(GUIDANCE_TESTS)
        base_dir = start_dir.parent if (start_dir / "__init__.py").is_file() else repo_root
        path_map = {}
        serial_args = GUIDANCE_TESTS
    else:
        print("Running full Python discovery", flush=True)
        discovered, base_dir = discover_test_modules(start_dir, ns.pattern)
        modules = [mod for mod, _ in discovered]
        path_map = dict(discovered)
        serial_args = ("discover", "-s", str(start_dir), "-t", str(base_dir), "-p", ns.pattern)

    if jobs == 1:
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", *serial_args, "--durations", "10"],
            cwd=str(base_dir),
        )
        return completed.returncode

    return run_modules_parallel(modules, jobs=jobs, cwd=base_dir, path_map=path_map)


if __name__ == "__main__":
    raise SystemExit(main())
