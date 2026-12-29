#!/usr/bin/env python3
"""Focused tests for event-driven SSE push, negative corrupt-state cache,
fd/shutdown hygiene, watcher fallbacks, Linux inotify parsing, and lazy CLI imports."""
from __future__ import annotations

import gc
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scripts.live_plan as lp
from scripts.live_plan import (
    LivePlanRequestHandler,
    PlanValidationError,
    ThreadedHTTPServer,
    publish,
    recover,
)

ASSETS_DIR = str(REPO_ROOT / "assets" / "dashboard")
LIVE_PLAN_SCRIPT = str(REPO_ROOT / "scripts" / "live_plan.py")


def _sample_proposal(summary: str = "Initial push plan") -> dict:
    return {
        "schemaVersion": 2,
        "taskId": "task-sse-push",
        "objective": "Verify event-driven SSE push and negative corrupt cache",
        "status": "planning",
        "executionMode": "plan-only",
        "nextStepId": "step-1",
        "changeSummary": summary,
        "steps": [
            {
                "id": "step-1",
                "title": "Verify event delivery",
                "status": "pending",
                "dependsOn": [],
                "check": "Clients receive updates immediately",
                "evidence": [],
            }
        ],
    }


def _read_sse_event(response: http.client.HTTPResponse, timeout: float = 5.0) -> dict[str, str | None]:
    deadline = time.monotonic() + timeout
    event: dict[str, str | None] = {"event": None, "id": None, "data": ""}
    lines: list[str] = []
    while time.monotonic() < deadline:
        raw = response.fp.readline()
        if not raw:
            raise EOFError("SSE connection closed unexpectedly")
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if event["event"] or lines:
                event["data"] = "\n".join(lines)
                return event
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event["event"] = line[6:].strip()
        elif line.startswith("id:"):
            event["id"] = line[3:].strip()
        elif line.startswith("data:"):
            lines.append(line[5:].strip())
    raise TimeoutError("Timed out waiting for SSE event")


def _count_open_fds() -> int | None:
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return None


def _pack_inotify_event(wd: int, mask: int, cookie: int, name: bytes) -> bytes:
    if name:
        raw = name + b"\x00"
        pad = (-len(raw)) % 4
        raw += b"\x00" * pad
    else:
        raw = b""
    return struct.pack("=iIII", wd, mask, cookie, len(raw)) + raw


