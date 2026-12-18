#!/usr/bin/env python3

#  Tests for elixir/data_duckdb.py
#
#  This file is part of Elixir, a source code cross-referencer.
#
#  Elixir is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Elixir is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with Elixir.  If not, see <http://www.gnu.org/licenses/>.
#
#  SPDX-License-Identifier: AGPL-3.0-or-later

import hashlib
import os
import shutil
import subprocess
import sys

import duckdb
import pytest

from elixir import data_duckdb as dd

# Like update.py: the tables of facts are filled through their staging table
FACT_TABLES = ("version_objects", "defs", "refs", "docs")


def insert(conn, table, rows):
    target = conn.table(table + "_stage" if table in FACT_TABLES else table)
    for row in rows:
        target.insert(row)


defTypeR = {
    "c": "config",
    "d": "define",
    "e": "enum",
    "E": "enumerator",
    "f": "function",
    "l": "label",
    "M": "macro",
    "m": "member",
    "p": "prototype",
    "s": "struct",
    "t": "typedef",
    "u": "union",
    "v": "variable",
    "x": "externvar",
}


def synthetic_dataset():
    """All the families, a macro, doc comments and two versions"""
    blobs = [
        (i, hashlib.sha1(f"blob{i}".encode()).digest(), name)
        for i, name in enumerate(("a.c", "b.c", "d.dts", "l.lds", "s.S", "doc.rst"))
    ]
    versions = [(0, "v5.4"), (1, "v6.0")]
    version_objects = [
        (0, 0, "a.c"),
        (0, 1, "b.c"),
        (0, 2, "dev.dts"),
        (0, 3, "kernel.lds"),
        (1, 0, "a.c"),
        (1, 1, "b.c"),
        (1, 4, "entry.S"),
        (1, 5, "doc.rst"),
    ]

    defs, refs, docs = [], [], []
    idents = []
    names = ("u32", "main", "FOO", "bar", "end")
    fams_of = {"u32": ("C", "K"), "main": ("C",), "FOO": ("K",), "bar": ("D",), "end": ("M",)}
    for identid, name in enumerate(names):
        def_fams = macro_fams = 0
        for n, fam in enumerate(fams_of[name]):
            fam_bit = dd.FAM_BITS[fam]
            def_fams |= fam_bit
            # one def per family, FOO is a macro in K
            deftype = (
                "macro"
                if name == "FOO"
                else defTypeR[{"C": "f", "K": "d", "D": "s", "M": "l"}[fam]]
            )
            if deftype == "macro":
                macro_fams |= fam_bit
            defs.append((identid, n, 100 + n, deftype, fam))
        idents.append((identid, name, def_fams, macro_fams, True, False))
        for n, fam in enumerate("CDKMB"):
            refs.append((identid, (n + identid) % 6, 10 * n + identid, fam))
    docs = [(0, 0, 3, "C"), (2, 0, 7, "K"), (3, 2, 42, "D"), (0, 5, 8, "B")]
    return {
        "blobs": blobs,
        "versions": versions,
        "version_objects": version_objects,
        "idents": idents,
        "defs": defs,
        "refs": refs,
        "docs": docs,
    }


INGEST_ORDER = ("blobs", "versions", "idents", "version_objects", "defs", "refs", "docs")


def compact(conn, path):
    """What an indexing run ends with"""
    conn.close()
    dd.compact(path, f"{path}.new")
    os.replace(f"{path}.new", path)
    return dd.connect_rw(path)


def build_db(path, batches=1):
    ds = synthetic_dataset()
    conn = dd.connect_rw(path)
    for table in INGEST_ORDER:
        rows = ds[table]
        if table == "refs":
            for b in range(batches):
                insert(conn, table, rows[b::batches])
                conn = compact(conn, path)
        else:
            insert(conn, table, rows)
            if table in FACT_TABLES:
                conn = compact(conn, path)
    conn.close()
    return path


@pytest.fixture(scope="module")
def good_db(tmp_path_factory):
    return build_db(tmp_path_factory.mktemp("good") / "data.duckdb")


def copy_db(src, dst_dir, name="data.duckdb"):
    dst = dst_dir / name
    shutil.copy(src, dst)
    return dst


##################################################################################
# Determinism: two independent builds from the same input


def test_two_builds_same_hash(tmp_path, db_hash):
    a = build_db(tmp_path / "a.duckdb")
    b = build_db(tmp_path / "b.duckdb")
    assert db_hash(a) == db_hash(b)


