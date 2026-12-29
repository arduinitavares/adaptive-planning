"""Focused parity, safety, and bounded-memory tests for Build 24 admin optimizations."""
from __future__ import annotations

from contextlib import closing
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import tracemalloc
import unittest
from unittest.mock import patch

from adaptive_planning import admin
from adaptive_planning.config import Config
from adaptive_planning.store import Store, inspect_image, maintenance_ownership
from adaptive_planning.types import DomainError
from tests.service_fixtures import FakeClock, make_service, step, workspace


def _reference_logical_identity(path: Path, *, original_metadata: dict | None = None) -> str:
    """Exact pre-Build-24 reference implementation for bit-for-bit SHA-256 verification."""
    with admin._clone_image(path) as clone, closing(sqlite3.connect(clone)) as db:
        if original_metadata is not None:
            db.execute(
                "UPDATE installation SET authority_kind='authority',restore_cutoff=?",
                (original_metadata["restore_cutoff"],),
            )
        schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        data = []
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            quoted = '"' + name.replace('"', '""') + '"'
            data.append([name, db.execute(f"SELECT rowid,* FROM {quoted} ORDER BY rowid").fetchall()])
        return hashlib.sha256(json.dumps([schema, data], sort_keys=True).encode()).hexdigest()


def _reference_migrate_stage(stage: Path, metadata: dict) -> None:
    """Exact pre-Build-24 reference migration for row-for-row parity verification."""
    from datetime import datetime, timezone
    from adaptive_planning import resources
    from adaptive_planning.schema import SCHEMA_STATEMENTS, initialize_schema

    with closing(sqlite3.connect(stage, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            parents = db.execute("SELECT rowid,* FROM absent_host_work ORDER BY rowid").fetchall()
            uses = db.execute("SELECT rowid,* FROM resource_uses ORDER BY rowid").fetchall()
            for parent in parents:
                _, work_id, host, resource, scope, actor, status, created = parent
                members = [row for row in uses if row[5] == work_id]
                if not resource or host != metadata["host_id"] or not isinstance(actor, str) or not actor.strip() or not members:
                    raise DomainError("invalid", "Legacy orphan declaration cannot prove its cohort")
                original = resources.resolve_resource_id(db, resource)
                for row in members:
                    info = db.execute("SELECT host_id,kind FROM resources WHERE resource_id=?", (row[2],)).fetchone()
                    if info != (host, scope) or row[6] != scope or resources.resolve_resource_id(db, row[2]) != original:
                        raise DomainError("invalid", "Legacy orphan members contradict their declaration")
            for table in ("absent_host_work", "resource_uses"):
                statement = next(s for s in SCHEMA_STATEMENTS if s.startswith(f"CREATE TABLE IF NOT EXISTS {table} ("))
                db.execute(statement.replace(f"EXISTS {table} (", f"EXISTS _migration_{table} (", 1))
            db.execute("INSERT INTO _migration_absent_host_work(rowid,absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at) SELECT rowid,* FROM absent_host_work")
            db.execute("INSERT INTO _migration_resource_uses(rowid,use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at) SELECT rowid,* FROM resource_uses")
            db.execute("DROP TABLE resource_uses")
            db.execute("DROP TABLE absent_host_work")
            db.execute("ALTER TABLE _migration_absent_host_work RENAME TO absent_host_work")
            db.execute("ALTER TABLE _migration_resource_uses RENAME TO resource_uses")
            initialize_schema(db)
            for parent in parents:
                _, work_id, host, resource, scope, actor, status, created = parent
                members = [row for row in uses if row[5] == work_id]
                producer = "migration:" + work_id
                anchor = members[0][1] if members else None
                for row in members:
                    db.execute("INSERT OR IGNORE INTO absent_host_work_members VALUES(?,?,?)", (work_id, row[2], row[6]))
                declaration = dict(
                    format=1,
                    producer="migration",
                    original_parent=list(parent[1:]),
                    members=[dict(use_id=row[1], resource_id=row[2], scope=row[6], created_at=row[8]) for row in members],
                )
                db.execute("UPDATE absent_host_work SET anchor_use_id=?,producer_id=? WHERE absent_work_id=?", (anchor, producer, work_id))
                db.execute(
                    "INSERT INTO host_work_declarations VALUES(?,?,?,?,?,?,?)",
                    (producer, work_id, "migration", actor, "unknown", json.dumps(declaration, sort_keys=True), created),
                )
            db.execute("UPDATE installation SET schema_version=2,authority_kind='authority',restore_cutoff=?", (metadata["restore_cutoff"],))
            db.execute(
                "INSERT INTO events(kind,actor,published_at,payload) VALUES('schema_migrated','local-administrator',?,?)",
                (datetime.now(timezone.utc).isoformat(), json.dumps(dict(from_schema=1, to_schema=2), sort_keys=True)),
            )
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise DomainError("invalid", "Migration foreign key validation failed")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=DELETE")


def _dump_tables_normalized(path: Path) -> dict[str, list[tuple]]:
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        out: dict[str, list[tuple]] = {}
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            q = '"' + table.replace('"', '""') + '"'
            rows = db.execute(f"SELECT rowid,* FROM {q} ORDER BY rowid").fetchall()
            if table == "events":
                rows = [
                    r[:8] + ("<TS>",) + r[9:] if r[4] == "schema_migrated" else r
                    for r in rows
                ]
            out[table] = rows
        return out


class TestStreamingLogicalIdentity(unittest.TestCase):
    def _symlink(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (PermissionError, NotImplementedError) as exc:
            self.skipTest(f"Cannot create symlink on this system ({exc})")
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest(f"Symlink privilege unavailable ({exc})")
            raise

    def test_v1_and_v2_bit_for_bit_parity_with_and_without_original_metadata(self):
        v1_fixture = Path(__file__).parent / "fixtures/service_v1.sqlite"
        with TemporaryDirectory() as td:
            root = Path(td)
            # v1 plain and v1 backup with original_metadata (string & None cutoff)
            v1_auth = root / "v1_auth.sqlite"
            shutil.copyfile(v1_fixture, v1_auth)
            self.assertEqual(admin._logical_identity(v1_auth), _reference_logical_identity(v1_auth))

            v1_meta = inspect_image(v1_auth, versions=(1, 2))
            v1_bkp = root / "v1_bkp.sqlite"
            shutil.copyfile(v1_auth, v1_bkp)
            with closing(sqlite3.connect(v1_bkp)) as db, db:
                db.execute("UPDATE installation SET authority_kind='backup', restore_cutoff='epoch:9:deadbeef'")
            self.assertEqual(
                admin._logical_identity(v1_bkp, original_metadata=v1_meta),
                _reference_logical_identity(v1_bkp, original_metadata=v1_meta),
            )
            self.assertEqual(
                admin._logical_identity(v1_bkp, original_metadata=v1_meta),
                admin._logical_identity(v1_auth),
            )

            # v2 with non-None cutoff and WAL-header closed cleanly (zero sidecars on disk)
            inst_dir = root / "v2_inst"
            with make_service(inst_dir) as f:
                p = f.create(steps=(step("a"), step("b")))
                att = f.assign(p, "a")
                f.start(p, att)
                v2_bkp = root / "v2_bkp.sqlite"
                admin.backup_database(f.store, v2_bkp)
            v2_auth = inst_dir / "planning.sqlite"
            # Confirm WAL-header DB with zero sidecars stays untouched by ?immutable=1
            before_files = sorted(x.name for x in inst_dir.iterdir())
            self.assertEqual(admin._logical_identity(v2_auth), _reference_logical_identity(v2_auth))
            self.assertEqual(sorted(x.name for x in inst_dir.iterdir()), before_files)
            self.assertFalse(Path(str(v2_auth) + "-wal").exists())
            self.assertFalse(Path(str(v2_auth) + "-shm").exists())

            v2_meta = inspect_image(v2_auth)
            self.assertEqual(
                admin._logical_identity(v2_bkp, original_metadata=v2_meta),
                _reference_logical_identity(v2_bkp, original_metadata=v2_meta),
            )
            self.assertEqual(
                admin._logical_identity(v2_bkp, original_metadata={"restore_cutoff": "custom:cutoff:42"}),
                _reference_logical_identity(v2_bkp, original_metadata={"restore_cutoff": "custom:cutoff:42"}),
            )
            # Non-string cutoff matches SQLite TEXT column affinity
            self.assertEqual(
                admin._logical_identity(v2_bkp, original_metadata={"restore_cutoff": 12345}),
                _reference_logical_identity(v2_bkp, original_metadata={"restore_cutoff": 12345}),
            )

    def test_wal_and_journal_sidecars_fallback_parity_and_uri_special_chars(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            # Special URI characters in directory and filename
            question = "" if os.name == "nt" else "?"
            tricky_dir = root / f"dir with space#1{question}q=%20"
            tricky_dir.mkdir()
            tricky_db = tricky_dir / f"plan#db{question}x=1%20.sqlite"
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", tricky_db)
            self.assertEqual(admin._logical_identity(tricky_db), _reference_logical_identity(tricky_db))

            # Committed uncheckpointed WAL sidecar (must fall back to _clone_image and match reference!)
            wal_db = root / "with_wal.sqlite"
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", wal_db)
            script = """import sqlite3, sys, os
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute("INSERT INTO events(kind,actor,published_at,payload) VALUES('wal_row','a','2026-10-06T00:00:00Z','{}')")
db.commit()
os._exit(0)
"""
            proc = subprocess.run([sys.executable, "-B", "-c", script, str(wal_db)], capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            self.assertTrue(Path(str(wal_db) + "-wal").stat().st_size > 0)

            before_wal = Path(str(wal_db) + "-wal").read_bytes()
            before_main = wal_db.read_bytes()
            with patch.object(admin, "_clone_image", wraps=admin._clone_image) as clone_spy:
                actual = admin._logical_identity(wal_db)
            self.assertEqual(clone_spy.call_count, 1)
            self.assertEqual(actual, _reference_logical_identity(wal_db))
            # Original files untouched
            self.assertEqual(wal_db.read_bytes(), before_main)
            self.assertEqual(Path(str(wal_db) + "-wal").read_bytes(), before_wal)

            # With zero sidecars, _clone_image is NOT called!
            expected_tricky = _reference_logical_identity(tricky_db)
            with patch.object(admin, "_clone_image", wraps=admin._clone_image) as clone_spy:
                self.assertEqual(admin._logical_identity(tricky_db), expected_tricky)
            self.assertEqual(clone_spy.call_count, 0)

    def test_identity_through_symlinked_parent(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            tricky_dir = root / "dir with space#1%20"
            tricky_dir.mkdir()
            tricky_db = tricky_dir / "plan#db%20.sqlite"
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", tricky_db)
            expected_tricky = _reference_logical_identity(tricky_db)
            parent_alias = root / "parent-alias"
            self._symlink(parent_alias, tricky_dir, directory=True)
            aliased_db = parent_alias / tricky_db.name
            sql_seen: list[str] = []
            real_connect = admin.sqlite3.connect

            def traced_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(sql_seen.append)
                return conn

            with patch.object(admin.sqlite3, "connect", side_effect=traced_connect):
                self.assertEqual(admin._logical_identity(aliased_db), expected_tricky)
            self.assertFalse(any("mmap_size" in stmt.lower() for stmt in sql_seen))

    def test_types_edge_cases_empty_tables_multibatch_and_error_parity(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "types.sqlite"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("CREATE TABLE empty_tbl (a TEXT, b INTEGER)")
                db.execute("CREATE TABLE \"weird\"\"name\" (k INTEGER PRIMARY KEY, v ANY)")
                db.execute(
                    "CREATE TABLE installation (id INTEGER PRIMARY KEY, authority_kind TEXT, restore_cutoff TEXT)"
                )
                db.execute("INSERT INTO installation VALUES (1, 'backup', 'old-cutoff')")
                edge_values = [
                    None,
                    0,
                    -1,
                    -(2**62),
                    2**62,
                    0.0,
                    -0.0,
                    3.141592653589793,
                    -1e-12,
                    1e20,
                    "",
                    'quote"slash\\newline\ntab\tctrl\x01\x1f',
                    "café naïve 日本語 한국어 🚀👨‍👩‍👧‍👦",
                    "[]{},: true false null",
                ]
                # > 300 rows so fetchmany(128) executes 3 batches (128, 128, remainder)
                rows = [(i, edge_values[i % len(edge_values)]) for i in range(1, 310)]
                db.executemany('INSERT INTO "weird""name" VALUES (?, ?)', rows)
                db.commit()

            self.assertEqual(admin._logical_identity(db_path), _reference_logical_identity(db_path))
            for cutoff in (None, "new:cutoff:1", "café-cutoff"):
                meta = {"restore_cutoff": cutoff}
                self.assertEqual(
                    admin._logical_identity(db_path, original_metadata=meta),
                    _reference_logical_identity(db_path, original_metadata=meta),
                )

            # BLOB raises TypeError identically to json.dumps
            blob_db = root / "blob.sqlite"
            shutil.copyfile(db_path, blob_db)
            with closing(sqlite3.connect(blob_db)) as db:
                db.execute('INSERT INTO "weird""name" VALUES (999, ?)', (b"\x00\xffraw",))
                db.commit()
            with self.assertRaises(TypeError):
                _reference_logical_identity(blob_db)
            with self.assertRaises(TypeError):
                admin._logical_identity(blob_db)

            # Missing key in original_metadata raises KeyError
            with self.assertRaises(KeyError):
                admin._logical_identity(db_path, original_metadata={})

            # Missing column in installation raises OperationalError
            bad_col = root / "bad_col.sqlite"
            with closing(sqlite3.connect(bad_col)) as db:
                db.execute("CREATE TABLE installation (id INTEGER PRIMARY KEY, authority_kind TEXT)")
                db.execute("INSERT INTO installation VALUES (1, 'backup')")
                db.commit()
            with self.assertRaises(sqlite3.OperationalError):
                _reference_logical_identity(bad_col, original_metadata={"restore_cutoff": None})
            with self.assertRaises(sqlite3.OperationalError):
                admin._logical_identity(bad_col, original_metadata={"restore_cutoff": None})

            # Missing installation table raises OperationalError
            no_inst = root / "no_inst.sqlite"
            with closing(sqlite3.connect(no_inst)) as db:
                db.execute("CREATE TABLE other (x TEXT)")
                db.commit()
            with self.assertRaises(sqlite3.OperationalError):
                admin._logical_identity(no_inst, original_metadata={"restore_cutoff": None})

            # View named installation raises OperationalError (same as UPDATE on a view)
            view_inst = root / "view_inst.sqlite"
            with closing(sqlite3.connect(view_inst)) as db:
                db.execute("CREATE TABLE backing (authority_kind TEXT, restore_cutoff TEXT)")
                db.execute("CREATE VIEW installation AS SELECT authority_kind, restore_cutoff FROM backing")
                db.commit()
            with self.assertRaises(sqlite3.OperationalError):
                _reference_logical_identity(view_inst, original_metadata={"restore_cutoff": None})
            with self.assertRaises(sqlite3.OperationalError):
                admin._logical_identity(view_inst, original_metadata={"restore_cutoff": None})

    def test_symlinks_refused_for_main_and_every_sidecar(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            for suffix in ("", "-wal", "-shm", "-journal"):
                target_db = root / f"sym_{suffix or 'main'}.sqlite"
                if suffix:
                    shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", target_db)
                self._symlink(Path(str(target_db) + suffix), root / "nonexistent-target")
                with self.assertRaises(DomainError) as err:
                    admin._logical_identity(target_db)
                self.assertEqual(err.exception.code, "invalid")

    def test_bounded_memory_on_large_db(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "big.sqlite"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("PRAGMA synchronous=OFF")
                db.execute("PRAGMA journal_mode=MEMORY")
                db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, payload TEXT)")
                chunk = "x" * 4000
                # ~20 MB table (~5,000 rows x 4 KB)
                db.executemany("INSERT INTO events(payload) VALUES (?)", [(chunk,)] * 5000)
                db.commit()
                db.execute("PRAGMA journal_mode=DELETE")
            self.assertGreater(db_path.stat().st_size, 18 * 1024 * 1024)

            expected = _reference_logical_identity(db_path)
            gc.collect()
            tracemalloc.start()
            try:
                actual = admin._logical_identity(db_path)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertEqual(actual, expected)
            # Peak Python heap must stay strictly bounded (well under 4 MB for a >18 MB DB;
            # the legacy implementation allocates >55 MB on this fixture).
            self.assertLess(peak, 4 * 1024 * 1024)


class TestLinearMigrateStage(unittest.TestCase):
    def test_migration_uses_disk_journal_for_table_rebuild(self):
        modes = []

        class JournalProbe(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql.startswith("BEGIN IMMEDIATE"):
                    modes.append(super().execute("PRAGMA journal_mode").fetchone()[0])
                return super().execute(sql, *args, **kwargs)

        with TemporaryDirectory() as td:
            stage = Path(td) / "stage.sqlite"
            self._seed_v1_orphans(stage, 1, 3)
            meta = inspect_image(stage, versions=(1, 2))
            connect = sqlite3.connect
            with patch.object(admin.sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, factory=JournalProbe, **kw)):
                admin._migrate_stage(stage, meta)
            self.assertEqual(modes, ["delete"])

    def test_migration_memory_tracks_the_cohort_not_the_whole_registry(self):
        def migrate(stage, count):
            self._seed_v1_orphans(stage, 1, 3)
            with closing(sqlite3.connect(stage)) as db:
                host = db.execute("SELECT host_id FROM installation").fetchone()[0]
                db.executemany(
                    "INSERT INTO resources(resource_id,host_id,kind,canonical_path,status,created_at) "
                    "VALUES(?,?,'workspace',?,'active','t')",
                    ((f"other-{i}", host, f"/unused/{i}") for i in range(count)),
                )
                db.commit()
            meta = inspect_image(stage, versions=(1, 2))
            tracemalloc.start()
            try:
                admin._migrate_stage(stage, meta)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            with closing(sqlite3.connect(stage)) as db:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                members = db.execute("SELECT * FROM absent_host_work_members ORDER BY rowid").fetchall()
            return peak, members

        with TemporaryDirectory() as td:
            small, expected = migrate(Path(td) / "small.sqlite", 0)
            large, actual = migrate(Path(td) / "large.sqlite", 6000)
            self.assertEqual(actual, expected)
            self.assertLess(large - small, 1024 * 1024)

    def _seed_v1_orphans(self, path: Path, n_orphans: int, uses_per_orphan: int) -> None:
        shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            host_id = db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
            ts = "2026-10-06T00:00:00+00:00"
            for i in range(n_orphans):
                surv = f"t-res-surv-{i}"
                db.execute(
                    "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                    "VALUES(?,?, 'workspace', NULL, NULL, ?, 'active', ?)",
                    (surv, host_id, f"/synthetic/mig/{i}", ts),
                )
                if i % 2 == 0:
                    r1, r2 = f"t-res-r1-{i}", f"t-res-r2-{i}"
                    db.execute(
                        "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                        "VALUES(?,?, 'workspace', NULL, NULL, ?, 'retired', ?)",
                        (r1, host_id, f"/synthetic/mig/{i}/r1", ts),
                    )
                    db.execute(
                        "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                        "VALUES(?,?, 'workspace', NULL, NULL, ?, 'retired', ?)",
                        (r2, host_id, f"/synthetic/mig/{i}/r2", ts),
                    )
                    db.execute("INSERT INTO resource_redirects VALUES(?,?,?)", (r1, r2, ts))
                    db.execute("INSERT INTO resource_redirects VALUES(?,?,?)", (r2, surv, ts))
                    parent_res = r1
                    member_rids = (r1, r2, surv)
                else:
                    parent_res = surv
                    member_rids = (surv,)
                wid = f"t-work-{i}"
                db.execute(
                    "INSERT INTO absent_host_work(absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at) "
                    "VALUES(?,?,?,'workspace',?,'unresolved',?)",
                    (wid, host_id, parent_res, f"actor-{i}", ts),
                )
                for j in range(uses_per_orphan):
                    rid = member_rids[j % len(member_rids)]
                    status = "released" if j % 3 == 0 else "unresolved"
                    db.execute(
                        "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at) "
                        "VALUES(?,?,NULL,NULL,?,'workspace',?,?)",
                        (f"t-use-{i}-{j}", rid, wid, status, ts),
                    )
            db.commit()

    def test_exact_row_for_row_parity_with_redirects_and_no_n_plus_one_queries(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            src = root / "seeded_v1.sqlite"
            self._seed_v1_orphans(src, n_orphans=30, uses_per_orphan=12)
            meta = inspect_image(src, versions=(1, 2))

            ref_stage = root / "ref.sqlite"
            new_stage = root / "new.sqlite"
            shutil.copyfile(src, ref_stage)
            shutil.copyfile(src, new_stage)

            _reference_migrate_stage(ref_stage, meta)

            statements: list[str] = []
            real_connect = admin.sqlite3.connect

            def traced_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            with patch.object(admin.sqlite3, "connect", side_effect=traced_connect):
                admin._migrate_stage(new_stage, meta)

            self.assertEqual(_dump_tables_normalized(new_stage), _dump_tables_normalized(ref_stage))
            # Verify no N+1 queries against resources or resource_redirects
            res_selects = [s for s in statements if "FROM resources" in s and s.lstrip().upper().startswith("SELECT")]
            redir_selects = [s for s in statements if "FROM resource_redirects" in s and s.lstrip().upper().startswith("SELECT")]
            self.assertEqual(len(res_selects), 1)
            self.assertEqual(len(redir_selects), 1)
            with closing(sqlite3.connect(new_stage)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_semantic_refusal_parity_and_clean_rollback(self):
        cases = (
            ("resource-less", "invalid"),
            ("empty-actor", "invalid"),
            ("wrong-host", "invalid"),
            ("no-members", "invalid"),
            ("mismatched-member", "invalid"),
            ("missing-member-resource", "invalid"),
            ("wrong-member-scope", "invalid"),
            ("unknown-parent-resource", "not_found"),
            ("retired-without-redirect", "held"),
            ("redirect-cycle", "held"),
        )
        for case, expected_code in cases:
            with self.subTest(case=case), TemporaryDirectory() as td:
                root = Path(td)
                src = root / "v1.sqlite"
                shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", src)
                meta = inspect_image(src, versions=(1, 2))
                with closing(sqlite3.connect(src)) as db, db:
                    db.execute("PRAGMA foreign_keys=OFF")
                    host_id = db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
                    if case == "resource-less":
                        db.execute("UPDATE absent_host_work SET resource_id=NULL")
                    elif case == "empty-actor":
                        db.execute("UPDATE absent_host_work SET declared_identity='   '")
                    elif case == "wrong-host":
                        db.execute("UPDATE absent_host_work SET host_id='other-host'")
                    elif case == "no-members":
                        db.execute("DELETE FROM resource_uses WHERE absent_work_id IS NOT NULL")
                    elif case == "mismatched-member":
                        other = db.execute(
                            "SELECT resource_id FROM resources WHERE kind='workspace' "
                            "AND resource_id != (SELECT resource_id FROM absent_host_work) LIMIT 1"
                        ).fetchone()[0]
                        db.execute("UPDATE resource_uses SET resource_id=? WHERE absent_work_id IS NOT NULL", (other,))
                    elif case == "missing-member-resource":
                        db.execute("UPDATE resource_uses SET resource_id='ghost-res' WHERE absent_work_id IS NOT NULL")
                    elif case == "wrong-member-scope":
                        db.execute("DROP TRIGGER IF EXISTS trg_resource_uses_scope_update")
                        db.execute("UPDATE resource_uses SET scope='external' WHERE absent_work_id IS NOT NULL")
                    elif case == "unknown-parent-resource":
                        db.execute("UPDATE absent_host_work SET resource_id='missing-parent-res'")
                    elif case == "retired-without-redirect":
                        db.execute(
                            "UPDATE resources SET status='retired' WHERE resource_id=(SELECT resource_id FROM absent_host_work)"
                        )
                    elif case == "redirect-cycle":
                        rid = db.execute("SELECT resource_id FROM absent_host_work").fetchone()[0]
                        db.execute("DROP TRIGGER IF EXISTS trg_resource_redirects_no_cycle_insert")
                        db.execute(
                            "INSERT INTO resources(resource_id,host_id,kind,status,created_at) VALUES('cyc-b',?,'workspace','retired','t')",
                            (host_id,),
                        )
                        db.execute("UPDATE resources SET status='retired' WHERE resource_id=?", (rid,))
                        db.execute("INSERT INTO resource_redirects VALUES(?,'cyc-b','t')", (rid,))
                        db.execute("INSERT INTO resource_redirects VALUES('cyc-b',?,'t')", (rid,))

                ref_stage = root / "ref.sqlite"
                new_stage = root / "new.sqlite"
                shutil.copyfile(src, ref_stage)
                shutil.copyfile(src, new_stage)
                before_dump = _dump_tables_normalized(new_stage) if case not in ("missing-member-resource", "unknown-parent-resource", "redirect-cycle", "wrong-member-scope") else None

                with self.assertRaises(DomainError) as ref_err:
                    _reference_migrate_stage(ref_stage, meta)
                with self.assertRaises(DomainError) as new_err:
                    admin._migrate_stage(new_stage, meta)
                self.assertEqual(new_err.exception.code, expected_code)
                self.assertEqual(new_err.exception.code, ref_err.exception.code)
                self.assertEqual(new_err.exception.message, ref_err.exception.message)

                with closing(sqlite3.connect(new_stage)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                    self.assertEqual(db.execute("SELECT schema_version FROM installation").fetchone()[0], 1)
                if before_dump is not None:
                    self.assertEqual(_dump_tables_normalized(new_stage), before_dump)

    def test_redirect_resolution_is_strictly_linear_on_shortest_first_chains_and_preserves_errors(self):
        from adaptive_planning import resources

        host = "h1"
        # 1. Shortest-first lookup scaling on 128, 256, and 512 chained resources: O(N), not O(N^2)
        for n in (128, 256, 512):
            with self.subTest(chain_length=n):
                table: dict[str, tuple[str, str, str, str | None]] = {
                    "r0": (host, "workspace", "active", None),
                }
                for i in range(1, n):
                    table[f"r{i}"] = (host, "workspace", "retired", f"r{i - 1}")
                calls = 0

                def counting_lookup(rid: str):
                    nonlocal calls
                    calls += 1
                    return table.get(rid)

                roots: dict[str, tuple[str, str]] = {}
                for i in range(n):
                    self.assertEqual(
                        admin._resolve_migration_resource_id(f"r{i}", host, counting_lookup, roots),
                        "r0",
                    )
                self.assertEqual(calls, n)
                # Cached second pass performs zero lookups
                for i in range(n):
                    self.assertEqual(
                        admin._resolve_migration_resource_id(f"r{i}", host, counting_lookup, roots),
                        "r0",
                    )
                self.assertEqual(calls, n)

        # 2. Cached suffix kind mismatch + cycle/dangling/host/status error parity with resources._resolve_identity
        def check_error_parity(
            table: dict[str, tuple[str, str, str, str | None]],
            rid: str,
            expected_code: str,
            prewarm: tuple[str, ...] = (),
        ) -> None:
            roots: dict[str, tuple[str, str]] = {}
            for pre in prewarm:
                admin._resolve_migration_resource_id(pre, host, table.get, roots)
            with self.assertRaises(DomainError) as ref_err:
                resources._resolve_identity(rid, host, table.get, {})
            with self.assertRaises(DomainError) as new_err:
                admin._resolve_migration_resource_id(rid, host, table.get, roots)
            self.assertEqual(new_err.exception.code, expected_code)
            self.assertEqual(new_err.exception.code, ref_err.exception.code)
            self.assertEqual(new_err.exception.message, ref_err.exception.message)
            self.assertNotIn(rid, roots)

        # Cached suffix has kind='workspace', incoming retired node has kind='repository'
        check_error_parity(
            {
                "surv": (host, "workspace", "active", None),
                "bad_kind": (host, "repository", "retired", "surv"),
            },
            "bad_kind",
            "held",
            prewarm=("surv",),
        )
        check_error_parity({}, "missing", "not_found")
        check_error_parity({"foreign": ("other-host", "workspace", "active", None)}, "foreign", "invalid")
        check_error_parity(
            {
                "a": (host, "workspace", "retired", "b"),
                "b": ("other-host", "workspace", "active", None),
            },
            "a",
            "held",
        )
        check_error_parity({"a": (host, "workspace", "retired", "missing")}, "a", "held")
        check_error_parity({"a": (host, "workspace", "retired", "a")}, "a", "held")
        check_error_parity(
            {
                "a": (host, "workspace", "retired", "b"),
                "b": (host, "workspace", "retired", "a"),
            },
            "a",
            "held",
        )
        check_error_parity({"a": (host, "workspace", "active", "b"), "b": (host, "workspace", "active", None)}, "a", "held")
        check_error_parity({"a": (host, "workspace", "retired", None)}, "a", "held")

        # 3. Full _migrate_stage parity on a 128-node shortest-first redirect chain
        with TemporaryDirectory() as td:
            root = Path(td)
            src = root / "chain128.sqlite"
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", src)
            with closing(sqlite3.connect(src)) as db:
                db.execute("PRAGMA foreign_keys=OFF")
                inst_host = db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
                ts = "2026-10-06T00:00:00+00:00"
                db.execute(
                    "INSERT INTO resources(resource_id,host_id,kind,status,created_at) VALUES('c0',?,'workspace','active',?)",
                    (inst_host, ts),
                )
                for i in range(1, 128):
                    db.execute(
                        "INSERT INTO resources(resource_id,host_id,kind,status,created_at) VALUES(?,?,'workspace','retired',?)",
                        (f"c{i}", inst_host, ts),
                    )
                    db.execute("INSERT INTO resource_redirects VALUES(?,?,?)", (f"c{i}", f"c{i - 1}", ts))
                for i in range(128):
                    wid = f"chain-work-{i:03d}"
                    db.execute(
                        "INSERT INTO absent_host_work VALUES(?,?,?,'workspace','worker','unresolved',?)",
                        (wid, inst_host, f"c{i}", ts),
                    )
                    db.execute(
                        "INSERT INTO resource_uses VALUES(?,?,NULL,NULL,?,'workspace','unresolved',?)",
                        (f"chain-use-{i:03d}", f"c{i}", wid, ts),
                    )
                db.commit()
            meta = inspect_image(src, versions=(1, 2))
            ref_stage = root / "ref.sqlite"
            new_stage = root / "new.sqlite"
            shutil.copyfile(src, ref_stage)
            shutil.copyfile(src, new_stage)
            _reference_migrate_stage(ref_stage, meta)
            admin._migrate_stage(new_stage, meta)
            self.assertEqual(_dump_tables_normalized(new_stage), _dump_tables_normalized(ref_stage))


class TestCopyColdBackupAndPR55Preservation(unittest.TestCase):
    def test_cold_backup_stops_mid_copy_on_a_slow_destination(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            auth = root / "planning.sqlite"
            dest = root / "backup.sqlite"
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", auth)
            with closing(sqlite3.connect(auth)) as db:
                db.execute("INSERT INTO events(kind,actor,published_at,payload) "
                           "VALUES('large','a','t',json_quote(hex(zeroblob(6000000))))")
                db.commit()
            sizes = []

            def now():
                # The deadline passes as soon as the first batch reaches disk.
                size = next(root.glob(".planning-backup-*")).stat().st_size
                sizes.append(size)
                return admin.BACKUP_SECONDS + 1 if size else 0

            with patch.object(admin, "time") as clock:
                clock.monotonic.side_effect = now
                with self.assertRaises(DomainError) as error:
                    admin._cold_backup(auth, dest)
            self.assertEqual(error.exception.code, "busy")
            self.assertGreater(max(sizes), 0)
            self.assertLess(max(sizes), auth.stat().st_size)
            self.assertFalse(dest.exists())
            self.assertFalse(list(root.glob(".planning-backup-*")))

    def test_cold_backup_zero_sidecar_and_wal_fallback_paths_and_deadline(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            inst = root / "inst"
            with make_service(inst) as f:
                f.create(steps=(step("a"),))
                auth = f.store.path

            # 1. Zero-sidecar fast path (WAL header, zero sidecars on disk)
            meta = inspect_image(auth)
            dest1 = root / "cold1.sqlite"
            with maintenance_ownership(inst), patch.object(admin, "_clone_image", wraps=admin._clone_image) as clone_spy:
                digest1 = admin._cold_backup(auth, dest1)
            self.assertEqual(clone_spy.call_count, 0)
            self.assertEqual(digest1, admin._digest(dest1))
            self.assertEqual(admin._logical_identity(dest1, original_metadata=meta), admin._logical_identity(auth))
            with closing(sqlite3.connect(dest1)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(db.execute("SELECT authority_kind FROM installation").fetchone()[0], "backup")
            self.assertFalse(list(root.glob(".planning-backup-*")))

            # 2. BACKUP_SECONDS=0 refuses without leaving partial artifact
            dest_exp = root / "expired.sqlite"
            with maintenance_ownership(inst), patch.object(admin, "BACKUP_SECONDS", 0):
                with self.assertRaises(DomainError) as err:
                    admin._cold_backup(auth, dest_exp)
            self.assertEqual(err.exception.code, "busy")
            self.assertFalse(dest_exp.exists())
            self.assertFalse(list(root.glob(".planning-backup-*")))

            # 3. With uncheckpointed WAL sidecar, falls back to _clone_image + _copy
            script = """import sqlite3, sys, os
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute("INSERT INTO events(kind,actor,published_at,payload) VALUES('cold_wal_row','a','2026-10-06T00:00:00Z','{}')")
db.commit()
os._exit(0)
"""
            proc = subprocess.run([sys.executable, "-B", "-c", script, str(auth)], capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            self.assertTrue(Path(str(auth) + "-wal").stat().st_size > 0)
            dest2 = root / "cold2.sqlite"
            with maintenance_ownership(inst), patch.object(admin, "_clone_image", wraps=admin._clone_image) as clone_spy:
                digest2 = admin._cold_backup(auth, dest2)
            self.assertEqual(clone_spy.call_count, 1)
            self.assertEqual(digest2, admin._digest(dest2))
            with closing(sqlite3.connect(dest2)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='cold_wal_row'").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_restore_and_migrate_eliminate_redundant_stage_inspections_while_enforcing_pr55(self):
        import adaptive_planning.store as store_mod

        with TemporaryDirectory() as td:
            root = Path(td)
            # 1. Restore skips intermediate _copy inspect and duplicate _replace_authority stage inspect
            inst = root / "restore_inst"
            with make_service(inst) as f:
                f.create(creation_id="first")
                src_bkp = root / "src.sqlite"
                admin.backup_database(f.store, src_bkp)
                f.create(creation_id="second")

            inspected_names: list[str] = []
            real_inspect = store_mod.inspect_image

            def spy_inspect(path, *args, **kwargs):
                inspected_names.append(Path(path).name)
                return real_inspect(path, *args, **kwargs)

            with patch.object(store_mod, "inspect_image", side_effect=spy_inspect):
                admin.restore_database(Config(inst), src_bkp, preserve_current=root / "preserved.sqlite")

            restore_stage_inspections = [n for n in inspected_names if n.startswith(".planning-restore-")]
            self.assertEqual(len(restore_stage_inspections), 1)
            # PR #55 preserved retention inspection still ran
            self.assertTrue(any(n.startswith(".planning-retain-") for n in inspected_names))

            # 2. Migrate inspects .planning-migration-* stage exactly once (not twice)
            mig_dir = root / "mig_inst"
            mig_dir.mkdir(mode=0o700)
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", mig_dir / "planning.sqlite")
            inspected_names.clear()
            with patch.object(store_mod, "inspect_image", side_effect=spy_inspect):
                admin.migrate_installation(Config(mig_dir), root / "mig_backups")
            mig_stage_inspections = [n for n in inspected_names if n.startswith(".planning-migration-")]
            self.assertEqual(len(mig_stage_inspections), 1)
            self.assertTrue(any(n.startswith(".planning-retain-") for n in inspected_names))

    def test_pr55_retain_backup_tampering_truncation_and_rotation_still_refused(self):
        for mode in ("truncate", "tamper", "rotate"):
            with self.subTest(mode=mode), TemporaryDirectory() as td:
                root = Path(td)
                inst = root / "inst"
                with make_service(inst) as f:
                    f.create(creation_id="old")
                    old_bkp = root / "old.sqlite"
                    admin.backup_database(f.store, old_bkp)
                    latest = f.create(creation_id="new").current_metadata.plan_id

                preserved = root / "preserved.sqlite"
                with patch.object(admin, "_normalize_target", side_effect=OSError("crash")):
                    with self.assertRaises(OSError):
                        admin.restore_database(Config(inst), old_bkp, preserve_current=preserved)

                manifest_path = inst / admin.MANIFEST_FILENAME
                manifest = json.loads(manifest_path.read_text())
                retained = inst / f".planning-preserved-{manifest['preserved_sha256']}.sqlite"
                self.assertTrue(retained.is_file())

                if mode == "truncate":
                    retained.write_bytes(b"")
                elif mode == "tamper":
                    raw = bytearray(retained.read_bytes())
                    raw[-1] ^= 0xFF
                    retained.write_bytes(bytes(raw))
                else:
                    # Legacy manifest pointing at rotated same-host backup
                    retained.unlink()
                    shutil.copyfile(old_bkp, preserved)
                    manifest["preserved_sha256"] = admin._digest(preserved)
                    admin._manifest_write(inst, manifest)

                with self.assertRaises(DomainError) as err:
                    admin.recover_maintenance(Config(inst), operation_id=manifest["operation_id"], decision="finish")
                self.assertEqual(err.exception.code, "invalid")
                self.assertTrue(manifest_path.exists())
                with closing(sqlite3.connect(inst / "planning.sqlite")) as db:
                    self.assertIn((latest,), db.execute("SELECT plan_id FROM plans").fetchall())

    def test_stage_truncation_during_authority_hashing_or_retention_fails_closed(self):
        for op, when in (
            ("migrate", "authority-hash"),
            ("restore", "authority-hash"),
            ("restore", "retain-backup"),
        ):
            with self.subTest(op=op, when=when), TemporaryDirectory() as td:
                root = Path(td)
                inst = root / "inst"
                auth = inst / "planning.sqlite"
                if op == "migrate":
                    inst.mkdir(mode=0o700)
                    shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", auth)
                    stage_prefix = ".planning-migration-"
                else:
                    with make_service(inst) as f:
                        f.create(creation_id="old")
                        src_bkp = root / "src.sqlite"
                        admin.backup_database(f.store, src_bkp)
                        latest = f.create(creation_id="new").current_metadata.plan_id
                    stage_prefix = ".planning-restore-"

                before_bytes = auth.read_bytes()
                real_identity = admin._logical_identity
                truncated = False

                def truncating_identity(path, *args, **kwargs):
                    nonlocal truncated
                    p = Path(path).resolve()
                    should_trigger = (
                        (when == "authority-hash" and p == auth.resolve())
                        or (when == "retain-backup" and p.name.startswith(".planning-retain-"))
                    )
                    if should_trigger and not truncated:
                        stages = list(inst.glob(f"{stage_prefix}*"))
                        self.assertEqual(len(stages), 1)
                        with stages[0].open("r+b") as handle:
                            handle.truncate(8192)
                        truncated = True
                    return real_identity(path, *args, **kwargs)

                with patch.object(admin, "_logical_identity", side_effect=truncating_identity):
                    with self.assertRaises(DomainError) as err:
                        if op == "migrate":
                            admin.migrate_installation(Config(inst), root / "backups")
                        else:
                            admin.restore_database(Config(inst), src_bkp, preserve_current=root / "pres.sqlite")

                self.assertTrue(truncated)
                self.assertEqual(err.exception.code, "invalid")
                self.assertFalse((inst / admin.MANIFEST_FILENAME).exists())
                self.assertFalse(list(inst.glob(f"{stage_prefix}*")))
                self.assertEqual(auth.read_bytes(), before_bytes)
                if op == "migrate":
                    with closing(sqlite3.connect(auth)) as db:
                        self.assertEqual(db.execute("SELECT schema_version FROM installation").fetchone()[0], 1)
                else:
                    with closing(sqlite3.connect(auth)) as db:
                        self.assertIn((latest,), db.execute("SELECT plan_id FROM plans").fetchall())

    def test_recover_maintenance_rejects_invalid_utf8_and_blob_payloads_after_interrupted_publish(self):
        for corruption in ("invalid-utf8", "blob"):
            with self.subTest(corruption=corruption), TemporaryDirectory() as td:
                root = Path(td)
                inst = root / "inst"
                with make_service(inst) as f:
                    f.create(creation_id="old")
                    bad_bkp = root / "bad.sqlite"
                    admin.backup_database(f.store, bad_bkp)
                    f.create(creation_id="new")

                # Inject an event payload that passes SQLite PRAGMA integrity_check but
                # fails logical-identity UTF-8 decoding / JSON encoding.
                with closing(sqlite3.connect(bad_bkp)) as db, db:
                    if corruption == "invalid-utf8":
                        db.execute(
                            "INSERT INTO events(kind,actor,published_at,payload) "
                            "VALUES('corrupt_utf8','test','2026-10-06T00:00:00Z', CAST(X'fffe' AS TEXT))"
                        )
                    else:
                        db.execute(
                            "INSERT INTO events(kind,actor,published_at,payload) "
                            "VALUES('corrupt_blob','test','2026-10-06T00:00:00Z', X'deadbeef')"
                        )
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

                auth = inst / "planning.sqlite"
                actual_replace = os.replace

                def crash_after_publish(src, dst, *args, **kwargs):
                    res = actual_replace(src, dst, *args, **kwargs)
                    if Path(dst).resolve() == auth.resolve():
                        raise OSError("crash after publish")
                    return res

                with patch("adaptive_planning.admin.os.replace", side_effect=crash_after_publish):
                    with self.assertRaises(OSError):
                        admin.restore_database(Config(inst), bad_bkp, preserve_current=root / "pres.sqlite")

                manifest_path = inst / admin.MANIFEST_FILENAME
                self.assertTrue(manifest_path.is_file())
                manifest = json.loads(manifest_path.read_text())
                self.assertEqual(admin._digest(auth), manifest["stage_sha256"])

                for decision in ("finish", "rollback"):
                    with self.subTest(decision=decision):
                        with self.assertRaises(DomainError) as err:
                            admin.recover_maintenance(
                                Config(inst), operation_id=manifest["operation_id"], decision=decision
                            )
                        self.assertEqual(err.exception.code, "invalid")
                        self.assertTrue(manifest_path.is_file())

    def test_recover_maintenance_always_validates_authority_identity_on_healthy_published_finish(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            inst = root / "inst"
            with make_service(inst) as f:
                f.create(creation_id="old")
                old_bkp = root / "old.sqlite"
                admin.backup_database(f.store, old_bkp)
                f.create(creation_id="new")
            auth = inst / "planning.sqlite"
            actual_replace = os.replace

            def crash_after_publish(src, dst, *args, **kwargs):
                res = actual_replace(src, dst, *args, **kwargs)
                if Path(dst).resolve() == auth.resolve():
                    raise OSError("crash after publish")
                return res

            with patch("adaptive_planning.admin.os.replace", side_effect=crash_after_publish):
                with self.assertRaises(OSError):
                    admin.restore_database(Config(inst), old_bkp, preserve_current=root / "pres.sqlite")

            op_id = json.loads((inst / admin.MANIFEST_FILENAME).read_text())["operation_id"]
            identity_paths: list[Path] = []
            real_id = admin._logical_identity

            def spy_id(path, *args, **kwargs):
                identity_paths.append(Path(path).resolve())
                return real_id(path, *args, **kwargs)

            with patch.object(admin, "_logical_identity", side_effect=spy_id):
                admin.recover_maintenance(Config(inst), operation_id=op_id, decision="finish")

            self.assertIn(auth.resolve(), identity_paths)
            self.assertTrue(any(p.name.startswith(".planning-preserved-") for p in identity_paths))


if __name__ == "__main__":
    unittest.main()
