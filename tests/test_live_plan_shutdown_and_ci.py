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
import selectors
import signal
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

    def test_shutdown_wakes_a_blocked_selector(self) -> None:
        polling = threading.Event()
        woke = threading.Event()

        class ObservedSelector(selectors.DefaultSelector):
            def select(self, timeout=None):
                if timeout == 15.0:
                    polling.set()
                ready = super().select(timeout)
                if any(key.data == "wakeup" for key, _ in ready):
                    woke.set()
                return ready

        with ThreadedHTTPServer(
            ("127.0.0.1", 0), LivePlanRequestHandler, self.state_dir, ASSETS_DIR,
        ) as server, patch("scripts.live_plan.selectors.DefaultSelector", ObservedSelector):
            thread = threading.Thread(target=server.serve_forever, args=(15.0,), daemon=True)
            thread.start()
            self.assertTrue(polling.wait(timeout=5), "server never entered the long poll")
            closer = threading.Thread(target=server.shutdown, daemon=True)
            closer.start()
            self.assertTrue(woke.wait(timeout=5), "wakeup socket did not release the selector")
            thread.join(timeout=5)
            closer.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(closer.is_alive())
            self.assertTrue(server.stop_event.is_set())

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

            def call_shutdown() -> None:
                barrier.wait(timeout=5)
                server.shutdown()

            with ThreadPoolExecutor(max_workers=4) as pool:
                calls = [pool.submit(call_shutdown) for _ in range(4)]
                for call in calls:
                    call.result(timeout=5)

            # Repeated calls after the loop exits must be harmless.
            server.shutdown()
            server.shutdown()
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
            server1.shutdown()
            with patch("scripts.live_plan.selectors.DefaultSelector") as selector:
                server1.serve_forever(poll_interval=5.0)
                selector.assert_not_called()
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
            thread.start()
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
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

            # Shutdown + server_close must unblock serve_forever and drain all SSE waiters.
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

            self.assertFalse(thread.is_alive())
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

    def test_concurrent_shutdown_and_server_close_during_selector_registration_and_entry(self) -> None:
        # 1. Deterministic race: pause inside selector.register() while another thread
        #    calls shutdown() followed immediately by server_close().
        real_selector_cls = selectors.DefaultSelector
        entered_register = threading.Event()
        release_register = threading.Event()
        register_calls = 0

        class PausingSelector(real_selector_cls):
            def register(self, fileobj, events, data=None):
                nonlocal register_calls
                register_calls += 1
                if register_calls == 1:
                    entered_register.set()
                    release_register.wait(timeout=2.0)
                return super().register(fileobj, events, data=data)

        errors: list[BaseException] = []
        server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )

        def run_server() -> None:
            try:
                server.serve_forever(poll_interval=2.0)
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)

        with patch("scripts.live_plan.selectors.DefaultSelector", PausingSelector):
            thread = threading.Thread(target=run_server, daemon=True)
            thread.start()
            self.assertTrue(entered_register.wait(timeout=2.0))

            closed = threading.Event()

            def shutdown_and_close() -> None:
                server.shutdown()
                server.server_close()
                closed.set()

            closer = threading.Thread(target=shutdown_and_close, daemon=True)
            closer.start()
            time.sleep(0.02)
            release_register.set()

            closer.join(timeout=3.0)
            thread.join(timeout=3.0)
            self.assertFalse(closer.is_alive())
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(closed.is_set())
            self.assertEqual(server.socket.fileno(), -1)
            self.assertIsNone(server.stop_event.wakeup_sock)

        # 2. Stress loop across shutdown()+server_close(), direct server_close(),
        #    and concurrent shutdown() || server_close() right as serve_forever() starts.
        for idx in range(24):
            srv = ThreadedHTTPServer(
                ("127.0.0.1", 0),
                LivePlanRequestHandler,
                self.state_dir,
                ASSETS_DIR,
            )
            loop_errors: list[BaseException] = []

            def _serve(s: ThreadedHTTPServer = srv, errs: list[BaseException] = loop_errors) -> None:
                try:
                    s.serve_forever(poll_interval=2.0)
                except BaseException as exc:  # pragma: no cover - asserted empty
                    errs.append(exc)

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            mode = idx % 3
            if idx % 2 == 1:
                time.sleep(0.001)
            if mode == 0:
                srv.shutdown()
                srv.server_close()
            elif mode == 1:
                srv.server_close()
            else:
                t_sh = threading.Thread(target=srv.shutdown, daemon=True)
                t_cl = threading.Thread(target=srv.server_close, daemon=True)
                t_sh.start()
                t_cl.start()
                t_sh.join(timeout=3.0)
                t_cl.join(timeout=3.0)
                self.assertFalse(t_sh.is_alive())
                self.assertFalse(t_cl.is_alive())
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(loop_errors, [], f"iteration {idx} (mode={mode}) raised {loop_errors!r}")
            self.assertEqual(srv.socket.fileno(), -1)
            self.assertIsNone(srv.stop_event.wakeup_sock)

    def test_serving_thread_server_close_from_service_actions_in_fallback_and_wakeup_modes(self) -> None:
        for use_fallback in (True, False):
            with self.subTest(use_fallback=use_fallback):
                class ClosingServer(ThreadedHTTPServer):
                    def service_actions(self) -> None:
                        self.server_close()

                server = ClosingServer(
                    ("127.0.0.1", 0),
                    LivePlanRequestHandler,
                    self.state_dir,
                    ASSETS_DIR,
                )
                if use_fallback:
                    old_stop = server.stop_event
                    server.stop_event = threading.Event()
                    old_stop.close()

                port = server.server_address[1]
                errors: list[BaseException] = []

                def run() -> None:
                    try:
                        server.serve_forever(poll_interval=5.0)
                    except BaseException as exc:  # pragma: no cover - asserted empty
                        errors.append(exc)

                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                try:
                    # One request triggers _handle_request_noblock() followed by service_actions(),
                    # which invokes server_close() on the serving thread without external shutdown().
                    self.assertEqual(_http_get(port, "/"), 200)
                    thread.join(timeout=2.0)

                    self.assertFalse(
                        thread.is_alive(),
                        f"serve_forever() hung after serving-thread server_close() (fallback={use_fallback})",
                    )
                    self.assertEqual(errors, [])
                    self.assertEqual(server.socket.fileno(), -1)
                    with self.assertRaises(OSError):
                        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                            pass
                finally:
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
        cwd: Path = REPO_ROOT,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("CI_TEST_JOBS", None)
        env.pop("PYTHONPATH", None)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [sys.executable, "-B", CI_TESTS_SCRIPT, *args],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    def test_discovery_keeps_project_imports_and_relative_fixtures(self) -> None:
        self._write_module(self.root, "project_helper.py", "VALUE = 'root'\n")
        (self.root / "fixture.txt").write_text("root", encoding="utf-8")
        self._write_module(self.root / "suite", "test_project.py", """\
import pathlib, project_helper, unittest
class Project(unittest.TestCase):
    def test_project(self):
        self.assertEqual(pathlib.Path('fixture.txt').read_text(), project_helper.VALUE)
""")
        for jobs in ("1", "2"):
            with self.subTest(jobs=jobs):
                result = self._run_ci_tests("--start-dir", "suite", "--jobs", jobs, cwd=self.root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Ran 1 test", result.stdout + result.stderr)

    @unittest.skipIf(os.name == "nt", "creating symlinks may require privileges")
    def test_discovery_runs_symlink_by_its_discovered_name(self) -> None:
        suite = self.root / "suite"
        target = self._write_module(suite / "support", "test_shared.py", """\
import unittest
class Linked(unittest.TestCase):
    def test_name(self):
        self.assertEqual(__name__, 'test_api')
""")
        (suite / "test_api.py").symlink_to(target)
        for jobs in ("1", "2"):
            with self.subTest(jobs=jobs):
                result = self._run_ci_tests("--start-dir", str(suite), "--jobs", jobs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Ran 1 test", result.stdout + result.stderr)

    def test_parallel_runner_passes_and_reports_exact_counts(self) -> None:
        suite = self._make_passing_suite()

        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[PASS] test_alpha (2 tests", proc.stdout)
        self.assertIn("[PASS] test_beta (3 tests", proc.stdout)
        self.assertIn("[PASS] test_gamma (2 tests, skipped=1", proc.stdout)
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
        self.assertIn("[PASS] test_alpha", proc.stdout)
        self.assertIn("[PASS] test_beta", proc.stdout)
        self.assertIn("[FAIL] test_broken", proc.stderr)
        self.assertIn("CAPTURED_STDOUT_MARKER_B26", proc.stderr)
        self.assertIn("expected_marker_b26", proc.stderr)
        self.assertIn("Ran 8 tests across 4 modules", proc.stdout)
        self.assertIn("FAILED", proc.stdout)
        self.assertIn("test_broken", proc.stdout)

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

        def fake_run(module: str, cwd: Path, **_kwargs: object) -> ci_tests.ModuleResult:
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

    def test_nested_package_with_failing_load_tests_fails_in_parallel_mode(self) -> None:
        suite = self._make_passing_suite()
        subpkg = suite / "nested_pkg"
        self._write_module(
            subpkg,
            "__init__.py",
            """import unittest
def load_tests(loader, tests, pattern):
    def boom():
        raise AssertionError("NESTED_LOAD_TESTS_FAILURE_B26")
    return unittest.TestSuite([unittest.FunctionTestCase(boom)])
""",
        )
        for jobs in ("1", "2"):
            with self.subTest(jobs=jobs):
                proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", jobs)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("NESTED_LOAD_TESTS_FAILURE_B26", proc.stderr)

    def test_broken_nested_package_init_fails_in_parallel_mode(self) -> None:
        suite = self._make_passing_suite()
        subpkg = suite / "broken_pkg"
        self._write_module(
            subpkg,
            "__init__.py",
            'raise RuntimeError("BROKEN_SUBPKG_INIT_B26")\n',
        )
        for jobs in ("1", "2"):
            with self.subTest(jobs=jobs):
                proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", jobs)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("BROKEN_SUBPKG_INIT_B26", proc.stderr)

    def test_empty_module_import_skiptest_sibling_import_and_expected_failure_parity(self) -> None:
        suite = self.root / "edge_suite"
        self._write_module(suite, "__init__.py", "")
        self._write_module(suite, "sibling_helper.py", "MAGIC = 4242\n")
        self._write_module(suite, "test_empty.py", "# helper module with zero tests\n")
        self._write_module(
            suite,
            "test_skip_import.py",
            'import unittest\nraise unittest.SkipTest("IMPORT_SKIP_B26")\n',
        )
        self._write_module(
            suite,
            "test_sibling.py",
            """import unittest
import sibling_helper
class SiblingTest(unittest.TestCase):
    def test_value(self):
        self.assertEqual(sibling_helper.MAGIC, 4242)
""",
        )
        self._write_module(
            suite,
            "test_xfail.py",
            """import unittest
class ExpectedFailureTest(unittest.TestCase):
    @unittest.expectedFailure
    def test_expected(self):
        self.assertEqual(1, 2)
""",
        )

        # Serial (--jobs 1) must preserve base sibling-import behavior (no -t override).
        proc_serial = self._run_ci_tests("--start-dir", str(suite), "--jobs", "1")
        self.assertEqual(proc_serial.returncode, 0, proc_serial.stderr)
        self.assertIn("Ran 3 tests in", proc_serial.stderr)
        self.assertIn("OK (skipped=1, expected failures=1)", proc_serial.stderr)

        # Parallel (--jobs 4) must match native unittest discover exit code and counts.
        proc_par = self._run_ci_tests("--start-dir", str(suite), "--jobs", "4")
        self.assertEqual(proc_par.returncode, 0, f"stdout:\n{proc_par.stdout}\nstderr:\n{proc_par.stderr}")
        combined = proc_par.stdout + proc_par.stderr
        self.assertIn("Ran 3 tests", combined)
        self.assertIn("OK (skipped=1, expected failures=1)", combined)
        self.assertNotIn("failures=1, expected failures=1", combined)

        # Without import-time SkipTest, empty + sibling + expectedFailure run in parallel mode.
        (suite / "test_skip_import.py").unlink()
        proc_par_only = self._run_ci_tests("--start-dir", str(suite), "--jobs", "4")
        self.assertEqual(
            proc_par_only.returncode,
            0,
            f"stdout:\n{proc_par_only.stdout}\nstderr:\n{proc_par_only.stderr}",
        )
        self.assertIn("Ran 2 tests across 2 modules", proc_par_only.stdout)
        self.assertIn("OK (expected failures=1)", proc_par_only.stdout)
        self.assertNotIn(", failures=", proc_par_only.stdout)

    def test_star_imported_load_tests_and_setupclass_skip_all_match_native_discover(self) -> None:
        # 1. Star-imported load_tests (from tests.shared_scenarios import *) must match native discover.
        proj = self.root / "star_proj"
        suite = proj / "tests"
        self._write_module(suite, "__init__.py", "")
        self._write_module(
            suite,
            "shared_scenarios.py",
            """import unittest
def load_tests(loader, tests, pattern):
    out = unittest.TestSuite([tests])
    if pattern == "test_*.py":
        def failing_scenario():
            raise AssertionError("STAR_IMPORTED_LOAD_TESTS_B26")
        out.addTest(unittest.FunctionTestCase(failing_scenario))
    return out
""",
        )
        self._write_module(
            suite,
            "test_star.py",
            """import unittest
from tests.shared_scenarios import *
class RegularTest(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)
""",
        )
        for jobs in ("1", "2"):
            with self.subTest(case="star_load_tests", jobs=jobs):
                proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", jobs, cwd=proj)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("STAR_IMPORTED_LOAD_TESTS_B26", proc.stderr)
                self.assertIn("Ran 2 tests in", proc.stderr)

        # 2. setUpClass raising SkipTest skips all tests and exits 0 (never exit 5).
        skip_suite = self.root / "setupclass_skip_suite"
        self._write_module(
            skip_suite,
            "test_skip_class.py",
            """import unittest
class AllSkipped(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("skip entire class")
    def test_a(self):
        self.fail("must not run")
""",
        )
        for jobs in ("1", "2"):
            with self.subTest(case="setupclass_skip_all", jobs=jobs):
                proc = self._run_ci_tests("--start-dir", str(skip_suite), "--jobs", jobs)
                self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
                self.assertIn("OK (skipped=1)", proc.stdout + proc.stderr)

    def test_root_level_module_and_helper_cannot_shadow_start_dir_in_parallel_mode(self) -> None:
        # 1. Passing root-level test_api.py must NOT shadow failing tests/test_api.py.
        proj1 = self.root / "shadow_test_proj"
        suite1 = proj1 / "tests"
        markers1 = proj1 / "markers"
        markers1.mkdir(parents=True)
        self._write_module(suite1, "__init__.py", "")
        self._write_module(
            proj1,
            "test_api.py",
            f"""import pathlib, unittest
class RootApiTest(unittest.TestCase):
    def test_root(self):
        pathlib.Path({str(markers1 / "root_ran.txt")!r}).write_text("root", encoding="utf-8")
        self.assertTrue(True)
""",
        )
        self._write_module(
            suite1,
            "test_api.py",
            f"""import pathlib, unittest
class TestsApiTest(unittest.TestCase):
    def test_real(self):
        pathlib.Path({str(markers1 / "tests_ran.txt")!r}).write_text("tests", encoding="utf-8")
        self.fail("TESTS_API_FAILURE_B26")
""",
        )
        self._write_module(
            suite1,
            "test_other.py",
            """import unittest
class OtherTest(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
""",
        )

        # Confirm probe certifies parallel mode (no serial fallback) and parallel run runs tests/test_api.py.
        discovered, _, requires_serial = ci_tests.discover_test_modules(suite1, "test_*.py", proj1)
        self.assertFalse(requires_serial)
        self.assertEqual({m for m, _ in discovered}, {"test_api", "test_other"})

        proc1 = self._run_ci_tests("--start-dir", str(suite1), "--jobs", "2", cwd=proj1)
        self.assertNotEqual(proc1.returncode, 0)
        self.assertIn("TESTS_API_FAILURE_B26", proc1.stderr)
        self.assertIn("[PASS] test_other", proc1.stdout)
        self.assertTrue((markers1 / "tests_ran.txt").exists(), "tests/test_api.py did not execute")
        self.assertFalse((markers1 / "root_ran.txt").exists(), "root test_api.py shadowed tests/test_api.py")

        # 2. Root-level helper_mod.py must NOT shadow tests/helper_mod.py imported by tests/test_uses_helper.py.
        proj2 = self.root / "shadow_helper_proj"
        suite2 = proj2 / "tests"
        self._write_module(suite2, "__init__.py", "")
        self._write_module(proj2, "helper_mod.py", 'SOURCE = "root"\n')
        self._write_module(suite2, "helper_mod.py", 'SOURCE = "tests"\n')
        self._write_module(
            suite2,
            "test_uses_helper.py",
            """import unittest
import helper_mod
class UsesHelperTest(unittest.TestCase):
    def test_helper_origin(self):
        self.assertEqual(helper_mod.SOURCE, "root", "EXPECTED_TESTS_HELPER_FAIL_B26")
""",
        )
        self._write_module(
            suite2,
            "test_peer.py",
            """import unittest
class PeerTest(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
""",
        )

        # Native discover imports tests/helper_mod.py (SOURCE == "tests"), so asserting "root" MUST fail.
        discovered2, _, requires_serial2 = ci_tests.discover_test_modules(suite2, "test_*.py", proj2)
        self.assertFalse(requires_serial2)
        self.assertEqual({m for m, _ in discovered2}, {"test_uses_helper", "test_peer"})
        for jobs in ("1", "2"):
            with self.subTest(case="shadow_helper", jobs=jobs):
                proc2 = self._run_ci_tests("--start-dir", str(suite2), "--jobs", jobs, cwd=proj2)
                self.assertNotEqual(proc2.returncode, 0)
                self.assertIn("EXPECTED_TESTS_HELPER_FAIL_B26", proc2.stderr)

    def test_all_empty_modules_matches_unittest_no_tests_exit_code(self) -> None:
        suite = self.root / "only_empty_suite"
        self._write_module(suite, "test_empty_only.py", "# no tests\n")
        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "2")
        self.assertEqual(proc.returncode, 5)

    def test_flat_module_with_load_tests_falls_back_cleanly(self) -> None:
        suite = self.root / "flat_load_tests_suite"
        self._write_module(
            suite,
            "test_custom_loader.py",
            """import unittest
def load_tests(loader, tests, pattern):
    def check_pattern():
        assert pattern == "test_*.py", f"Unexpected pattern: {pattern!r}"
    return unittest.TestSuite([unittest.FunctionTestCase(check_pattern)])
""",
        )
        proc = self._run_ci_tests("--start-dir", str(suite), "--jobs", "2")
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Ran 1 test in", proc.stderr)

    @unittest.skipUnless(os.name == "posix", "POSIX worker process groups")
    def test_runner_sigterm_stops_grandchild_holding_output_pipes(self) -> None:
        import fcntl

        marker = self.root / "ready"
        suite = self.root / "suite"
        child = f"""\
import fcntl, os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(marker)!r}, "w") as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    marker.write(str(os.getpid()))
    marker.flush()
    time.sleep(10)
"""
        self._write_module(suite, "test_spawn.py", f"""\
import subprocess, sys, unittest
class Spawn(unittest.TestCase):
    def test_spawn(self):
        subprocess.run([sys.executable, "-c", {child!r}], check=True)
""")
        with subprocess.Popen(
            [sys.executable, "-B", CI_TESTS_SCRIPT, "--start-dir", str(suite), "--jobs", "2"],
            cwd=self.root, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as runner:
            try:
                deadline = time.monotonic() + 5
                while not (marker.exists() and marker.stat().st_size):
                    self.assertIsNone(runner.poll())
                    self.assertLess(time.monotonic(), deadline, "child never became ready")
                    time.sleep(0.02)
                runner.terminate()
                self.assertEqual(runner.wait(timeout=5), 128 + signal.SIGTERM)
                # A dead process may still be awaiting reaping in a container.
                # Its exclusive lock must already be released.
                with marker.open() as ready:
                    fcntl.flock(ready, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                if runner.poll() is None:
                    os.killpg(runner.pid, signal.SIGKILL)

    def _make_sleeping_suite(self, marker_dir: Path) -> Path:
        suite = self.root / f"sleep_suite_{marker_dir.name}"
        self._write_module(suite, "__init__.py", "")
        template = """import os, pathlib, time, unittest
MARKER = pathlib.Path({marker!r})
class SleepTest(unittest.TestCase):
    def test_sleep(self):
        MARKER.write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(15.0)
"""
        for idx in range(1, 5):
            self._write_module(
                suite,
                f"test_sleep_{idx}.py",
                template.format(marker=str(marker_dir / f"worker_{idx}.pid")),
            )
        return suite

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @unittest.skipIf(os.name == "nt", "POSIX process-group signal semantics")
    def test_process_group_sigint_cancels_queued_and_reaps_active_workers(self) -> None:
        markers = self.root / "sigint_markers"
        markers.mkdir()
        suite = self._make_sleeping_suite(markers)

        env = os.environ.copy()
        env.pop("CI_TEST_JOBS", None)
        proc = subprocess.Popen(
            [sys.executable, "-B", CI_TESTS_SCRIPT, "--start-dir", str(suite), "--jobs", "2"],
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if len(list(markers.glob("*.pid"))) >= 2:
                    break
                time.sleep(0.02)
            started = sorted(markers.glob("*.pid"))
            self.assertEqual(len(started), 2, "Expected 2 active workers before SIGINT")
            pids = [int(p.read_text(encoding="utf-8").strip()) for p in started]

            t0 = time.monotonic()
            os.killpg(proc.pid, signal.SIGINT)
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertNotEqual(rc, 0)
            self.assertLess(elapsed, 3.0, f"SIGINT cancellation took too long: {elapsed:.2f}s")

            # Brief settle to confirm no queued modules were launched afterward.
            time.sleep(0.2)
            all_started = sorted(markers.glob("*.pid"))
            self.assertEqual(
                len(all_started),
                2,
                f"Queued modules launched after SIGINT: {[p.name for p in all_started]}",
            )
            for pid in pids:
                self.assertFalse(self._pid_alive(pid), f"Worker PID {pid} survived SIGINT")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    @unittest.skipIf(os.name == "nt", "POSIX SIGTERM semantics")
    def test_sigterm_terminates_and_reaps_active_workers_without_launching_queued(self) -> None:
        markers = self.root / "sigterm_markers"
        markers.mkdir()
        suite = self._make_sleeping_suite(markers)

        env = os.environ.copy()
        env.pop("CI_TEST_JOBS", None)
        proc = subprocess.Popen(
            [sys.executable, "-B", CI_TESTS_SCRIPT, "--start-dir", str(suite), "--jobs", "2"],
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if len(list(markers.glob("*.pid"))) >= 2:
                    break
                time.sleep(0.02)
            started = sorted(markers.glob("*.pid"))
            self.assertEqual(len(started), 2, "Expected 2 active workers before SIGTERM")
            pids = [int(p.read_text(encoding="utf-8").strip()) for p in started]

            # Send SIGTERM ONLY to the runner process (not the process group).
            t0 = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
            self.assertNotEqual(rc, 0)
            self.assertLess(elapsed, 3.0, f"SIGTERM cancellation took too long: {elapsed:.2f}s")

            # Active child processes must already be terminated & reaped when runner exits.
            for pid in pids:
                self.assertFalse(self._pid_alive(pid), f"Worker PID {pid} survived SIGTERM")
            time.sleep(0.2)
            all_started = sorted(markers.glob("*.pid"))
            self.assertEqual(
                len(all_started),
                2,
                f"Queued modules launched after SIGTERM: {[p.name for p in all_started]}",
            )
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