def test_staging_batches_do_not_change_hash(tmp_path, db_hash):
    # one big stage batch vs three batches with a compaction after each
    a = build_db(tmp_path / "a.duckdb", batches=1)
    b = build_db(tmp_path / "b.duckdb", batches=3)
    assert db_hash(a) == db_hash(b)


def test_hash_is_not_vacuous(tmp_path, db_hash):
    a = build_db(tmp_path / "a.duckdb")
    b = build_db(tmp_path / "b.duckdb")
    conn = dd.connect_rw(b)
    conn.execute("INSERT INTO refs_stage VALUES (0, 0, 999, 'B')")
    conn = compact(conn, b)
    conn.close()
    assert db_hash(a) != db_hash(b)


##################################################################################
# Invariant checks


def test_invariants_clean_on_good_db(good_db):
    conn = dd.connect_ro(good_db)
    assert dd.check_invariants(conn) == []
    conn.close()


def test_invariants_valid_mid_ingestion(good_db, tmp_path):
    # Rows that are still staged are checked too
    db = copy_db(good_db, tmp_path)
    conn = dd.connect_rw(db)
    conn.execute("INSERT INTO refs_stage VALUES (0, 1, 55, 'C')")
    assert dd.check_invariants(conn) == []
    conn.close()


@pytest.mark.parametrize("table", ["blobs", "idents", "versions"])
def test_id_denseness_violation(good_db, tmp_path, table):
    db = copy_db(good_db, tmp_path)
    conn = dd.connect_rw(db)
    gap = 100
    insert(
        conn,
        table,
        [
            {
                "blobs": (gap, b"x" * 20, "gap.c"),
                "idents": (gap, "gap", None, None, False, False),
                "versions": (gap, "v9.9"),
            }[table]
        ],
    )
    v = dd.check_invariants(conn)
    assert len(v) == 1 and v[0].startswith(f"{table}: missing ids: ")
    conn.close()


@pytest.mark.parametrize(
    "table,col,parent",
    [
        ("refs", "identid", "idents"),
        ("refs", "blobid", "blobs"),
        ("defs", "identid", "idents"),
        ("defs", "blobid", "blobs"),
        ("docs", "identid", "idents"),
        ("docs", "blobid", "blobs"),
        ("version_objects", "versionid", "versions"),
        ("version_objects", "blobid", "blobs"),
    ],
)
def test_orphan_violation(good_db, tmp_path, table, col, parent):
    db = copy_db(good_db, tmp_path)
    conn = dd.connect_rw(db)
    orphan = 1000
    # orphan id in the corrupted column, valid ids elsewhere
    row = {
        ("refs", "identid"): (orphan, 0, 1, "C"),
        ("refs", "blobid"): (0, orphan, 1, "C"),
        ("defs", "identid"): (orphan, 0, 1, "function", "C"),
        ("defs", "blobid"): (0, orphan, 1, "function", "C"),
        ("docs", "identid"): (orphan, 0, 1, "C"),
        ("docs", "blobid"): (0, orphan, 1, "C"),
        ("version_objects", "versionid"): (orphan, 0, "x.c"),
        ("version_objects", "blobid"): (0, orphan, "x.c"),
    }[(table, col)]
    insert(conn, table, [row])
    v = dd.check_invariants(conn)
    expected = [f"{table}: unknown {col}: 1"]
    # an orphan refs.identid also trips the refs-need-defs gate
    if table == "refs" and col == "identid":
        expected.append("refs: ident with no defs: 1")
    assert sorted(v) == sorted(expected)
    conn.close()


def test_refs_without_defs_violation(good_db, tmp_path):
    db = copy_db(good_db, tmp_path)
    conn = dd.connect_rw(db)
    # a legit new ident (dense, no defs) referenced by a new staged ref
    new_id = conn.execute("SELECT max(identid) + 1 FROM idents").fetchone()[0]
    insert(conn, "idents", [(new_id, "never_defined", None, None, False, False)])
    insert(conn, "refs", [(new_id, 0, 77, "C")])
    v = dd.check_invariants(conn)
    assert v == ["refs: ident with no defs: 1"]
    conn.close()


