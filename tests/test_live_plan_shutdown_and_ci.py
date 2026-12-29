"""Focused tests for instant ThreadedHTTPServer shutdown and parallel CI runner."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import gc
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import ci_tests
from scripts.live_plan import (
    LivePlanRequestHandler,
    ThreadedHTTPServer,
    publish,
)

ASSETS_DIR = str(REPO_ROOT / "assets" / "dashboard")
CI_TESTS_SCRIPT = str(REPO_ROOT / "scripts" / "ci_tests.py")


def _sample_proposal() -> dict:
    return {
        "schemaVersion": 2,
        "taskId": "task-shutdown-test",
        "objective": "Verify instant shutdown with active HTTP and SSE traffic",
        "status": "planning",
        "executionMode": "first-step",
        "nextStepId": "step-1",
        "changeSummary": "Initial shutdown test plan",
        "steps": [
            {
                "id": "step-1",
                "title": "Verify shutdown",
                "status": "pending",
                "dependsOn": [],
                "check": "Server exits cleanly",
                "evidence": [],
            }
        ],
    }


def _http_get(port: int, path: str = "/") -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


class TestThreadedHTTPServerShutdown(unittest.TestCase):
    """Verify instant wakeup shutdown, edge-case ordering, fallback, and zero leaks."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="live_plan_shutdown_")
        self.state_dir = os.path.join(self._tmp.name, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.input_file = os.path.join(self._tmp.name, "proposal.json")

    def tearDown(self) -> None:
        gc.collect()
        self._tmp.cleanup()

    def _publish_initial(self) -> dict:
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(_sample_proposal(), f)
        return publish(
            self.state_dir,
            self.input_file,
            expected_revision=0,
            authorization_note="Initialize shutdown test plan",
        )

    def test_shutdown_completes_under_50ms_without_waiting_for_poll_interval(self) -> None:
        # Default poll_interval=0.5 previously burned ~500 ms on every shutdown.
        for poll_interval in (0.5, 5.0):
            with self.subTest(poll_interval=poll_interval):
                server = ThreadedHTTPServer(
                    ("127.0.0.1", 0),
                    LivePlanRequestHandler,
                    self.state_dir,
                    ASSETS_DIR,
                )
                port = server.server_address[1]
                thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": poll_interval},
                    daemon=True,
                )
                thread.start()
                try:
                    # Confirm serve_forever() has entered the accept loop.
                    self.assertEqual(_http_get(port, "/"), 200)
                    t0 = time.perf_counter()
                    server.shutdown()
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    thread.join(timeout=2.0)
                    self.assertFalse(thread.is_alive())
                    self.assertTrue(server.stop_event.is_set())
                    self.assertLess(
                        elapsed_ms,
                        50.0,
                        f"shutdown() took {elapsed_ms:.2f} ms (poll_interval={poll_interval})",
                    )
                finally:
                    server.server_close()
                    thread.join(timeout=2.0)

    def test_repeated_shutdown_sequential_and_concurrent(self) -> None:
        server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertEqual(_http_get(port, "/"), 200)

            # Concurrent shutdown() calls while serving must all unblock cleanly.
            barrier = threading.Barrier(4)

            def call_shutdown() -> float:
                barrier.wait()
                t0 = time.perf_counter()
                server.shutdown()
                return (time.perf_counter() - t0) * 1000.0

            with ThreadPoolExecutor(max_workers=4) as pool:
                latencies = list(pool.map(lambda _: call_shutdown(), range(4)))
            self.assertTrue(all(ms < 50.0 for ms in latencies), f"Unexpected latencies: {latencies}")

            # Calling shutdown() again after serve_forever() has exited must be a fast no-op.
            t0 = time.perf_counter()
            server.shutdown()
            server.shutdown()
            self.assertLess((time.perf_counter() - t0) * 1000.0, 50.0)
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
        finally:
            server.server_close()
            thread.join(timeout=2.0)

    def test_shutdown_before_serve_forever_same_thread_and_cross_thread(self) -> None:
        # 1. Same-thread: shutdown() before serve_forever() must not deadlock,
        #    and the subsequent serve_forever() must exit immediately.
        server1 = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        try:
            t0 = time.perf_counter()
            server1.shutdown()
            server1.serve_forever(poll_interval=5.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 50.0)
        finally:
            server1.server_close()

        # 2. Cross-thread: shutdown() before serve_forever() starts on worker thread.
        server2 = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        try:
            server2.shutdown()
            thread = threading.Thread(
                target=server2.serve_forever,
                kwargs={"poll_interval": 5.0},
                daemon=True,
            )
            t0 = time.perf_counter()
            thread.start()
            thread.join(timeout=2.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertFalse(thread.is_alive())
            self.assertLess(elapsed_ms, 50.0)
        finally:
            server2.server_close()

    def test_fallback_when_wakeup_socket_unavailable(self) -> None:
        server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        old_stop = server.stop_event
        # Simulate Windows / restricted environment without socketpair wakeup_sock.
        server.stop_event = threading.Event()
        old_stop.close()

        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        try:
            self.assertEqual(_http_get(port, "/"), 200)
            server.shutdown()
            server.shutdown()
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
            self.assertTrue(server.stop_event.is_set())
        finally:
            server.server_close()
            thread.join(timeout=2.0)

        # Shutdown before serve_forever() on the fallback path also returns immediately.
        server2 = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        old_stop2 = server2.stop_event
        server2.stop_event = threading.Event()
        old_stop2.close()
        try:
            server2.shutdown()
            server2.serve_forever(poll_interval=5.0)
        finally:
            server2.server_close()

    def test_concurrent_http_and_sse_connections_during_shutdown(self) -> None:
        self._publish_initial()
        server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        sse_sockets: list[socket.socket] = []
        keepalive_conns: list[http.client.HTTPConnection] = []
        try:
            # Open 3 active SSE clients and wait until they are streaming.
            for _ in range(3):
                sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                sock.sendall(
                    f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii")
                )
                sock.settimeout(3.0)
                buf = b""
                while b"event: plan" not in buf or not buf.endswith(b"\n\n"):
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                self.assertIn(b"event: plan", buf)
                sse_sockets.append(sock)

            # Open 3 HTTP/1.1 keep-alive connections sitting idle between requests.
            for _ in range(3):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                conn.request("GET", "/api/plan", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                resp.read()
                keepalive_conns.append(conn)

            self.assertEqual(server._sse_waiters, 3)

            # Shutdown + server_close must unblock serve_forever and drain all SSE waiters rapidly.
            t0 = time.perf_counter()
            server.shutdown()
            shutdown_ms = (time.perf_counter() - t0) * 1000.0
            server.server_close()
            total_ms = (time.perf_counter() - t0) * 1000.0
            thread.join(timeout=2.0)

            self.assertFalse(thread.is_alive())
            self.assertLess(shutdown_ms, 50.0, f"shutdown() took {shutdown_ms:.2f} ms")
            self.assertLess(total_ms, 500.0, f"shutdown+close took {total_ms:.2f} ms")
            self.assertEqual(server._sse_waiters, 0)
            self.assertEqual(len(server._active_sse_sockets), 0)
        finally:
            for conn in keepalive_conns:
                conn.close()
            for sock in sse_sockets:
                sock.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class TestParallelCIRunner(unittest.TestCase):
    """Verify scripts/ci_tests.py parallel execution, failure propagation, and CLI options."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ci_tests_runner_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_module(self, suite_dir: Path, name: str, body: str) -> Path:
        suite_dir.mkdir(parents=True, exist_ok=True)
        path = suite_dir / name
        path.write_text(body, encoding="utf-8")
        return path

    def _make_passing_suite(self) -> Path:
        suite = self.root / "passing_suite"
        self._write_module(suite, "__init__.py", "")
        self._write_module(
            suite,
            "test_alpha.py",
            """import unittest
class AlphaTest(unittest.TestCase):
    def test_one(self): self.assertEqual(1 + 1, 2)
    def test_two(self): self.assertTrue(True)
""",
        )
        self._write_module(
            suite,
            "test_beta.py",
            """import unittest
class BetaTest(unittest.TestCase):
    def test_a(self): self.assertEqual(2 * 2, 4)
    def test_b(self): self.assertEqual(3 * 3, 9)
    def test_c(self): self.assertEqual(4 * 4, 16)
""",
        )
        self._write_module(
            suite,
            "test_gamma.py",
            """import unittest
class GammaTest(unittest.TestCase):
    def test_pass(self): self.assertTrue(True)
    @unittest.skip("intentional skip")
    def test_skip(self): pass
""",
        )
        return suite

    def _run_ci_tests(
        self,
        *args: str,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("CI_TEST_JOBS", None)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [sys.executable, "-B", CI_TESTS_SCRIPT, *args],
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    def test_parallel_runner_passes_and_reports_exact_counts(self) -> None:
        suite = self._make_passing_suite()

        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[PASS] passing_suite.test_alpha (2 tests", proc.stdout)
        self.assertIn("[PASS] passing_suite.test_beta (3 tests", proc.stdout)
        self.assertIn("[PASS] passing_suite.test_gamma (2 tests, skipped=1", proc.stdout)
        self.assertIn("Ran 7 tests across 3 modules", proc.stdout)
        self.assertIn("(jobs=3)", proc.stdout)
        self.assertIn("OK (skipped=1)", proc.stdout)

        # Env var CI_TEST_JOBS sets worker count when --jobs is omitted.
        proc_env = self._run_ci_tests(
            "--start-dir",
            str(suite),
            env_overrides={"CI_TEST_JOBS": "2"},
        )
        self.assertEqual(proc_env.returncode, 0, proc_env.stderr)
        self.assertIn("Ran 7 tests across 3 modules", proc_env.stdout)
        self.assertIn("(jobs=2)", proc_env.stdout)

    def test_parallel_runner_executes_modules_concurrently(self) -> None:
        suite = self.root / "concurrent_suite"
        marker_dir = self.root / "markers"
        marker_dir.mkdir()
        self._write_module(suite, "__init__.py", "")
        template = """import pathlib, time, unittest
MARKER_DIR = pathlib.Path({marker_dir!r})
class ConcurrentTest(unittest.TestCase):
    def test_rendezvous(self):
        (MARKER_DIR / {mine!r}).write_text("ready", encoding="utf-8")
        peer = MARKER_DIR / {peer!r}
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if peer.exists():
                return
            time.sleep(0.01)
        self.fail("Peer module did not run concurrently")
"""
        self._write_module(
            suite,
            "test_worker_a.py",
            template.format(marker_dir=str(marker_dir), mine="a.ready", peer="b.ready"),
        )
        self._write_module(
            suite,
            "test_worker_b.py",
            template.format(marker_dir=str(marker_dir), mine="b.ready", peer="a.ready"),
        )

        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "2")
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Ran 2 tests across 2 modules", proc.stdout)

    def test_parallel_runner_propagates_single_module_failure_and_output(self) -> None:
        suite = self._make_passing_suite()
        self._write_module(
            suite,
            "test_broken.py",
            """import unittest
class BrokenTest(unittest.TestCase):
    def test_boom(self):
        print("CAPTURED_STDOUT_MARKER_B26", flush=True)
        self.assertEqual("actual", "expected_marker_b26")
""",
        )

        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "4")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("[PASS] passing_suite.test_alpha", proc.stdout)
        self.assertIn("[PASS] passing_suite.test_beta", proc.stdout)
        self.assertIn("[FAIL] passing_suite.test_broken", proc.stderr)
        self.assertIn("CAPTURED_STDOUT_MARKER_B26", proc.stderr)
        self.assertIn("expected_marker_b26", proc.stderr)
        self.assertIn("Ran 8 tests across 4 modules", proc.stdout)
        self.assertIn("FAILED", proc.stdout)
        self.assertIn("passing_suite.test_broken", proc.stdout)

    def test_serial_jobs_1_fallback_passes_and_propagates_failure(self) -> None:
        suite = self._make_passing_suite()

        proc_ok = self._run_ci_tests("--start-dir", str(suite), "--jobs", "1")
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertIn("Ran 7 tests in", proc_ok.stderr)
        self.assertIn("OK (skipped=1)", proc_ok.stderr)
        self.assertNotIn("across 3 modules", proc_ok.stdout)

        self._write_module(
            suite,
            "test_serial_fail.py",
            """import unittest
class SerialFailTest(unittest.TestCase):
    def test_fail(self):
        self.fail("SERIAL_FAILURE_MARKER_B26")
""",
        )
        proc_fail = self._run_ci_tests("--start-dir", str(suite), "--jobs", "1")
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn("SERIAL_FAILURE_MARKER_B26", proc_fail.stderr)

    def test_resolve_jobs_and_invalid_cli_options(self) -> None:
        self.assertEqual(ci_tests.resolve_jobs(4, "2"), 4)
        self.assertEqual(ci_tests.resolve_jobs(None, "3"), 3)
        self.assertEqual(ci_tests.resolve_jobs(None, "  "), ci_tests.default_jobs())
        self.assertGreaterEqual(ci_tests.default_jobs(), 1)
        self.assertLessEqual(ci_tests.default_jobs(), 8)

        for bad_cli in (0, -1):
            with self.assertRaises(ValueError):
                ci_tests.resolve_jobs(bad_cli, None)
        for bad_env in ("0", "-3", "not-an-int"):
            with self.assertRaises(ValueError):
                ci_tests.resolve_jobs(None, bad_env)

        proc_bad = self._run_ci_tests("--jobs", "0")
        self.assertEqual(proc_bad.returncode, 2)
        self.assertIn("--jobs must be a positive integer", proc_bad.stderr)

    def test_order_modules_schedules_heaviest_first(self) -> None:
        suite = self.root / "ordering_suite"
        small = self._write_module(suite, "test_small.py", "x = 1\n")
        large = self._write_module(suite, "test_large.py", "# " + ("a" * 5000) + "\n")
        ordered = ci_tests.order_modules(
            ["test_small", "test_large"],
            suite,
            {"test_small": small, "test_large": large},
        )
        self.assertEqual(ordered, ["test_large", "test_small"])

    def test_focused_guidance_mode_preserves_scope_selection(self) -> None:
        with (
            patch.object(ci_tests, "focused", return_value=True),
            patch.object(ci_tests, "run_modules_parallel", return_value=0) as mock_parallel,
            redirect_stdout(io.StringIO()),
        ):
            rc = ci_tests.main(["--jobs", "4"])
            self.assertEqual(rc, 0)
            mock_parallel.assert_called_once()
            called_modules = mock_parallel.call_args.args[0]
            self.assertEqual(tuple(called_modules), ci_tests.GUIDANCE_TESTS)
            self.assertEqual(mock_parallel.call_args.kwargs["jobs"], 4)

    def test_timing_sensitive_modules_run_after_parallel_pool(self) -> None:
        order: list[str] = []

        def fake_run(module: str, cwd: Path) -> ci_tests.ModuleResult:
            order.append(module)
            return ci_tests.ModuleResult(
                module=module,
                returncode=0,
                elapsed=0.01,
                tests_run=1,
                skipped=0,
                failures=0,
                errors=0,
                expected_failures=0,
                unexpected_successes=0,
                stdout="",
                stderr="Ran 1 test in 0.01s\n\nOK\n",
            )

        with (
            patch.object(ci_tests, "_run_single_module", side_effect=fake_run),
            redirect_stdout(io.StringIO()),
        ):
            rc = ci_tests.run_modules_parallel(
                [
                    "tests.test_lock_contention_perf_parity",
                    "tests.test_ci_scope",
                    "tests.test_service_measurements",
                ],
                jobs=4,
                cwd=REPO_ROOT,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(order[0], "tests.test_ci_scope")
        self.assertEqual(
            set(order[1:]),
            {"tests.test_lock_contention_perf_parity", "tests.test_service_measurements"},
        )

    def test_dockerfile_compiles_bytecode_and_preserves_no_runtime_writes(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("uv sync --frozen --no-dev --no-editable --compile-bytecode", dockerfile)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", dockerfile)


if __name__ == "__main__":
    unittest.main()