class _ServerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="live_plan_sse_push_")
        self.root = Path(self._tmp.name)
        self.state_dir = str(self.root / "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.canonical_path = os.path.join(self.state_dir, "live_plan.json")
        self.input_file = os.path.join(self._tmp.name, "proposal.json")
        self.server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        self.server.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5.0)
        gc.collect()
        self._tmp.cleanup()

    def _write_proposal(self, summary: str = "Initial push plan") -> None:
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(_sample_proposal(summary), f)

    def _publish_initial(self, summary: str = "Initial push plan") -> dict:
        self._write_proposal(summary)
        return publish(
            self.state_dir,
            self.input_file,
            expected_revision=0,
            authorization_note="Initialize push test plan",
        )

    def _publish_update(self, current: dict, summary: str) -> dict:
        self._write_proposal(summary)
        return publish(
            self.state_dir,
            self.input_file,
            expected_revision=current["revision"],
            expected_generation=current["generation"],
        )

    def _open_sse(self) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        return conn, resp

    def _http_get(self, path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()


class TestEventDrivenSsePush(_ServerTestBase):
    """Verify sub-50ms push transitions, zero idle polls, race safety, and heartbeat parity."""

    def _read_all_concurrent(
        self,
        clients: list[tuple[http.client.HTTPConnection, http.client.HTTPResponse]],
        timeout: float = 3.0,
    ) -> list[tuple[dict[str, str | None], float]]:
        results: list[tuple[dict[str, str | None], float] | None] = [None] * len(clients)
        errors: list[BaseException] = []

        def worker(idx: int, resp: http.client.HTTPResponse) -> None:
            try:
                ev = _read_sse_event(resp, timeout=timeout)
                results[idx] = (ev, time.perf_counter())
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(i, resp), daemon=True)
            for i, (_, resp) in enumerate(clients)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=timeout + 1.0)
        self.assertEqual(errors, [])
        out: list[tuple[dict[str, str | None], float]] = []
        for item in results:
            self.assertIsNotNone(item)
            assert item is not None
            out.append(item)
        return out

    def test_instant_sse_push_transitions_across_multiple_clients(self) -> None:
        clients = [self._open_sse() for _ in range(4)]
        try:
            # 0. Initial connect with missing file -> state-error on all 4 clients
            initial = self._read_all_concurrent(clients)
            for ev, _ in initial:
                self.assertEqual(ev["event"], "state-error")

            event_driven = sys.platform != "win32" and self.server._is_sse_watcher_active()
            if sys.platform != "win32":
                self.assertTrue(event_driven, "Expected native kqueue/inotify watcher on POSIX")

            # 1. missing -> created (publish rev 1)
            res1 = self._publish_initial("Transition 1: created")
            t_commit = time.perf_counter()
            got1 = self._read_all_concurrent(clients)
            for ev, t_done in got1:
                self.assertEqual(ev["event"], "plan")
                self.assertEqual(json.loads(ev["data"] or ""), res1)
                if event_driven:
                    self.assertLess((t_done - t_commit) * 1000.0, 50.0)

            # 2. publish rev 1 -> rev 2
            res2 = self._publish_update(res1, "Transition 2: publish rev 2")
            t_commit = time.perf_counter()
            got2 = self._read_all_concurrent(clients)
            for ev, t_done in got2:
                self.assertEqual(ev["event"], "plan")
                self.assertEqual(json.loads(ev["data"] or ""), res2)
                if event_driven:
                    self.assertLess((t_done - t_commit) * 1000.0, 50.0)

            # 3. corrupt live_plan.json -> state-error
            with open(self.canonical_path, "wb") as f:
                f.write(b"{broken-corrupt-json")
            t_commit = time.perf_counter()
            got_err = self._read_all_concurrent(clients)
            for ev, t_done in got_err:
                self.assertEqual(ev["event"], "state-error")
                if event_driven:
                    self.assertLess((t_done - t_commit) * 1000.0, 50.0)

            # 4. recover -> fresh generation rev 1 plan
            self._write_proposal("Transition 4: recovered")
            rec = recover(self.state_dir, self.input_file, recovery_note="Recovered cleanly")
            t_commit = time.perf_counter()
            got_rec = self._read_all_concurrent(clients)
            expected_rec = {k: v for k, v in rec.items() if k != "_corruptBackup"}
            for ev, t_done in got_rec:
                self.assertEqual(ev["event"], "plan")
                self.assertEqual(json.loads(ev["data"] or ""), expected_rec)
                if event_driven:
                    self.assertLess((t_done - t_commit) * 1000.0, 50.0)

            # 5. delete live_plan.json -> state-error
            os.unlink(self.canonical_path)
            t_commit = time.perf_counter()
            got_del = self._read_all_concurrent(clients)
            for ev, t_done in got_del:
                self.assertEqual(ev["event"], "state-error")
                if event_driven:
                    self.assertLess((t_done - t_commit) * 1000.0, 50.0)
        finally:
            for conn, resp in clients:
                resp.close()
                conn.close()

    @unittest.skipIf(sys.platform == "win32", "Native event watcher is POSIX-only")
    def test_zero_idle_snapshot_reads_while_connected_and_idle(self) -> None:
        self._publish_initial()
        orig_get = self.server.get_published_snapshot
        count_lock = threading.Lock()
        counting = False
        idle_calls = 0

        def wrapped_get():
            nonlocal idle_calls
            if counting:
                with count_lock:
                    idle_calls += 1
            return orig_get()

        self.server.get_published_snapshot = wrapped_get  # type: ignore[method-assign]
        clients = [self._open_sse() for _ in range(5)]
        try:
            initial = self._read_all_concurrent(clients)
            for ev, _ in initial:
                self.assertEqual(ev["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            time.sleep(0.05)
            counting = True
            # Write an unrelated file inside state_dir as well; must not trigger idle polls.
            with open(os.path.join(self.state_dir, "unrelated.tmp"), "wb") as f:
                f.write(b"noise")
            time.sleep(1.1)
            counting = False
            self.assertEqual(self.server._sse_waiters, 5)
            self.assertEqual(idle_calls, 0, f"Expected 0 idle snapshot reads, observed {idle_calls}")
        finally:
            for conn, resp in clients:
                resp.close()
                conn.close()

    def test_publish_racing_with_subscribe_is_never_missed(self) -> None:
        res1 = self._publish_initial("Rev 1 before race")
        orig_subscribe = self.server._subscribe_sse
        raced = threading.Event()
        rev2_holder: list[dict] = []

        def racing_subscribe(notifier):
            active = orig_subscribe(notifier)
            if not raced.is_set():
                raced.set()
                # Publish right after watch registration, before handler reads snapshot.
                rev2_holder.append(self._publish_update(res1, "Rev 2 during registration"))
            return active

        self.server._subscribe_sse = racing_subscribe  # type: ignore[method-assign]
        conn, resp = self._open_sse()
        try:
            ev = _read_sse_event(resp, timeout=2.0)
            self.assertEqual(ev["event"], "plan")
            payload = json.loads(ev["data"] or "")
            if payload["revision"] == 1:
                # If rev 1 was already read first, rev 2 must arrive immediately via pending wakeup.
                ev2 = _read_sse_event(resp, timeout=1.0)
                self.assertEqual(ev2["event"], "plan")
                payload = json.loads(ev2["data"] or "")
            self.assertEqual(payload, rev2_holder[0])
        finally:
            resp.close()
            conn.close()

    def test_heartbeat_keepalive_comment_remains_intact(self) -> None:
        self._publish_initial()
        with patch.object(lp, "_SSE_HEARTBEAT_INTERVAL_S", 0.15):
            conn, resp = self._open_sse()
            try:
                ev1 = _read_sse_event(resp, timeout=2.0)
                self.assertEqual(ev1["event"], "plan")

                saw_heartbeat = False
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    raw = resp.fp.readline()
                    if not raw:
                        break
                    if raw.strip() == b": heartbeat":
                        saw_heartbeat = True
                        break
                self.assertTrue(saw_heartbeat, "Expected periodic ': heartbeat' SSE comment")
            finally:
                resp.close()
                conn.close()


class TestWatcherFallbacksAndLinuxInotify(_ServerTestBase):
    """Verify poll_hook parity, watcher-init-failure fallback, dir recreation, and Linux inotify."""

    def test_poll_hook_fallback_parity(self) -> None:
        res1 = self._publish_initial("Poll hook init")
        ticks = 0
        reached = threading.Event()

        def hook() -> None:
            nonlocal ticks
            ticks += 1
            if ticks >= 2:
                reached.set()

        self.server.poll_hook = hook
        conn, resp = self._open_sse()
        try:
            ev1 = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev1["event"], "plan")
            self.assertEqual(json.loads(ev1["data"] or ""), res1)
            self.assertFalse(self.server._is_sse_watcher_active())
            self.assertTrue(reached.wait(timeout=2.5), "poll_hook must fire on fallback ticks")

            res2 = self._publish_update(res1, "Poll hook update")
            ev2 = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev2["event"], "plan")
            self.assertEqual(json.loads(ev2["data"] or ""), res2)
        finally:
            resp.close()
            conn.close()

    def test_forced_watcher_init_failure_fallback_parity(self) -> None:
        res1 = self._publish_initial("Init failure fallback")
        for side_effect in (OSError("simulated EMFILE"), lambda *_: None):
            with self.subTest(side_effect=repr(side_effect)):
                with patch.object(lp, "_create_dir_watcher", side_effect=side_effect):
                    conn, resp = self._open_sse()
                    try:
                        ev1 = _read_sse_event(resp, timeout=3.0)
                        self.assertEqual(ev1["event"], "plan")
                        self.assertEqual(json.loads(ev1["data"] or ""), res1)
                        self.assertFalse(self.server._is_sse_watcher_active())

                        res1 = self._publish_update(res1, f"Update under fallback {side_effect!r}")
                        ev2 = _read_sse_event(resp, timeout=3.0)
                        self.assertEqual(ev2["event"], "plan")
                        self.assertEqual(json.loads(ev2["data"] or ""), res1)
                    finally:
                        resp.close()
                        conn.close()

    @unittest.skipIf(sys.platform == "win32", "Directory deletion while watched is POSIX-specific")
    def test_state_dir_deleted_and_recreated_falls_back_cleanly(self) -> None:
        self._publish_initial("Before dir delete")
        conn, resp = self._open_sse()
        try:
            ev1 = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev1["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            # Remove state_dir completely -> watcher degrades, client gets state-error
            shutil.rmtree(self.state_dir)
            ev_err = _read_sse_event(resp, timeout=2.0)
            self.assertEqual(ev_err["event"], "state-error")

            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and self.server._is_sse_watcher_active():
                time.sleep(0.01)
            self.assertFalse(self.server._is_sse_watcher_active())

            # Recreate state_dir and publish -> connected client recovers via polling fallback
            os.makedirs(self.state_dir, exist_ok=True)
            res_new = self._publish_initial("Recreated state dir plan")
            ev_new = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev_new["event"], "plan")
            self.assertEqual(json.loads(ev_new["data"] or ""), res_new)
        finally:
            resp.close()
            conn.close()

    def test_linux_inotify_event_parser_and_init_failure_cleanup(self) -> None:
        # 1. Atomic move, close-write, delete, attrib, moved_from on live_plan.json -> immediate
        for mask in (
            lp._IN_MOVED_TO,
            lp._IN_MOVED_FROM,
            lp._IN_CLOSE_WRITE,
            lp._IN_DELETE,
            lp._IN_ATTRIB,
        ):
            buf = _pack_inotify_event(1, mask, 0, b"live_plan.json")
            self.assertEqual(lp._parse_inotify_events(buf), (False, True, False))

        # 2. IN_CREATE / IN_MODIFY on live_plan.json -> coalesce
        for mask in (lp._IN_CREATE, lp._IN_MODIFY):
            buf = _pack_inotify_event(1, mask, 0, b"live_plan.json")
            self.assertEqual(lp._parse_inotify_events(buf), (False, False, True))

        # 3. Unrelated filenames (temp files, lock files) are ignored
        noise = (
            _pack_inotify_event(1, lp._IN_CREATE | lp._IN_CLOSE_WRITE, 0, b"live_plan.json.tmp.123.456")
            + _pack_inotify_event(1, lp._IN_MODIFY | lp._IN_ATTRIB, 0, b"live_plan.lock")
            + _pack_inotify_event(1, lp._IN_DELETE, 0, b"other.txt")
        )
        self.assertEqual(lp._parse_inotify_events(noise), (False, False, False))

        # 4. Self invalidation events degrade watcher and notify immediately
        for mask in (lp._IN_DELETE_SELF, lp._IN_MOVE_SELF, lp._IN_IGNORED):
            buf = _pack_inotify_event(1, mask, 0, b"")
            self.assertEqual(lp._parse_inotify_events(buf), (True, True, False))

        # 5. Queue overflow triggers immediate resync without degrading
        buf = _pack_inotify_event(-1, lp._IN_Q_OVERFLOW, 0, b"")
        self.assertEqual(lp._parse_inotify_events(buf), (False, True, False))

        # 6. Multi-event buffer with temp noise + target IN_MOVED_TO + truncated tail
        mixed = (
            _pack_inotify_event(1, lp._IN_CREATE, 0, b"live_plan.json.tmp.1")
            + _pack_inotify_event(1, lp._IN_MOVED_TO, 7, b"live_plan.json")
            + b"\x01\x02\x03"
        )
        self.assertEqual(lp._parse_inotify_events(mixed), (False, True, False))

        # 7. Failed inotify_add_watch closes the initialized inotify_fd cleanly (no fd leak)
        r_dummy, w_dummy = os.pipe()
        os.close(w_dummy)
        fake_libc = MagicMock()
        fake_libc.inotify_init1.return_value = r_dummy
        fake_libc.inotify_add_watch.return_value = -1
        with patch("ctypes.CDLL", return_value=fake_libc), patch("ctypes.get_errno", return_value=28):
            with self.assertRaises(OSError):
                lp._InotifyDirWatcher(self.state_dir, lambda: None, lambda _: None)
        # r_dummy must have been closed by _InotifyDirWatcher.__init__ cleanup
        with self.assertRaises(OSError):
            os.fstat(r_dummy)