def test_compact_derives_ident_columns(tmp_path):
    db = tmp_path / "data.duckdb"
    conn = dd.connect_rw(db)
    insert(conn, "blobs", [(0, b"a" * 20, "a.c")])
    insert(
        conn,
        "idents",
        [
            (0, "u32", 15, 15, False, True),
            (1, "FOO", None, None, False, False),
            (2, "compat_only", 1, 0, True, False),
            (3, "unknown_type", None, None, False, False),
            (4, "no_defs", 1, 1, True, True),
        ],
    )
    insert(
        conn,
        "defs",
        [
            (0, 0, 1, "function", "C"),
            (0, 0, 2, "struct", "D"),
            (1, 0, 3, "macro", "K"),
            (1, 0, 4, "function", "C"),
            (2, 0, 5, "compatible", "D"),
            (3, 0, 6, "namespace", "C"),
        ],
    )
    conn = compact(conn, db)
    rows = conn.execute("FROM idents ORDER BY identid").fetchall()
    conn.close()
    C, D, K = dd.FAM_BITS["C"], dd.FAM_BITS["D"], dd.FAM_BITS["K"]
    assert rows == [
        (0, "u32", C | D, 0, True, False),
        (1, "FOO", C | K, K, True, False),
        (2, "compat_only", None, None, False, True),
        (3, "unknown_type", None, None, True, False),
        (4, "no_defs", None, None, False, False),
    ]


def test_query_hot_paths_use_idents_flags(tmp_path):
    from urllib.parse import quote

    from elixir.query import Query

    project_dir = tmp_path / "linux"
    data_dir = project_dir / "data"
    repo_dir = project_dir / "repo"
    data_dir.mkdir(parents=True)
    repo_dir.mkdir(parents=True)
    db = data_dir / "data.duckdb"
    conn = dd.connect_rw(db)
    insert(
        conn,
        "idents",
        [
            # (identid, name, def_fams, macro_fams, has_def, has_comp)
            (0, "real_c", dd.FAM_BITS["C"], 0, True, False),
            (1, "real_k", dd.FAM_BITS["K"], 0, True, False),
            (2, "macro_c", dd.FAM_BITS["C"], dd.FAM_BITS["C"], True, False),
            (3, "vendor%2Cthing", None, None, False, True),
            (4, "ghost_only", None, None, True, False),
            (5, "both", dd.FAM_BITS["C"], 0, True, True),
        ],
    )
    conn.close()

    q = Query(str(data_dir), str(repo_dir))
    try:
        # Compatible strings are no definitions
        words = {"real_c", "real_k", "macro_c", "vendor%2Cthing", "ghost_only", "both"}
        assert q._marks_for("C", words) == {"real_c", "real_k", "macro_c", "both"}
        assert q._marks_for("K", words) == {"real_k"}
        assert q._marks_for("M", words) == {"real_k"}
        assert q._marks_for("D", words) == {"macro_c"}

        assert q.autocomplete_keys("", "C") == [
            "both",
            "ghost_only",
            "macro_c",
            "real_c",
            "real_k",
        ]
        assert q.autocomplete_keys("real_", "C") == ["real_c", "real_k"]
        assert q.autocomplete_keys("zzz", "C") == []
        assert q.autocomplete_keys("", "B") == ["both", "vendor,thing"]
        assert q.autocomplete_keys("é", "C") == []

        assert q.dts_comp_exists_many(
            ["vendor%2Cthing", "real_c", "both", quote("vendor,thing")]
        ) == {"vendor%2Cthing", "both"}
    finally:
        q.close()


def test_compact_sorts_idents_by_name_and_recreates_index(tmp_path):
    db = tmp_path / "data.duckdb"
    conn = dd.connect_rw(db)
    insert(
        conn,
        "idents",
        [
            (i, name, None, None, i % 2 == 0, i % 2 == 1)
            for i, name in enumerate(["zz", "aa", "mm"])
        ],
    )
    insert(conn, "blobs", [(0, b"a" * 20, "a.c")])
    insert(conn, "refs", [(0, 0, 1, "C")])
    conn = compact(conn, db)
    assert conn.execute("SELECT count(*) FROM refs").fetchone()[0] == 1
    descents = conn.execute("""
        SELECT count(*) FROM (
            SELECT name, lag(name) OVER (ORDER BY rowid) AS prev FROM idents)
        WHERE prev IS NOT NULL AND name < prev""").fetchone()[0]
    assert descents == 0
    assert conn.execute("SELECT name FROM idents ORDER BY rowid").fetchall() == [
        ("aa",),
        ("mm",),
        ("zz",),
    ]
    indexes = conn.execute(
        "SELECT index_name FROM duckdb_indexes() WHERE table_name = 'idents'"
    ).fetchall()
    assert ("idx_idents_name",) in indexes
    conn.close()


