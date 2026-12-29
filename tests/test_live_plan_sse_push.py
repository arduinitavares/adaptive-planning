#!/usr/bin/env python3
"""Focused tests for event-driven SSE push, negative corrupt-state cache,
fd/shutdown hygiene, watcher fallbacks, Linux inotify parsing, and lazy CLI imports."""
from __future__ import annotations

import errno
import gc
import http.client
import json
import os
from pathlib import Path
import select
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
    """Verify sub-50ms push transitions, zero idle file reads, race safety, and heartbeat parity."""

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
        clients = [self._open_sse() for _ in range(5)]
        try:
            initial = self._read_all_concurrent(clients)
            for ev, _ in initial:
                self.assertEqual(ev["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            time.sleep(0.05)
            with patch.object(lp, "_read_bounded_bytes", wraps=lp._read_bounded_bytes) as read:
                with open(os.path.join(self.state_dir, "unrelated.tmp"), "wb") as f:
                    f.write(b"noise")
                time.sleep(1.1)
                self.assertEqual(self.server._sse_waiters, 5)
                read.assert_not_called()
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

    @unittest.skipIf(sys.platform == "win32", "Native event watcher is POSIX-only")
    def test_silent_watcher_does_not_delay_a_publish_until_the_heartbeat(self) -> None:
        initial = self._publish_initial()
        with patch.object(lp, "_create_dir_watcher"):
            conn, resp = self._open_sse()
            try:
                self.assertEqual(json.loads(_read_sse_event(resp)["data"]), initial)
                self.assertTrue(self.server._is_sse_watcher_active())
                limit = lp._SSE_POLL_INTERVAL_S + 0.4
                resp.fp.raw._sock.settimeout(limit)
                updated = self._publish_update(initial, "Missed native notification")
                started = time.monotonic()
                self.assertEqual(json.loads(_read_sse_event(resp, timeout=limit)["data"]), updated)
                self.assertLess(time.monotonic() - started, limit)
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

    @unittest.skipIf(sys.platform == "win32", "Native directory watcher is POSIX-only")
    def test_watcher_thread_start_failure_keeps_sse_alive_and_leaks_zero_fds(self) -> None:
        res1 = self._publish_initial("Thread start failure init")
        gc.collect()
        baseline_fds = _count_open_fds()

        orig_start = threading.Thread.start

        def failing_watcher_start(thread_self: threading.Thread) -> None:
            if thread_self.name.startswith("live-plan-"):
                raise RuntimeError("simulated thread limit")
            return orig_start(thread_self)

        with patch.object(threading.Thread, "start", failing_watcher_start):
            conn, resp = self._open_sse()
            try:
                ev1 = _read_sse_event(resp, timeout=3.0)
                self.assertEqual(ev1["event"], "plan")
                self.assertEqual(json.loads(ev1["data"] or ""), res1)
                self.assertFalse(self.server._is_sse_watcher_active())
                self.assertEqual(len(self.server._sse_watcher._subscribers), 0)

                # Client stays connected and receives updates via polling fallback
                res2 = self._publish_update(res1, "Update after watcher start failure")
                ev2 = _read_sse_event(resp, timeout=3.0)
                self.assertEqual(ev2["event"], "plan")
                self.assertEqual(json.loads(ev2["data"] or ""), res2)
            finally:
                resp.close()
                conn.close()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self.server._sse_waiters > 0:
            time.sleep(0.01)
        self.assertEqual(self.server._sse_waiters, 0)
        self.assertEqual(len(self.server._sse_watcher._subscribers), 0)
        gc.collect()
        after_fds = _count_open_fds()
        if baseline_fds is not None and after_fds is not None:
            self.assertLessEqual(
                after_fds,
                baseline_fds,
                f"FD leak after watcher.start() failure: baseline={baseline_fds}, after={after_fds}",
            )

    @unittest.skipIf(sys.platform == "win32", "Directory deletion while open is POSIX-specific")
    def test_state_dir_deleted_and_recreated_with_open_fd_recovers_promptly(self) -> None:
        self._publish_initial("Before open-fd rmtree")
        conn, resp = self._open_sse()
        held_fd: int | None = None
        try:
            ev1 = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev1["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            # Hold an open FD on old state_dir (suppresses IN_DELETE_SELF on Linux) while
            # deleting & immediately recreating state_dir with a fresh plan.
            held_fd = os.open(self.state_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            shutil.rmtree(self.state_dir)
            os.makedirs(self.state_dir, exist_ok=True)
            res_new = self._publish_initial("Recreated while old dir FD open")

            t0 = time.perf_counter()
            deadline = t0 + 2.0
            got_new = False
            while time.perf_counter() < deadline:
                ev = _read_sse_event(resp, timeout=max(0.1, deadline - time.perf_counter()))
                if ev["event"] == "plan" and json.loads(ev["data"] or "") == res_new:
                    got_new = True
                    break
            elapsed = time.perf_counter() - t0
            self.assertTrue(got_new, "Active SSE client failed to recover after open-fd state_dir replacement")
            self.assertLess(elapsed, 2.0, f"Recovery stalled for {elapsed:.2f}s instead of <= 2s")
        finally:
            if held_fd is not None:
                os.close(held_fd)
            resp.close()
            conn.close()

    @unittest.skipIf(sys.platform == "win32", "Symlinked directory swap test is POSIX-specific")
    def test_symlinked_state_dir_and_ancestor_swap_recover_promptly(self) -> None:
        for mode in ("direct_symlink", "ancestor_symlink"):
            with self.subTest(mode=mode):
                base = Path(self._tmp.name) / f"sym_{mode}"
                base.mkdir()
                if mode == "direct_symlink":
                    dir_a = base / "dir_a"
                    dir_b = base / "dir_b"
                    dir_a.mkdir()
                    dir_b.mkdir()
                    link_path = base / "state_link"
                    os.symlink(dir_a, link_path)
                    watched_state_dir = str(link_path)
                    swap_target = dir_b
                    plan_b_dir = str(dir_b)
                    plan_a_dir = str(dir_a)
                else:
                    root_a = base / "root_a"
                    root_b = base / "root_b"
                    (root_a / "state").mkdir(parents=True)
                    (root_b / "state").mkdir(parents=True)
                    link_path = base / "parent_link"
                    os.symlink(root_a, link_path)
                    watched_state_dir = str(link_path / "state")
                    swap_target = root_b
                    plan_a_dir = str(root_a / "state")
                    plan_b_dir = str(root_b / "state")

                inp_a = str(base / "prop_a.json")
                inp_b = str(base / "prop_b.json")
                with open(inp_a, "w", encoding="utf-8") as f:
                    json.dump(_sample_proposal("Plan A before symlink swap"), f)
                with open(inp_b, "w", encoding="utf-8") as f:
                    json.dump(_sample_proposal("Plan B after symlink swap"), f)
                res_a = publish(plan_a_dir, inp_a, expected_revision=0, authorization_note="Init A")
                res_b = publish(plan_b_dir, inp_b, expected_revision=0, authorization_note="Init B")

                srv = ThreadedHTTPServer(
                    ("127.0.0.1", 0),
                    LivePlanRequestHandler,
                    watched_state_dir,
                    ASSETS_DIR,
                )
                srv_port = srv.server_address[1]
                srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
                srv_thread.start()
                conn = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=5.0)
                resp = None
                try:
                    conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{srv_port}"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    ev1 = _read_sse_event(resp, timeout=3.0)
                    self.assertEqual(ev1["event"], "plan")
                    self.assertEqual(json.loads(ev1["data"] or ""), res_a)

                    tmp_link = str(base / "tmp_link")
                    os.symlink(swap_target, tmp_link)
                    os.replace(tmp_link, str(link_path))

                    t0 = time.perf_counter()
                    ev2 = _read_sse_event(resp, timeout=2.5)
                    elapsed = time.perf_counter() - t0
                    self.assertEqual(ev2["event"], "plan")
                    self.assertEqual(json.loads(ev2["data"] or ""), res_b)
                    self.assertLess(elapsed, 2.0, f"Symlink swap recovery stalled for {elapsed:.2f}s")
                finally:
                    if resp is not None:
                        resp.close()
                    conn.close()
                    srv.stop_event.set()
                    srv.shutdown()
                    srv.server_close()
                    srv_thread.join(timeout=5.0)

    @unittest.skipIf(sys.platform == "win32", "Native watcher reactivation test is POSIX-only")
    def test_existing_and_new_subscriber_reactivation_race(self) -> None:
        self._publish_initial("Initial before reactivation race")
        conn_a, resp_a = self._open_sse()
        conn_b = None
        resp_b = None
        try:
            ev_a1 = _read_sse_event(resp_a, timeout=3.0)
            self.assertEqual(ev_a1["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            # Delete state_dir so existing watcher degrades while Client A stays connected.
            shutil.rmtree(self.state_dir)
            ev_a_err = _read_sse_event(resp_a, timeout=2.0)
            self.assertEqual(ev_a_err["event"], "state-error")

            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and self.server._is_sse_watcher_active():
                time.sleep(0.01)
            self.assertFalse(self.server._is_sse_watcher_active())

            # Recreate state_dir + publish plan_new, then IMMEDIATELY connect Client B so
            # subscribe() installs a replacement watcher BEFORE Client A's poll expires.
            os.makedirs(self.state_dir, exist_ok=True)
            res_new = self._publish_initial("Recreated before Client B joins")

            t0 = time.perf_counter()
            conn_b, resp_b = self._open_sse()
            ev_b1 = _read_sse_event(resp_b, timeout=2.0)
            self.assertEqual(ev_b1["event"], "plan")
            self.assertEqual(json.loads(ev_b1["data"] or ""), res_new)
            self.assertTrue(self.server._is_sse_watcher_active())

            # Client A MUST be woken immediately by replacement watcher install (never stalled 15s!)
            ev_a2 = _read_sse_event(resp_a, timeout=2.0)
            elapsed_a = time.perf_counter() - t0
            self.assertEqual(ev_a2["event"], "plan")
            self.assertEqual(json.loads(ev_a2["data"] or ""), res_new)
            self.assertLess(elapsed_a, 1.5, f"Existing client stalled {elapsed_a:.2f}s on watcher reactivation")

            # Subsequent update pushes promptly to BOTH Client A and Client B
            res_next = self._publish_update(res_new, "Post-reactivation instant push")
            t_pub = time.perf_counter()
            ev_a3 = _read_sse_event(resp_a, timeout=2.0)
            ev_b2 = _read_sse_event(resp_b, timeout=2.0)
            self.assertEqual(json.loads(ev_a3["data"] or ""), res_next)
            self.assertEqual(json.loads(ev_b2["data"] or ""), res_next)
            self.assertLess((time.perf_counter() - t_pub) * 1000.0, 200.0)
        finally:
            if resp_b is not None:
                resp_b.close()
            if conn_b is not None:
                conn_b.close()
            resp_a.close()
            conn_a.close()

    @unittest.skipUnless(
        hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_VNODE"),
        "kqueue-specific file-watch regression test",
    )
    def test_kqueue_file_watch_emfile_and_second_fstat_failure_no_double_close(self) -> None:
        res1 = self._publish_initial("kqueue file watch error handling")
        gc.collect()
        baseline_fds = _count_open_fds()

        # 1. EMFILE when opening live_plan.json during init must fail watcher setup cleanly
        #    (never leaving dir watcher active without a file watch) and leak 0 FDs.
        real_open = os.open

        def emfile_on_plan(path, flags, *args, **kwargs):
            if os.path.abspath(str(path)) == os.path.abspath(self.canonical_path) and (
                flags & getattr(os, "O_NOFOLLOW", 0)
            ):
                raise OSError(errno.EMFILE, "Too many open files", path)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(lp.os, "open", side_effect=emfile_on_plan):
            watcher = lp._create_dir_watcher(self.state_dir, lambda: None, lambda _: None)
            self.assertIsNone(watcher)

        gc.collect()
        after_emfile_fds = _count_open_fds()
        if baseline_fds is not None and after_emfile_fds is not None:
            self.assertLessEqual(after_emfile_fds, baseline_fds)

        # 2. Failure in the second os.fstat(fd) inside _sync_file_watch() must NOT leave
        #    self._file_fd dangling or double-close any FD.
        real_fstat = os.fstat
        real_close = os.close
        fstat_calls = 0
        closed_fds: list[int] = []

        def fail_third_fstat(fd: int):
            nonlocal fstat_calls
            fstat_calls += 1
            # 1: dir_fd fstat, 2: file_fd first fstat, 3: file_fd post-kqueue fstat
            if fstat_calls == 3:
                raise OSError(errno.EIO, "simulated post-registration fstat failure")
            return real_fstat(fd)

        def record_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            patch.object(lp.os, "fstat", side_effect=fail_third_fstat),
            patch.object(lp.os, "close", side_effect=record_close),
        ):
            with self.assertRaises(OSError):
                lp._KqueueDirWatcher(self.state_dir, lambda: None, lambda _: None)

        self.assertEqual(
            len(closed_fds),
            len(set(closed_fds)),
            f"Double-close detected in _KqueueDirWatcher cleanup: {closed_fds}",
        )
        gc.collect()
        after_fstat_fds = _count_open_fds()
        if baseline_fds is not None and after_fstat_fds is not None:
            self.assertLessEqual(after_fstat_fds, baseline_fds)

        # 3. Runtime EMFILE on file-watch re-attach degrades watcher cleanly so subsequent
        #    in-place overwrites still deliver via 0.5s polling fallback (never silently dropped).
        conn, resp = self._open_sse()
        try:
            ev1 = _read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev1["event"], "plan")
            self.assertTrue(self.server._is_sse_watcher_active())

            evtonly_bit = getattr(os, "O_EVTONLY", 0)
            nonblock_bit = getattr(os, "O_NONBLOCK", 0)

            def emfile_on_watcher_reopen(path, flags, *args, **kwargs):
                is_watcher_file_open = (
                    os.path.abspath(str(path)) == os.path.abspath(self.canonical_path)
                    and ((evtonly_bit and (flags & evtonly_bit)) or (nonblock_bit and (flags & nonblock_bit)))
                )
                if is_watcher_file_open:
                    raise OSError(errno.EMFILE, "Too many open files", path)
                return real_open(path, flags, *args, **kwargs)

            with patch.object(lp.os, "open", side_effect=emfile_on_watcher_reopen):
                res2 = self._publish_update(res1, "Triggers kqueue file-watch EMFILE")
                ev2 = _read_sse_event(resp, timeout=2.5)
                self.assertEqual(ev2["event"], "plan")
                self.assertEqual(json.loads(ev2["data"] or ""), res2)

                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and self.server._is_sse_watcher_active():
                    time.sleep(0.01)
                self.assertFalse(
                    self.server._is_sse_watcher_active(),
                    "kqueue watcher must degrade to polling when file-watch re-attach hits EMFILE",
                )

                # In-place overwrite after degradation must still arrive via polling fallback (< 2s)
                res2_in_place = dict(res2)
                res2_in_place["objective"] = "In-place update after EMFILE degradation"
                with open(self.canonical_path, "w", encoding="utf-8") as f:
                    json.dump(res2_in_place, f)
                t0 = time.perf_counter()
                ev3 = _read_sse_event(resp, timeout=2.5)
                self.assertEqual(ev3["event"], "plan")
                self.assertEqual(json.loads(ev3["data"] or ""), res2_in_place)
                self.assertLess(time.perf_counter() - t0, 2.0)
        finally:
            resp.close()
            conn.close()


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

        # 2. Verify deferred heavy modules are NOT imported during --help
        # (Python 3.15+ stdlib argparse -> _colorize may import dataclasses itself.)
        probe = (
            "import json, runpy, sys\n"
            f"sys.argv = [{LIVE_PLAN_SCRIPT!r}, '--help']\n"
            "try:\n"
            f"    runpy.run_path({LIVE_PLAN_SCRIPT!r}, run_name='__main__')\n"
            "except SystemExit as exc:\n"
            "    assert exc.code == 0, exc.code\n"
            "heavy = ['http.server', 'socketserver', 'adaptive_planning.core', 'adaptive_planning.types']\n"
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

    def test_cold_star_import_and_get_type_hints_compatibility(self) -> None:
        # 1. Cold typing.get_type_hints() succeeds on public functions/classes without loading server/core
        hints_probe = (
            "import json, sys, typing\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "import scripts.live_plan as lp\n"
            "cold_targets = [\n"
            "    lp.publish, lp.recover, lp.serve, lp.build_cli, lp.main,\n"
            "    lp.validate_published_snapshot, lp.read_published_snapshot,\n"
            "    lp.FileLock.__init__, lp.FileLock.__enter__, lp.FileLock.__exit__,\n"
            "    lp.RetryableStorageError.__init__,\n"
            "]\n"
            "for target in cold_targets:\n"
            "    typing.get_type_hints(target)\n"
            "still_lazy = {m: (m in sys.modules) for m in ('http.server', 'socketserver', 'adaptive_planning.core')}\n"
            "# Server & core symbols also resolve type hints cleanly once accessed\n"
            "for target in (\n"
            "    lp.ThreadedHTTPServer.__init__,\n"
            "    lp.ThreadedHTTPServer.get_published_snapshot,\n"
            "    lp.LivePlanRequestHandler._wait_for_poll_or_disconnect,\n"
            "    lp.validate_plan,\n"
            "    lp.prepare_publication,\n"
            "):\n"
            "    typing.get_type_hints(target)\n"
            "print(json.dumps(still_lazy))\n"
        )
        proc_hints = subprocess.run(
            [sys.executable, "-B", "-c", hints_probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=True,
        )
        self.assertEqual(
            json.loads(proc_hints.stdout),
            {"http.server": False, "socketserver": False, "adaptive_planning.core": False},
        )

        # 2. Cold `from scripts.live_plan import *` exports server classes, PlanValidationError, and core API
        star_probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "ns = {}\n"
            "exec('from scripts.live_plan import *', ns)\n"
            "names = sorted(k for k in ns if k != '__builtins__')\n"
            "print(json.dumps(names))\n"
        )
        proc_star = subprocess.run(
            [sys.executable, "-B", "-c", star_probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=True,
        )
        imported = set(json.loads(proc_star.stdout))
        expected_public = {
            "ThreadedHTTPServer",
            "LivePlanRequestHandler",
            "PlanValidationError",
            "RetryableStorageError",
            "FileLock",
            "validate_proposal_schema",
            "validate_plan_steps_and_graph",
            "validate_plan",
            "validate_published_snapshot",
            "read_published_snapshot",
            "prepare_publication",
            "publish",
            "recover",
            "serve",
            "build_cli",
            "main",
            "SCHEMA_VERSION",
            "MAX_FILE_BYTES",
            "MAX_HISTORY",
            "MAX_STEPS",
        }
        self.assertTrue(
            expected_public.issubset(imported),
            f"Missing from `from scripts.live_plan import *`: {sorted(expected_public - imported)}",
        )


if __name__ == "__main__":
    unittest.main()
