"""CLI startup and public export regressions."""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import sys
import threading
import tracemalloc
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adaptive_planning import admin, plans, resources
from adaptive_planning.store import Store, maintenance_ownership
from adaptive_planning.types import Review
from tests.service_fixtures import FakeClock, checkpoint, context, make_service, step, workspace


def cross_device_export():
    """Simulate an export volume that cannot link the original stage."""
    real_link = os.link

    def link(source, destination):
        if not source.name.startswith(".planning-export-copy-"):
            raise OSError(errno.EXDEV, "Different filesystems")
        return real_link(source, destination)

    return patch.object(os, "link", link)


class TestStreamingExport(unittest.TestCase):
    def test_export_shares_one_registry_for_the_snapshot_and_matches_plan_list(self):
        with TemporaryDirectory() as td, make_service(Path(td)) as f:
            for i in range(12):
                receipt = f.create(steps=(step("a"),), creation_id=f"plan-{i}")
                rid = f.register(workspace(f"/synthetic/ws-{i}", 260 + i), receipt)
                f.service.execute(f.command("assign_step", {
                    "step_id": "a", "assignee": "worker-a", "context": context(rid),
                }, receipt=receipt))
            with plans.service_context("http://127.0.0.1:8790", f.clock):
                expected = f.store.read(lambda db: plans.to_jsonable(plans.list_plans(db, True)))
            target = Path(td) / "public.json"
            with patch.object(resources, "_Registry", wraps=resources._Registry) as registry:
                admin.export_database(f.store, target)
                self.assertEqual(registry.call_count, 1)
            self.assertEqual(json.loads(target.read_text())["plans"], expected)

    def test_large_event_payloads_are_streamed_individually(self):
        count, size = 256, 64 * 1024
        with TemporaryDirectory() as td:
            directory = Path(td)
            target = directory / "public.json"
            with Store(directory / "planning.sqlite", FakeClock()) as store:
                activity = json.dumps({"observed_activity": "x" * size})
                store.write(lambda db: db.executemany(
                    "INSERT INTO events(kind,actor,published_at,payload) VALUES('report_activity','worker',?,?)",
                    [(store.clock().isoformat(), activity)] * count))
                tracemalloc.start()
                try:
                    admin.export_database(store, target)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertGreater(target.stat().st_size, count * size)
                self.assertLess(peak, count * size // 2)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "requires POSIX file size limits")
    def test_small_public_export_does_not_need_a_full_size_private_snapshot(self):
        # Only constrain the child. Each new file must fit a small quota, while
        # the already-created database is larger than the quota.
        script = """
import json
from pathlib import Path
import resource
import signal
from tempfile import TemporaryDirectory
from adaptive_planning import admin
from tests.service_fixtures import make_service

with TemporaryDirectory() as td, make_service(Path(td)) as f:
    f.create()
    private = json.dumps({"padding": "private-fixture-" * 400000})
    f.store.write(lambda db: db.execute(
        "INSERT INTO capabilities(capability_id,epoch,role,payload) "
        "SELECT 'private-test',epoch,'worker',? FROM installation", (private,)))
    target = Path(td) / "export.json"
    limit = 2 * 1024 * 1024
    assert f.store.path.stat().st_size > limit
    previous = resource.getrlimit(resource.RLIMIT_FSIZE)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, previous[1]))
        admin.export_database(f.store, target)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, previous)
    raw = target.read_text(encoding="utf-8")
    assert len(json.loads(raw)["plans"]) == 1
    assert "private-fixture-" not in raw
    assert not list(Path(td).glob(".planning-export-*"))
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, timeout=20)

    def test_same_volume_export_needs_space_for_just_one_public_file(self):
        with TemporaryDirectory() as td, make_service(Path(td)) as f:
            f.create()
            output = Path(td) / "public.json"
            copy = admin.shutil.copyfileobj

            def shared_quota(source, target, **kwargs):
                staged = os.fstat(source.fileno())
                dest = os.fstat(target.fileno())
                if staged.st_dev == dest.st_dev and staged.st_size:
                    raise OSError(errno.ENOSPC, "Only one export fits on this volume")
                return copy(source, target, **kwargs)

            with patch.object(admin.shutil, "copyfileobj", shared_quota):
                admin.export_database(f.store, output)
            self.assertEqual(len(json.loads(output.read_text())["plans"]), 1)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertFalse(list(Path(td).glob(".planning-export-*")))

    def test_failed_streaming_export_enospc_releases_snapshot_and_allows_maintenance(self) -> None:
        """ENOSPC mid-export with retained exception must not pin WAL snapshot or block maintenance."""
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            s = Store(path, clock)
            try:
                s.write(
                    lambda db: db.executemany(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('create_plan', 'u', ?, '{}')",
                        [(now,) for _ in range(600)],
                    )
                )
                self.assertEqual(s.get_store_sequence(), 600)

                real_path_open = Path.open

                class EnospcWriter:
                    def __init__(self, inner, fail_at):
                        self._inner = inner
                        self._remaining = fail_at

                    def write(self, data: str | bytes) -> int:
                        self._remaining -= 1
                        if not self._remaining:
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return self._inner.write(data)

                    def __enter__(self):
                        self._inner.__enter__()
                        return self

                    def __exit__(self, *args):
                        return self._inner.__exit__(*args)

                    def __getattr__(self, name: str):
                        return getattr(self._inner, name)

                def failing_open(self_path: Path, mode: str = "r", *args, **kwargs):
                    handle = real_path_open(self_path, mode, *args, **kwargs)
                    if self_path.name.startswith(failed_prefix) and "w" in mode:
                        return EnospcWriter(handle, fail_at)
                    return handle

                retained = []
                for failed_prefix, fail_at in ((".planning-export-", 300), (".planning-export-copy-", 2)):
                    with cross_device_export(), patch.object(Path, "open", failing_open):
                        try:
                            admin.export_database(s, directory / "export.json")
                        except OSError as exc:
                            self.assertEqual(exc.errno, errno.ENOSPC)
                            retained.append(exc)
                        else:
                            self.fail("The simulated disk-full error was lost")
                    self.assertFalse((directory / "export.json").exists())
                    self.assertFalse(list(directory.glob(".planning-export-*")))

                # Keep both tracebacks alive through the next write and checkpoint.
                s.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('create_plan', 'u', ?, '{}')",
                        (now,),
                    )
                )
                self.assertEqual(
                    s.read(lambda db: db.execute("SELECT MAX(sequence) FROM events").fetchone()[0]),
                    601,
                )
            finally:
                s.close()

            with closing(sqlite3.connect(path, isolation_level=None)) as ckpt:
                busy, log_frames, checkpointed = ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.assertEqual(busy, 0)
            self.assertEqual(log_frames, checkpointed)
            with maintenance_ownership(directory):
                admin._normalize_target(path)
            self.assertEqual(len(retained), 2)

    def test_slow_export_destination_does_not_pin_authority_wal(self) -> None:
        """Stalled destination write allows WAL truncation and exports original snapshot only."""
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            export_path = directory / "slow-export.json"
            clock = FakeClock()
            now = clock().isoformat()
            with Store(path, clock) as s:
                s.write(
                    lambda db: db.executemany(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('create_plan', 'u', ?, '{}')",
                        [(now,) for _ in range(20)],
                    )
                )

                write_paused = threading.Event()
                release_write = threading.Event()
                real_path_open = Path.open

                class SlowWriter:
                    def __init__(self, inner):
                        self._inner = inner
                        self._paused_once = False

                    def write(self, data: str | bytes) -> int:
                        if not self._paused_once:
                            self._paused_once = True
                            write_paused.set()
                            if not release_write.wait(timeout=5.0):
                                raise RuntimeError("Timed out waiting to release slow export")
                        return self._inner.write(data)

                    def __enter__(self):
                        self._inner.__enter__()
                        return self

                    def __exit__(self, *args):
                        return self._inner.__exit__(*args)

                    def __getattr__(self, name: str):
                        return getattr(self._inner, name)

                def slow_open(self_path: Path, mode: str = "r", *args, **kwargs):
                    handle = real_path_open(self_path, mode, *args, **kwargs)
                    if self_path.name.startswith(".planning-export-copy-") and "w" in mode:
                        return SlowWriter(handle)
                    return handle

                export_errors: list[BaseException] = []

                def run_export() -> None:
                    try:
                        admin.export_database(s, export_path)
                    except BaseException as exc:
                        export_errors.append(exc)

                with cross_device_export(), patch.object(Path, "open", slow_open):
                    t_exp = threading.Thread(target=run_export)
                    t_exp.start()
                    self.assertTrue(write_paused.wait(timeout=5.0))

                    # Another write and checkpoint can finish while export is stalled.
                    s.write(
                        lambda db: db.execute(
                            "INSERT INTO events(kind, actor, published_at, payload) VALUES('pause_plan', 'u', ?, '{}')",
                            (now,),
                        )
                    )
                    with closing(sqlite3.connect(path, isolation_level=None)) as ckpt:
                        busy, log_frames, checkpointed = ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self.assertEqual(busy, 0, "Slow export destination must not pin authority WAL")
                    self.assertEqual(log_frames, checkpointed)

                    release_write.set()
                    t_exp.join(timeout=5.0)

                self.assertEqual(export_errors, [])
                self.assertFalse(list(directory.glob(".planning-export-*")))
                exported = json.loads(export_path.read_text(encoding="utf-8"))
                self.assertEqual(len(exported["events"]), 20)
                self.assertFalse(any(e["kind"] == "pause_plan" for e in exported["events"]))
                self.assertEqual(s.get_store_sequence(), 21)

    def test_streaming_export_database_matches_reference_json_byte_for_byte(self) -> None:
        with TemporaryDirectory() as td:
            d = Path(td)
            with make_service(d) as f:
                p1 = f.create(steps=(step("a", review_required=True),))
                att = f.start(p1, f.assign(p1))
                cp = checkpoint()
                f.submit(p1, att, cp)
                review = Review("rev-1", cp.artifact, "passed", ("finding-1",), cp.evidence, None)
                f.service.execute(f.command("record_review", dict(step_id="a", review=review), receipt=p1))
                f.accept(p1, att, cp)
                p2 = f.create(steps=(step("b"),), creation_id="second-plan")
                now = f.clock().isoformat()

                def seed_extra(db: sqlite3.Connection) -> None:
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES('r-surv', ?, 'workspace', '/tmp/s', 'active', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES('r-ret', ?, 'workspace', '/tmp/r', 'retired', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO aliases(alias_id, host_id, canonical_path, resource_id, created_at) "
                        "VALUES('al-1', ?, '/tmp/s', 'r-surv', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES('r-ret', 'r-surv', ?)",
                        (now,),
                    )
                f.store.write(seed_extra)

                out = d / "streamed-export.json"
                admin.export_database(f.store, out)
                raw = out.read_text(encoding="utf-8")
                parsed = json.loads(raw)
                self.assertEqual(raw, json.dumps(parsed, sort_keys=True))
                self.assertEqual(parsed["format_version"], 1)
                self.assertEqual(len(parsed["plans"]), 2)
                self.assertEqual([a["alias_id"] for a in parsed["aliases"]], ["al-1"])
                self.assertEqual([r["retired_id"] for r in parsed["redirects"]], ["r-ret"])
                self.assertEqual(len(parsed["registry"]), 2)
                self.assertNotIn(p1.private.orchestrator_token, raw)
                self.assertNotIn(p2.private.orchestrator_token, raw)


class TestCliLazyImports(unittest.TestCase):
    def test_help_and_init_avoid_heavy_server_imports(self) -> None:
        script = """
import json, os, sys, tempfile
from adaptive_planning.__main__ import main

mode = sys.argv[1]
if mode == 'help':
    try:
        main(['--help'])
    except SystemExit as e:
        assert e.code == 0
elif mode == 'init':
    with tempfile.TemporaryDirectory() as td:
        os.environ['ADAPTIVE_PLANNING_DATA_DIR'] = td
        assert main(['init']) == 0

heavy = [m for m in ('uvicorn', 'starlette', 'mcp', 'adaptive_planning.app', 'adaptive_planning.store') if m in sys.modules]
print(json.dumps(heavy))
"""
        for mode in ("help", "init"):
            out = subprocess.check_output([sys.executable, "-B", "-c", script, mode], text=True, timeout=15)
            loaded = json.loads(out.strip().splitlines()[-1])
            self.assertEqual(loaded, [], f"CLI mode={mode} eagerly imported heavy modules: {loaded}")


if __name__ == "__main__":
    unittest.main()