##################################################################################
# Lock model: one rw process XOR any number of ro processes


def subprocess_connect(path, read_only):
    code = """
import sys
import duckdb
c = duckdb.connect(sys.argv[1], read_only=sys.argv[2] == "True")
print("CONNECTED", c.execute("SELECT count(*) FROM blobs").fetchone()[0])
"""
    return subprocess.run(
        [sys.executable, "-c", code, str(path), str(read_only)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_second_writer_process_fails_cleanly(tmp_path):
    db = tmp_path / "data.duckdb"
    build_db(db)
    writer = dd.connect_rw(db)
    writer.execute("SELECT 42").fetchone()  # healthy
    r = subprocess_connect(db, read_only=False)
    assert "CONNECTED" not in r.stdout and "IOException" in r.stderr
    assert r.returncode != 0
    # the surviving writer is unharmed
    assert writer.execute("SELECT count(*) FROM blobs").fetchone()[0] == 6
    writer.close()


def test_ro_process_fails_while_writer_open(tmp_path):
    db = tmp_path / "data.duckdb"
    build_db(db)
    writer = dd.connect_rw(db)
    r = subprocess_connect(db, read_only=True)
    assert "CONNECTED" not in r.stdout and "IOException" in r.stderr
    assert r.returncode != 0
    writer.close()


def test_ro_processes_coexist(tmp_path):
    db = tmp_path / "data.duckdb"
    build_db(db)
    conns = [dd.connect_ro(db) for _ in range(3)]
    for c in conns:
        assert c.execute("SELECT count(*) FROM refs").fetchone()[0] > 0
    r = subprocess_connect(db, read_only=True)  # fourth, cross-process
    assert r.stdout.startswith("CONNECTED") and r.returncode == 0
    for c in conns:
        c.close()


def test_ro_allowed_after_writer_closes(tmp_path):
    db = tmp_path / "data.duckdb"
    conn = dd.connect_rw(db)
    conn.close()
    r = subprocess_connect(db, read_only=True)
    assert r.stdout.startswith("CONNECTED") and r.returncode == 0


def test_ro_on_missing_file_raises(tmp_path):
    with pytest.raises(duckdb.IOException):
        dd.connect_ro(tmp_path / "nope.duckdb")


# Without a limit, each web process could use 80% of the RAM per project
def test_ro_memory_is_bounded(tmp_path):
    db = tmp_path / "data.duckdb"
    build_db(db)
    with dd.connect_ro(db) as conn:
        limit = conn.execute("SELECT current_setting('memory_limit')").fetchone()[0]
    assert limit == "1.8 GiB"  # 2GB


##################################################################################
# Staging and clustering discipline


def test_insert_stages_facts_leaves_main_untouched(tmp_path):
    db = tmp_path / "data.duckdb"
    conn = dd.connect_rw(db)
    insert(conn, "blobs", [(0, b"a" * 20, "a.c")])
    insert(conn, "idents", [(0, "u32", 1, 0, True, False)])
    insert(conn, "defs", [(0, 0, 1, "function", "C")])
    insert(conn, "refs", [(0, 0, 5, "C")])
    assert conn.execute("SELECT count(*) FROM refs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM defs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM refs_all").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM defs_all").fetchone()[0] == 1
    conn.close()


def test_compact_merges_and_clusters(tmp_path):
    db = tmp_path / "data.duckdb"
    conn = dd.connect_rw(db)
    insert(conn, "blobs", [(i, bytes([i]) * 20, f"{i}.c") for i in range(4)])
    insert(
        conn,
        "idents",
        [(i, f"i{i}", None, None, False, False) for i in range(4)],
    )
    rows = [(3 - i, i % 4, i, "C") for i in range(40)]  # identid descending
    insert(conn, "refs", rows)
    n_all = conn.execute("SELECT count(*) FROM refs_all").fetchone()[0]
    conn = compact(conn, db)
    assert conn.execute("SELECT count(*) FROM refs_stage").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM refs").fetchone()[0] == 40
    assert conn.execute("SELECT count(*) FROM refs_all").fetchone()[0] == n_all
    # physical clustering: storage order (rowid) is non-decreasing identid
    n = conn.execute("""
        SELECT count(*) FROM (
            SELECT identid, lag(identid) OVER (ORDER BY rowid) AS prev FROM refs)
        WHERE prev IS NOT NULL AND identid < prev""").fetchone()[0]
    assert n == 0
    conn.close()
