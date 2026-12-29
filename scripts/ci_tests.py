"""Select and run the Python checks for the merge commit checked out by CI."""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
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
    "test_service_admin",
    "test_service_reviews",
    "test_service_acceptance",
    "test_service_interop",
    "test_live_plan",
    "test_service_availability",
    "test_service_packaging",
    "test_db_indexes_and_scans",
})

# Modules with tight wall-clock / multi-process scheduling assertions run
# isolated after the parallel pool drains so sibling workers never cause jitter.
_ISOLATED_TIMING_MODULES = frozenset({
    "test_lock_contention_perf_parity",
    "test_service_measurements",
})

_RAN_RE = re.compile(r"^Ran (\d+) tests? in ([0-9.]+)s$", re.MULTILINE)
_SKIPPED_RE = re.compile(r"\bskipped=(\d+)")
_FAILURES_RE = re.compile(r"(?<!expected )\bfailures=(\d+)")
_ERRORS_RE = re.compile(r"\berrors=(\d+)")
_XFAIL_RE = re.compile(r"\bexpected failures=(\d+)")
_XPASS_RE = re.compile(r"\bunexpected successes=(\d+)")

# Lightweight probe executed via the real unittest.TestLoader().discover().
# Any load_tests hook (including star-imported or dynamic), discovery error,
# nested package, import-time SkipTest, zero-test suite, or per-module count
# mismatch sets requires_serial=True so native unittest discover runs verbatim.
_DISCOVERY_PROBE = """
import contextlib, fnmatch, io, json, os, sys, unittest

start_dir, pattern = sys.argv[1], sys.argv[2]
real_start = os.path.realpath(start_dir)
start_name = os.path.basename(real_start)

def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")

with contextlib.redirect_stdout(io.StringIO()):
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir, pattern=pattern)

if loader.errors:
    emit({"requires_serial": True, "modules": []})
    sys.exit(0)

# Any loaded module inside start_dir (or under its package prefix) with a
# load_tests attribute, or any nested subpackage inside start_dir, requires
# native serial unittest discover.
prefix = real_start + os.sep
pkg_prefix = start_name + "."
for name, mod in list(sys.modules.items()):
    if mod is None:
        continue
    mod_file = getattr(mod, "__file__", None)
    real_file = os.path.realpath(mod_file) if mod_file else ""
    in_start = bool(real_file) and real_file.startswith(prefix)
    if in_start or name == start_name or name.startswith(pkg_prefix):
        if getattr(mod, "load_tests", None) is not None:
            emit({"requires_serial": True, "modules": []})
            sys.exit(0)
    if in_start and hasattr(mod, "__path__") and os.path.dirname(real_file) != real_start:
        emit({"requires_serial": True, "modules": []})
        sys.exit(0)

# Direct flat files matching pattern in start_dir.
flat_paths = {}
try:
    for entry in os.scandir(real_start):
        if entry.is_file() and entry.name.endswith(".py") and fnmatch.fnmatch(entry.name, pattern):
            stem = entry.name[:-3]
            if stem.isidentifier():
                flat_paths[stem] = os.path.realpath(entry.path)
except OSError:
    emit({"requires_serial": True, "modules": []})
    sys.exit(0)

if len({name.lower() for name in flat_paths}) != len(flat_paths):
    emit({"requires_serial": True, "modules": []})
    sys.exit(0)

def iter_cases(node):
    for item in node:
        if isinstance(item, unittest.TestSuite):
            yield from iter_cases(item)
        else:
            yield item

cases = list(iter_cases(suite))
if not cases:
    emit({"requires_serial": True, "modules": []})
    sys.exit(0)

mod_counts = {}
for case in cases:
    cls = type(case)
    if isinstance(case, unittest.loader._FailedTest) or cls.__name__ in ("_FailedTest", "_ErrorHolder", "ModuleSkipped"):
        emit({"requires_serial": True, "modules": []})
        sys.exit(0)
    mod_name = cls.__module__
    if mod_name not in flat_paths:
        emit({"requires_serial": True, "modules": []})
        sys.exit(0)
    mod_obj = sys.modules.get(mod_name)
    mod_file = getattr(mod_obj, "__file__", None) if mod_obj is not None else None
    real_mod_file = os.path.realpath(mod_file) if mod_file else ""
    if (
        not real_mod_file
        or real_mod_file != flat_paths[mod_name]
        or not real_mod_file.startswith(prefix)
        or not fnmatch.fnmatch(os.path.basename(real_mod_file), pattern)
    ):
        emit({"requires_serial": True, "modules": []})
        sys.exit(0)
    mod_counts[mod_name] = mod_counts.get(mod_name, 0) + 1

# Verify exact mathematical equivalence on the already-discovered module objects
# (never re-resolving via sys.path so root-level files cannot shadow start_dir).
verify_loader = unittest.TestLoader()
reloaded_total = 0
for mod_name, expected_cnt in mod_counts.items():
    direct_cnt = verify_loader.loadTestsFromModule(sys.modules[mod_name]).countTestCases()
    if direct_cnt != expected_cnt:
        emit({"requires_serial": True, "modules": []})
        sys.exit(0)
    reloaded_total += direct_cnt

if reloaded_total != len(cases):
    emit({"requires_serial": True, "modules": []})
    sys.exit(0)

modules = [{"name": name, "path": flat_paths[name]} for name in sorted(mod_counts)]
emit({"requires_serial": False, "modules": modules})
""".strip()