class TestFdHygieneAndInstantShutdown(unittest.TestCase):
    """Verify zero fd/socketpair leaks and <50ms shutdown with active SSE clients."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="live_plan_fd_hygiene_")
        self.state_dir = os.path.join(self._tmp.name, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.input_file = os.path.join(self._tmp.name, "proposal.json")
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(_sample_proposal("FD hygiene init"), f)
        self.cur = publish(
            self.state_dir,
            self.input_file,
            expected_revision=0,
            authorization_note="Initialize FD hygiene plan",
        )

    def tearDown(self) -> None:
        gc.collect()
        self._tmp.cleanup()

    def test_zero_fd_leaks_across_sse_connect_disconnect_cycles(self) -> None:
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
            # Warmup one cycle so lazy imports/caches settle before measuring fd baseline.
            c0 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            c0.request("GET", "/events", headers={"Host": f"127.0.0.1:{port}"})
            r0 = c0.getresponse()
            _read_sse_event(r0, timeout=3.0)
            r0.close()
            c0.close()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and server._sse_waiters > 0:
                time.sleep(0.01)
            gc.collect()
            baseline_fds = _count_open_fds()

            for cycle in range(8):
                burst: list[tuple[http.client.HTTPConnection, http.client.HTTPResponse]] = []
                for _ in range(3):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{port}"})
                    resp = conn.getresponse()
                    ev = _read_sse_event(resp, timeout=3.0)
                    self.assertEqual(ev["event"], "plan")
                    burst.append((conn, resp))
                with open(self.input_file, "w", encoding="utf-8") as f:
                    json.dump(_sample_proposal(f"Cycle {cycle}"), f)
                self.cur = publish(
                    self.state_dir,
                    self.input_file,
                    expected_revision=self.cur["revision"],
                    expected_generation=self.cur["generation"],
                )
                for _, resp in burst:
                    ev2 = _read_sse_event(resp, timeout=3.0)
                    self.assertEqual(ev2["event"], "plan")
                for conn, resp in burst:
                    resp.close()
                    conn.close()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and server._sse_waiters > 0:
                    time.sleep(0.01)
                self.assertEqual(server._sse_waiters, 0)
                self.assertFalse(server._is_sse_watcher_active())

            gc.collect()
            after_fds = _count_open_fds()
            if baseline_fds is not None and after_fds is not None:
                self.assertLessEqual(
                    after_fds,
                    baseline_fds,
                    f"FD leak detected across SSE cycles: baseline={baseline_fds}, after={after_fds}",
                )
        finally:
            server.stop_event.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

    def test_instant_shutdown_under_50ms_with_active_sse_clients_and_zero_fd_leaks(self) -> None:
        gc.collect()
        baseline_fds = _count_open_fds()

        server = ThreadedHTTPServer(
            ("127.0.0.1", 0),
            LivePlanRequestHandler,
            self.state_dir,
            ASSETS_DIR,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        sse_socks: list[socket.socket] = []
        try:
            for _ in range(5):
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
                sse_socks.append(sock)

            self.assertEqual(server._sse_waiters, 5)
            t0 = time.perf_counter()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertFalse(thread.is_alive())
            self.assertLess(elapsed_ms, 50.0, f"Shutdown with 5 active SSE clients took {elapsed_ms:.1f}ms")
            self.assertEqual(server._sse_waiters, 0)
            self.assertFalse(server._is_sse_watcher_active())
        finally:
            for sock in sse_socks:
                sock.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

        gc.collect()
        after_fds = _count_open_fds()
        if baseline_fds is not None and after_fds is not None:
            self.assertLessEqual(
                after_fds,
                baseline_fds,
                f"FD leak detected after server shutdown: baseline={baseline_fds}, after={after_fds}",
            )


@unittest.skipIf(sys.platform == "win32", "Negative stat_key cache is POSIX-only")
class TestNegativeStatKeyCorruptCache(_ServerTestBase):
    """Verify POSIX negative stat_key caching, exact error preservation, invalidation, and racy safety."""

    def test_negative_cache_hit_preserves_exact_error_and_avoids_reparse(self) -> None:
        # 1. Structurally valid JSON that fails schema validation (distinct error message)
        with open(self.canonical_path, "wb") as f:
            f.write(json.dumps({"schemaVersion": 2, "taskId": ""}).encode("utf-8"))
        st = os.lstat(self.canonical_path)
        settled_now = max(st.st_mtime_ns, st.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10

        with (
            patch.object(lp.time, "time_ns", return_value=settled_now),
            patch.object(lp, "_read_bounded_bytes", wraps=lp._read_bounded_bytes) as read_spy,
        ):
            with self.assertRaises(PlanValidationError) as first_exc:
                self.server.get_published_snapshot()
            expected_msg = str(first_exc.exception)
            self.assertEqual(read_spy.call_count, 1)
            self.assertIsNotNone(self.server._negative_snapshot_cache)
            assert self.server._negative_snapshot_cache is not None
            self.assertEqual(self.server._negative_snapshot_cache[0], self.canonical_path)
            self.assertEqual(self.server._negative_snapshot_cache[1], lp._stat_key(st))
            self.assertEqual(self.server._negative_snapshot_cache[2], "validation_error")
            self.assertEqual(self.server._negative_snapshot_cache[3], expected_msg)

            # Repeated direct calls hit negative cache without re-reading disk
            for _ in range(10):
                with self.assertRaises(PlanValidationError) as repeat_exc:
                    self.server.get_published_snapshot()
                self.assertEqual(str(repeat_exc.exception), expected_msg)
            self.assertEqual(read_spy.call_count, 1)

            # Repeated HTTP GET /api/plan calls return 500 without re-reading disk
            for _ in range(5):
                status, _ = self._http_get("/api/plan")
                self.assertEqual(status, 500)
            self.assertEqual(read_spy.call_count, 1)

    def test_negative_cache_invalidates_on_replace_fix_delete_and_symlink(self) -> None:
        with open(self.canonical_path, "wb") as f:
            f.write(b"{corrupt-syntax")
        st1 = os.lstat(self.canonical_path)
        settled_now = max(st1.st_mtime_ns, st1.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10

        with patch.object(lp.time, "time_ns", return_value=settled_now):
            with self.assertRaises(PlanValidationError) as exc1:
                self.server.get_published_snapshot()
            self.assertIn("corrupted or unreadable", str(exc1.exception))
            self.assertIsNotNone(self.server._negative_snapshot_cache)

            # Replace with schema-invalid JSON -> invalidates and updates cached error message
            tmp = os.path.join(self.state_dir, "replace_bad.tmp")
            with open(tmp, "wb") as f:
                f.write(json.dumps({"schemaVersion": 2}).encode("utf-8"))
            os.replace(tmp, self.canonical_path)
            st2 = os.lstat(self.canonical_path)
            settled_now2 = max(st2.st_mtime_ns, st2.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10

        with patch.object(lp.time, "time_ns", return_value=settled_now2):
            with self.assertRaises(PlanValidationError) as exc2:
                self.server.get_published_snapshot()
            self.assertNotEqual(str(exc2.exception), str(exc1.exception))

            # Fix via recover -> clears negative cache and serves 200 immediately
            self._write_proposal("Recovered from negative cache")
            rec = recover(self.state_dir, self.input_file, recovery_note="Fix corrupt state")
            expected = {k: v for k, v in rec.items() if k != "_corruptBackup"}
            status, body = self._http_get("/api/plan")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), expected)
            self.assertIsNone(self.server._negative_snapshot_cache)

        # Re-corrupt and prime negative cache, then delete -> 404 + cache cleared
        with open(self.canonical_path, "wb") as f:
            f.write(b"{corrupt-before-delete")
        st3 = os.lstat(self.canonical_path)
        with patch.object(lp.time, "time_ns", return_value=max(st3.st_mtime_ns, st3.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10):
            with self.assertRaises(PlanValidationError):
                self.server.get_published_snapshot()
            self.assertIsNotNone(self.server._negative_snapshot_cache)

        os.unlink(self.canonical_path)
        status, _ = self._http_get("/api/plan")
        self.assertEqual(status, 404)
        self.assertIsNone(self.server._negative_snapshot_cache)

        # Re-corrupt and prime negative cache, then replace with symlink -> 403 + cache cleared
        with open(self.canonical_path, "wb") as f:
            f.write(b"{corrupt-before-symlink")
        st4 = os.lstat(self.canonical_path)
        with patch.object(lp.time, "time_ns", return_value=max(st4.st_mtime_ns, st4.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10):
            with self.assertRaises(PlanValidationError):
                self.server.get_published_snapshot()
            self.assertIsNotNone(self.server._negative_snapshot_cache)

        target = os.path.join(self._tmp.name, "symlink_target.json")
        with open(target, "wb") as f:
            f.write(b"{corrupt-before-symlink")
        os.unlink(self.canonical_path)
        os.symlink(target, self.canonical_path)
        status, _ = self._http_get("/api/plan")
        self.assertEqual(status, 403)
        self.assertIsNone(self.server._negative_snapshot_cache)

    def test_negative_cache_racy_same_mtime_and_mid_read_mutation_safety(self) -> None:
        # 1. Freshly written corrupt file (inside racy-clean grace window) MUST NOT be cached
        res = self._publish_initial("Same-size valid payload")
        with open(self.canonical_path, "rb") as f:
            valid_bytes = f.read()
        corrupt_same_size = b"{" + (b"!" * (len(valid_bytes) - 1))
        self.assertEqual(len(corrupt_same_size), len(valid_bytes))

        with open(self.canonical_path, "wb") as f:
            f.write(corrupt_same_size)
        st = os.lstat(self.canonical_path)
        racy_key = lp._stat_key(st)

        # Force same-second / identical stat_key across in-place corrupt -> valid overwrite
        with patch.object(lp, "_stat_key", return_value=racy_key):
            with self.assertRaises(PlanValidationError):
                self.server.get_published_snapshot()
            self.assertIsNone(
                self.server._negative_snapshot_cache,
                "Must not cache validation error while file timestamp is in racy-clean window",
            )
            with open(self.canonical_path, "r+b") as f:
                f.write(valid_bytes)
            snap = self.server.get_published_snapshot()
            self.assertEqual(snap.data, res)

        # 2. Future mtime (clock skew) MUST NOT be cached
        with open(self.canonical_path, "wb") as f:
            f.write(b"{future-corrupt")
        st_fut = os.lstat(self.canonical_path)
        with patch.object(lp.time, "time_ns", return_value=st_fut.st_mtime_ns - 5_000_000_000):
            with self.assertRaises(PlanValidationError):
                self.server.get_published_snapshot()
            self.assertIsNone(self.server._negative_snapshot_cache)

        # 3. Post-read lstat change during corrupt read MUST NOT be cached
        with open(self.canonical_path, "wb") as f:
            f.write(b"{mutated-mid-read")
        st_mut = os.lstat(self.canonical_path)
        settled_now = max(st_mut.st_mtime_ns, st_mut.st_ctime_ns) + lp._NEGATIVE_CACHE_GRACE_NS * 10
        key_before = lp._stat_key(st_mut)
        key_after = (key_before[0], key_before[1], key_before[2] + 1, key_before[3], key_before[4] + 1, key_before[5])
        with (
            patch.object(lp.time, "time_ns", return_value=settled_now),
            patch.object(self.server, "_lstat_regular_snapshot", side_effect=[key_before, key_after]),
        ):
            with self.assertRaises(PlanValidationError):
                self.server.get_published_snapshot()
            self.assertIsNone(self.server._negative_snapshot_cache)


class TestLazyCliImportsAndCompatibility(unittest.TestCase):
    """Verify --help skips heavy imports while preserving all module-level attribute exports."""

    def test_cli_help_avoids_eager_heavy_imports(self) -> None:
        # 1. Direct CLI --help invocation works cleanly
        res = subprocess.run(
            [sys.executable, "-B", LIVE_PLAN_SCRIPT, "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=True,
        )
        self.assertIn("publish", res.stdout)
        self.assertIn("recover", res.stdout)
        self.assertIn("serve", res.stdout)

        # 2. Verify heavy modules are NOT imported during --help
        probe = (
            "import json, runpy, sys\n"
            f"sys.argv = [{LIVE_PLAN_SCRIPT!r}, '--help']\n"
            "try:\n"
            f"    runpy.run_path({LIVE_PLAN_SCRIPT!r}, run_name='__main__')\n"
            "except SystemExit as exc:\n"
            "    assert exc.code == 0, exc.code\n"
            "heavy = ['http.server', 'socketserver', 'adaptive_planning.core', 'adaptive_planning.types', 'dataclasses']\n"
            "loaded = [m for m in heavy if m in sys.modules]\n"
            "sys.stderr.write(json.dumps(loaded))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=True,
        )
        loaded_heavy = json.loads(proc.stderr)
        self.assertEqual(loaded_heavy, [], f"Unexpected eager imports on --help: {loaded_heavy}")

    def test_lazy_module_attribute_compatibility(self) -> None:
        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "import scripts.live_plan as lp\n"
            "stage1 = {m: (m in sys.modules) for m in ('http.server', 'socketserver', 'adaptive_planning.core')}\n"
            "exported = set(dir(lp))\n"
            "required = {'ThreadedHTTPServer', 'LivePlanRequestHandler', 'PlanValidationError', "
            "'validate_plan', 'validate_proposal_schema', 'validate_plan_steps_and_graph', "
            "'prepare_publication', 'selectors', 'json', 'uuid', 'shutil', 'datetime'}\n"
            "assert required.issubset(exported), required - exported\n"
            "# Access core export -> loads adaptive_planning.core only, not http.server\n"
            "err_cls = lp.PlanValidationError\n"
            "assert callable(lp.validate_plan)\n"
            "stage2 = {m: (m in sys.modules) for m in ('http.server', 'socketserver', 'adaptive_planning.core')}\n"
            "# Access server export -> loads http.server & socketserver and preserves class hierarchy\n"
            "srv_cls = lp.ThreadedHTTPServer\n"
            "hdl_cls = lp.LivePlanRequestHandler\n"
            "import http.server, socketserver\n"
            "assert issubclass(srv_cls, socketserver.ThreadingMixIn)\n"
            "assert issubclass(srv_cls, http.server.HTTPServer)\n"
            "assert issubclass(hdl_cls, http.server.BaseHTTPRequestHandler)\n"
            "assert srv_cls.__qualname__ == 'ThreadedHTTPServer'\n"
            "assert hdl_cls.__qualname__ == 'LivePlanRequestHandler'\n"
            "assert srv_cls.request_queue_size >= 128\n"
            "# Unknown attribute raises AttributeError\n"
            "try:\n"
            "    getattr(lp, 'definitely_missing_export_xyz')\n"
            "    raise AssertionError('Expected AttributeError')\n"
            "except AttributeError:\n"
            "    pass\n"
            "print(json.dumps({'stage1': stage1, 'stage2': stage2, 'err': err_cls.__name__}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=True,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(
            result["stage1"],
            {"http.server": False, "socketserver": False, "adaptive_planning.core": False},
        )
        self.assertEqual(
            result["stage2"],
            {"http.server": False, "socketserver": False, "adaptive_planning.core": True},
        )
        self.assertEqual(result["err"], "PlanValidationError")


if __name__ == "__main__":
    unittest.main()