class _Terminated(BaseException):
    """Raised in main thread on SIGTERM so parallel workers are cleanly reaped."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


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


def _module_leaf(module: str) -> str:
    return module.rsplit(".", 1)[-1]


def _resolve_base_dir(start_path: Path, top_level_dir: str | Path | None = None) -> Path:
    if top_level_dir is not None:
        return Path(top_level_dir).resolve()
    is_pkg = (start_path / "__init__.py").is_file() and start_path.name.isidentifier()
    return start_path.parent if is_pkg else start_path


def _close_proc_pipes(proc: subprocess.Popen[str]) -> None:
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def discover_test_modules(
    start_dir: str | Path = "tests",
    pattern: str = "test_*.py",
    top_level_dir: str | Path | None = None,
) -> tuple[list[tuple[str, Path]], Path, bool]:
    """Probe real unittest.TestLoader().discover() to decide parallel vs serial safely."""
    start_path = Path(start_dir).resolve()
    if not start_path.is_dir():
        raise FileNotFoundError(f"Test directory not found: {start_path}")

    base_dir = _resolve_base_dir(start_path, top_level_dir)
    prev_sigterm = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        def _handle_sigterm(signum: int, _frame: object) -> None:
            raise _Terminated(signum)

        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True
        except (ValueError, OSError):
            installed_sigterm = False

    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _DISCOVERY_PROBE, str(start_path), pattern],
        cwd=str(base_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, _stderr = proc.communicate()
    except BaseException:
        _terminate_and_reap_procs([proc], grace_s=1.0)
        raise
    finally:
        _close_proc_pipes(proc)
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass

    if proc.returncode != 0:
        return [], base_dir, True
    try:
        payload = json.loads(stdout.strip())
    except (ValueError, TypeError):
        return [], base_dir, True

    requires_serial = bool(payload.get("requires_serial", True))
    raw_modules = payload.get("modules", [])
    if requires_serial or not isinstance(raw_modules, list) or not raw_modules:
        return [], base_dir, True

    discovered = [(str(item["name"]), Path(str(item["path"]))) for item in raw_modules]
    return discovered, base_dir, False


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
            0 if _module_leaf(mod) in _PRIORITY_SLOW_MODULES else 1,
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
    passed = result.returncode == 0
    status = "PASS" if passed else "FAIL"
    details = [f"{result.tests_run} tests"]
    if not passed:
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


def _terminate_and_reap_procs(procs: Sequence[subprocess.Popen[str]], grace_s: float = 1.0) -> None:
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + grace_s
    for proc in procs:
        if proc.poll() is not None:
            continue
        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    for proc in procs:
        try:
            proc.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _run_single_module(
    module: str,
    cwd: Path,
    *,
    discover_dir: Path | None = None,
    filename: str | None = None,
    cancel_event: threading.Event | None = None,
    proc_lock: threading.Lock | None = None,
    active_procs: set[subprocess.Popen[str]] | None = None,
) -> ModuleResult | None:
    if discover_dir is not None and filename is not None:
        cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(discover_dir), "-p", filename]
    else:
        cmd = [sys.executable, "-B", "-m", "unittest", module]
    t0 = time.monotonic()
    if proc_lock is not None:
        with proc_lock:
            if cancel_event is not None and cancel_event.is_set():
                return None
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if active_procs is not None:
                active_procs.add(proc)
    else:
        if cancel_event is not None and cancel_event.is_set():
            return None
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    try:
        stdout, stderr = proc.communicate()
    except BaseException:
        _terminate_and_reap_procs([proc], grace_s=1.0)
        raise
    finally:
        _close_proc_pipes(proc)
        if proc_lock is not None and active_procs is not None:
            with proc_lock:
                active_procs.discard(proc)

    elapsed = time.monotonic() - t0
    tests_run, skipped, failures, errors, xfail, xpass = parse_unittest_summary(stderr)
    return ModuleResult(
        module=module,
        returncode=proc.returncode if proc.returncode is not None else 1,
        elapsed=elapsed,
        tests_run=tests_run,
        skipped=skipped,
        failures=failures,
        errors=errors,
        expected_failures=xfail,
        unexpected_successes=xpass,
        stdout=stdout,
        stderr=stderr,
    )


def run_modules_parallel(
    modules: Sequence[str],
    *,
    jobs: int,
    cwd: Path,
    path_map: dict[str, Path] | None = None,
    discover_dir: Path | None = None,
) -> int:
    """Run test modules concurrently in isolated unittest subprocesses."""
    ordered = order_modules(modules, cwd, path_map)
    if not ordered:
        sys.stderr.write("No Python test modules discovered.\n")
        return 5

    lookup = path_map or {}
    parallel_modules = [mod for mod in ordered if _module_leaf(mod) not in _ISOLATED_TIMING_MODULES]
    isolated_modules = [mod for mod in ordered if _module_leaf(mod) in _ISOLATED_TIMING_MODULES]
    workers = min(jobs, len(parallel_modules)) if parallel_modules else 1

    print_lock = threading.Lock()
    proc_lock = threading.Lock()
    cancel_event = threading.Event()
    cancelled = [False]
    in_cleanup = [False]
    active_procs: set[subprocess.Popen[str]] = set()
    results: list[ModuleResult] = []
    wall_start = time.monotonic()

    def _report_result(res: ModuleResult) -> None:
        if cancelled[0] or cancel_event.is_set():
            return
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

    def _run_target(mod: str) -> ModuleResult | None:
        if cancelled[0] or cancel_event.is_set():
            return None
        if discover_dir is not None and mod in lookup:
            return _run_single_module(
                mod,
                cwd,
                discover_dir=discover_dir,
                filename=lookup[mod].name,
                cancel_event=cancel_event,
                proc_lock=proc_lock,
                active_procs=active_procs,
            )
        return _run_single_module(
            mod,
            cwd,
            cancel_event=cancel_event,
            proc_lock=proc_lock,
            active_procs=active_procs,
        )

    def _abort_all(executor: ThreadPoolExecutor | None) -> None:
        in_cleanup[0] = True
        cancelled[0] = True
        with proc_lock:
            cancel_event.set()
            running = list(active_procs)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        _terminate_and_reap_procs(running, grace_s=1.0)
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        with proc_lock:
            stragglers = list(active_procs)
        if stragglers:
            _terminate_and_reap_procs(stragglers, grace_s=0.5)
            with proc_lock:
                active_procs.clear()

    prev_sigint = None
    installed_sigint = False
    prev_sigterm = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread():
        if hasattr(signal, "SIGINT"):
            def _handle_sigint(signum: int, _frame: object) -> None:
                cancelled[0] = True
                if not in_cleanup[0]:
                    raise KeyboardInterrupt()

            try:
                prev_sigint = signal.signal(signal.SIGINT, _handle_sigint)
                installed_sigint = True
            except (ValueError, OSError):
                installed_sigint = False

        if hasattr(signal, "SIGTERM"):
            def _handle_sigterm(signum: int, _frame: object) -> None:
                cancelled[0] = True
                if not in_cleanup[0]:
                    raise _Terminated(signum)

            try:
                prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
                installed_sigterm = True
            except (ValueError, OSError):
                installed_sigterm = False

    executor: ThreadPoolExecutor | None = None
    try:
        if parallel_modules:
            executor = ThreadPoolExecutor(max_workers=workers)
            pending = iter(parallel_modules)
            in_flight: dict[Future[ModuleResult | None], str] = {}

            def _submit_next() -> bool:
                if cancelled[0] or cancel_event.is_set():
                    return False
                try:
                    mod = next(pending)
                except StopIteration:
                    return False
                in_flight[executor.submit(_run_target, mod)] = mod
                return True

            for _ in range(workers):
                if not _submit_next():
                    break

            while in_flight:
                done, _ = wait(in_flight, timeout=0.1, return_when=FIRST_COMPLETED)
                if cancelled[0] or cancel_event.is_set():
                    _abort_all(executor)
                    return 128 + getattr(signal, "SIGINT", 2)
                for future in done:
                    in_flight.pop(future, None)
                    res = future.result()
                    if res is not None:
                        results.append(res)
                        _report_result(res)
                    if not cancelled[0] and not cancel_event.is_set():
                        _submit_next()

            executor.shutdown(wait=True)
            executor = None

        for mod in isolated_modules:
            if cancelled[0] or cancel_event.is_set():
                break
            res = _run_target(mod)
            if res is not None:
                results.append(res)
                _report_result(res)
    except KeyboardInterrupt:
        _abort_all(executor)
        return 128 + getattr(signal, "SIGINT", 2)
    except _Terminated as exc:
        _abort_all(executor)
        return 128 + exc.signum
    except BaseException:
        _abort_all(executor)
        raise
    finally:
        if installed_sigint and prev_sigint is not None:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
            except (ValueError, OSError):
                pass
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass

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


def _run_serial_unittest(
    serial_args: Sequence[str],
    *,
    cwd: Path,
    allow_exec: bool = False,
) -> int:
    cmd = [sys.executable, "-B", "-m", "unittest", *serial_args, "--durations", "10"]
    if allow_exec and os.name != "nt":
        if cwd.resolve() != Path.cwd().resolve():
            os.chdir(str(cwd))
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, cmd)

    prev_sigterm = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        def _handle_sigterm(signum: int, _frame: object) -> None:
            raise _Terminated(signum)

        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True
        except (ValueError, OSError):
            installed_sigterm = False

    proc = subprocess.Popen(cmd, cwd=str(cwd))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        _terminate_and_reap_procs([proc], grace_s=1.0)
        return 128 + getattr(signal, "SIGINT", 2)
    except _Terminated as exc:
        _terminate_and_reap_procs([proc], grace_s=1.0)
        return 128 + exc.signum
    except BaseException:
        _terminate_and_reap_procs([proc], grace_s=1.0)
        raise
    finally:
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass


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


def main(argv: Sequence[str] | None = None, *, allow_exec: bool = False) -> int:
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

    discover_dir: Path | None = None
    requires_serial = False

    if ns.modules:
        modules = list(ns.modules)
        base_dir = _resolve_base_dir(start_dir) if ns.start_dir is not None else Path.cwd().resolve()
        path_map: dict[str, Path] = {}
        serial_args: tuple[str, ...] = tuple(modules)
    elif ns.start_dir is None and focused(
        os.getenv("GITHUB_EVENT_NAME", ""),
        os.getenv("PR_BASE", ""),
        os.getenv("PR_HEAD", ""),
    ):
        print("Running guidance and client contract tests", flush=True)
        modules = list(GUIDANCE_TESTS)
        base_dir = _resolve_base_dir(start_dir) if (start_dir / "__init__.py").is_file() else repo_root
        path_map = {}
        serial_args = GUIDANCE_TESTS
    else:
        print("Running full Python discovery", flush=True)
        base_dir = _resolve_base_dir(start_dir)
        serial_args = ("discover", "-s", str(start_dir), "-p", ns.pattern)
        if jobs == 1:
            return _run_serial_unittest(serial_args, cwd=base_dir, allow_exec=allow_exec)
        try:
            discovered, base_dir, requires_serial = discover_test_modules(start_dir, ns.pattern)
        except KeyboardInterrupt:
            return 128 + getattr(signal, "SIGINT", 2)
        except _Terminated as exc:
            return 128 + exc.signum
        modules = [mod for mod, _ in discovered]
        path_map = dict(discovered)
        discover_dir = start_dir

    if jobs == 1 or requires_serial:
        return _run_serial_unittest(serial_args, cwd=base_dir, allow_exec=allow_exec)

    return run_modules_parallel(
        modules,
        jobs=jobs,
        cwd=base_dir,
        path_map=path_map,
        discover_dir=discover_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main(allow_exec=True))
