#  This file is part of Elixir, a source code cross-referencer.
#
#  Copyright (C) 2017--2020 Mikaël Bouillot <mikael.bouillot@bootlin.com>
#                           Maxime Chretien <maxime.chretien@bootlin.com>
#                           and contributors
#
#  Elixir is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as published
#  by the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Elixir is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with Elixir.  If not, see <http://www.gnu.org/licenses/>.

# Throughout, an "idx" is the sequential number associated with a blob.
# This is different from that blob's Git hash.
#
# Tags are indexed one at a time, the oldest first, each in one transaction:
# a tag that is in the database is complete, and the next run continues from
# the last one. The phases for a tag:
#   1. ids:    assign idx numbers to the tag's new blobs
#   2. vers:   the tag's blob paths, into version_objects
#   3. defs, docs, comps: per-blob indexing independent of each other
#   4. refs:   references to names that have a definition
#   5. comps_docs: compatibles from DT bindings docs that are in comps
#
# DuckDB allows one writer process. Workers thus send their rows as Arrow
# tables, which the parent loads while they handle the next blobs. These rows
# have a seq, as DuckDB does not read them in a given order: with it, two
# builds of the same versions have the same ids.

import multiprocessing
import os
import shutil
import time
from collections import namedtuple
from datetime import datetime

import duckdb
import pyarrow as pa

from elixir import data, families, parse, projects, repo
from elixir.lexers import get_lexer
from elixir.lexers.utils import TokenType


class UpdateError(Exception):
    """A failure of run(), with a message for the log"""


chunk_size = 256  # Max blobs per work unit; chunks() caps it further

# A container may have fewer CPUs than the host, which cpu_count() ignores
try:
    num_threads = len(os.sched_getaffinity(0)) or 1
except AttributeError:  # no affinity API on this platform
    num_threads = os.cpu_count() or 1

log_interval = 30  # seconds without a line before a tag reports its progress

bindings_dir = "Documentation/devicetree/bindings"


def chunks(items):
    # Most tags have few new blobs: share them between all workers
    size = min(chunk_size, max(1, -(-len(items) // num_threads)))
    for i in range(0, len(items), size):
        yield items[i : i + size]


last_line = 0.0  # time.monotonic() of the last line of log()


def log(msg):
    global last_line
    last_line = time.monotonic()
    print(datetime.now().strftime("[%H:%M:%S] ") + msg, flush=True)


def fmt_secs(s):
    if s < 60:
        return "%.1fs" % s
    m, sec = divmod(int(round(s)), 60)
    if m >= 60:
        return "%dh%02dm" % divmod(m, 60)
    return "%dm%02ds" % (m, sec)


# Rows sent by the workers. seq has the chunk number in its high bits, and the
# row number within the chunk in the low ones.
DEFS_SCHEMA = pa.schema(
    [
        ("seq", pa.uint64()),
        ("name", pa.string()),
        ("blobid", pa.uint32()),
        ("defline", pa.uint32()),
        ("deftype", pa.string()),
        ("family", pa.string()),
    ]
)
DOCS_SCHEMA = pa.schema(
    [
        ("seq", pa.uint64()),
        ("name", pa.string()),
        ("blobid", pa.uint32()),
        ("line", pa.uint32()),
        ("family", pa.string()),
    ]
)
REFS_SCHEMA = pa.schema(
    [("name", pa.string()), ("blobid", pa.uint32()), ("line", pa.uint32()), ("family", pa.string())]
)

# Definitions that are not indexed: very frequent variable names, and things
# redefined by #define
# TODO: allow to have per project blacklists
IDENT_BLACKLIST = """
    NULL __ adapter addr arg attr base bp buf buffer c card char chip cmd codec const count cpu
    ctx data default define desc dev driver else end endif entry err error event extern failed
    flags h host hw i id idx if index info inline int irq j len length list lock long mask mode
    msg n name net next offset ops out p pdev port priv ptr q r rc rdev reg regs req res result
    ret return retval root s sb size sizeof sk skb spec start state static status struct t tmp
    tp type val value vcpu x
""".split()

# The functions below run in worker processes, that share nothing with the
# parent. Each gives the rows of some blobs.


def run_worker(job):
    """Returns the rows of fn as an Arrow table"""
    fn, schema, chunk_no, blobs, project, repo_dir = job
    rows = fn(blobs, project, repo_dir)
    names = [name for name in schema.names if name != "seq"]
    columns = {name: [row[i] for row in rows] for i, name in enumerate(names)}
    if "seq" in schema.names:
        seq = chunk_no << 32
        columns["seq"] = range(seq, seq + len(rows))
    return pa.table(columns, schema=schema)


def _ctags_blobs(blobs):
    """(idx, filename, hash, family) of the blobs that ctags parses"""
    for idx, filename, hash in blobs:
        family = families.get_file_family(filename)
        if family in parse.DEFS_FLAGS:
            yield idx, filename, hash, family


def defs_rows(blobs, project, repo_dir):
    blobs = list(_ctags_blobs(blobs))
    out = parse.parse_defs(
        [(repo.get_blob(repo_dir, hash), filename, family) for _, filename, hash, family in blobs]
    )
    rows = []
    for (idx, _, _, family), defs in zip(blobs, out, strict=True):
        rows.extend((name, idx, line, type, family) for name, type, line in defs)
    return rows


def docs_rows(blobs, project, repo_dir):
    blobs = list(_ctags_blobs(blobs))
    out = parse.parse_docs([repo.get_blob(repo_dir, hash) for _, _, hash, _ in blobs])
    rows = []
    for (idx, _, _, family), docs in zip(blobs, out, strict=True):
        rows.extend((name, idx, line, family) for name, line in docs)
    return rows


def _compatibles(repo_dir, idx, hash, family):
    for name, line in parse.parse_compatibles(repo.get_blob(repo_dir, hash), family):
        yield name, idx, line, family


def comps_rows(blobs, project, repo_dir):
    rows = []
    for idx, filename, hash in blobs:
        family = families.get_file_family(filename)
        if family in ("C", "D"):
            rows.extend(_compatibles(repo_dir, idx, hash, family))
    return rows


def comps_docs_rows(blobs, project, repo_dir):
    rows = []
    for idx, _, hash in blobs:
        rows.extend(_compatibles(repo_dir, idx, hash, "B"))
    return rows


def refs_rows(blobs, project, repo_dir):
    """All identifiers of the files. Those without a definition are dropped
    later, in SQL."""
    rows = []
    for idx, path, hash in blobs:
        family = families.get_file_family(path)
        if family is None:
            continue

        try:
            code = repo.get_blob(repo_dir, hash).decode()
        except UnicodeDecodeError:
            code = repo.get_blob(repo_dir, hash).decode("raw_unicode_escape")

        for token_type, token, _, line in get_lexer(path, project).lex(code):
            if token_type == TokenType.IDENTIFIER:
                name = families.ident_name(token, family)
                # Only options are indexed in Makefiles
                if family != "M" or families.is_config(name):
                    rows.append((name, idx, line, family))
    return rows


# Load rows once there is this much: each load reads all names and definitions
ingest_bytes = 256 << 20


# What the phases share. next_ids has the first free id of each table, see
# read_next_ids(), and label is the one of the tag.
Ctx = namedtuple("Ctx", "conn pool project repo_dir next_ids label", defaults=(None,))


def read_next_ids(conn):
    """Only for the start of a run, then the inserts are counted: DuckDB 1.5.5
    can give an old max() after a commit"""
    ids = conn.execute("""
        SELECT (SELECT coalesce(max(blobid) + 1, 0) FROM blobs),
               (SELECT coalesce(max(versionid) + 1, 0) FROM versions),
               (SELECT coalesce(max(identid) + 1, 0) FROM idents)""").fetchone()
    return dict(zip(("blobs", "versions", "idents"), ids, strict=True))


def index_tags(ctx, tags):
    """Adds the tags to the open database of a project. Returns the number of
    new blobs."""
    conn = ctx.conn
    dts_comp = projects.PROJECTS[ctx.project].dts_comp
    known_bindings = set()  # blobids of the DT bindings already indexed
    if dts_comp and tags:
        known_bindings.update(
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT blobid FROM version_objects_all WHERE starts_with(filepath, ?)",
                [bindings_dir],
            ).fetchall()
        )

    new_blobs = 0
    for tag_no, tag in enumerate(tags, 1):
        label = "%s %s (%d/%d)" % (ctx.project, tag, tag_no, len(tags))
        start = time.monotonic()
        conn.execute("BEGIN TRANSACTION")
        try:
            blobs = index_tag(ctx._replace(label=label), dts_comp, known_bindings, tag)
            conn.execute("COMMIT")
        except BaseException as e:
            log("%s: stopped, %s; the next run starts from this tag" % (label, type(e).__name__))
            conn.execute("ROLLBACK")
            raise
        new_blobs += blobs

        log("%s: %d new blobs in %s" % (label, blobs, fmt_secs(time.monotonic() - start)))
    return new_blobs


def index_tag(ctx, dts_comp, known_bindings, tag):
    """Returns the number of new blobs"""
    conn = ctx.conn
    blobs = repo.list_blobs(ctx.repo_dir, tag)
    new_blobs, blobids = add_blobs(ctx, blobs)
    paths = add_version(ctx, tag, blobs, blobids)

    conn.execute("""
        CREATE OR REPLACE TEMP TABLE tag_defs (
            seq BIGINT, name VARCHAR, blobid INTEGER, defline INTEGER,
            deftype VARCHAR, family VARCHAR)""")
    work = list(chunks(new_blobs))
    run_phase(ctx, "defs", defs_rows, DEFS_SCHEMA, work, ingest_defs)
    run_phase(ctx, "docs", docs_rows, DOCS_SCHEMA, work, ingest_docs)
    if dts_comp:
        run_phase(ctx, "comps", comps_rows, DOCS_SCHEMA, work, ingest_comps)

    # The name defined on each line, the last one if there are many
    conn.execute("""
        CREATE OR REPLACE TEMP TABLE tag_deflines AS
        SELECT blobid, defline, arg_max(name, seq) AS name
        FROM tag_defs GROUP BY blobid, defline""")
    path_of = dict(zip(blobids, paths, strict=True))
    refs_work = [[(idx, path_of[idx], hash) for idx, _, hash in chunk] for chunk in work]
    run_phase(ctx, "refs", refs_rows, REFS_SCHEMA, refs_work, ingest_refs)

    if dts_comp:
        bindings = {}
        for (hash, _, _), blobid, path in zip(blobs, blobids, paths, strict=True):
            # These may be old blobs: files get moved into the directory
            if path.startswith(bindings_dir) and blobid not in known_bindings:
                bindings[blobid] = hash
        known_bindings.update(bindings)
        bindings_work = list(chunks([(idx, path_of[idx], hash) for idx, hash in bindings.items()]))
        run_phase(ctx, "comps_docs", comps_docs_rows, DOCS_SCHEMA, bindings_work, ingest_comps_docs)
    return len(new_blobs)


def add_blobs(ctx, blobs):
    """Gives an id to the new blobs. Returns them as (blobid, filename, hash),
    and the id of each of blobs."""
    conn = ctx.conn
    table = pa.table(
        {
            "seq": pa.array(range(len(blobs)), type=pa.uint32()),
            "blobhash": pa.array([b[0] for b in blobs], type=pa.binary()),
            "filename": pa.array([repo.decode(b[1]) for b in blobs], type=pa.string()),
        }
    )
    conn.register("tag_blobs_in", table)
    conn.execute("CREATE OR REPLACE TEMP TABLE tag_blobs AS SELECT * FROM tag_blobs_in")

    conn.execute(
        """
        CREATE OR REPLACE TEMP TABLE tag_new AS
        SELECT ? + row_number() OVER (ORDER BY first_seq) - 1 AS blobid,
               blobhash, filename
        FROM (SELECT blobhash, min(seq) AS first_seq, arg_min(filename, seq) AS filename
              FROM tag_blobs b
              WHERE NOT EXISTS (SELECT 1 FROM blobs k WHERE k.blobhash = b.blobhash)
              GROUP BY blobhash)""",
        [ctx.next_ids["blobs"]],
    )
    conn.execute("INSERT INTO blobs SELECT blobid, blobhash FROM tag_new")

    blobids = [
        row[0]
        for row in conn.execute("""
            SELECT b.blobid FROM tag_blobs t
            JOIN blobs b ON b.blobhash = t.blobhash
            ORDER BY t.seq""").fetchall()
    ]
    new_blobs = conn.execute(
        "SELECT blobid, filename, blobhash FROM tag_new ORDER BY blobid"
    ).fetchall()
    ctx.next_ids["blobs"] += len(new_blobs)
    return new_blobs, blobids


def add_version(ctx, tag, blobs, blobids):
    """Returns the path of each of blobs"""
    conn = ctx.conn
    versionid = ctx.next_ids["versions"]
    ctx.next_ids["versions"] += 1
    conn.execute("INSERT INTO versions VALUES (?, ?)", [versionid, tag])

    paths = [repo.decode(b[2]) for b in blobs]
    table = pa.table(
        {
            "versionid": pa.array([versionid] * len(blobs), type=pa.uint32()),
            "blobid": pa.array(blobids, type=pa.uint32()),
            "filepath": pa.array(paths, type=pa.string()),
        }
    )
    conn.register("tag_vo_in", table)
    conn.execute("INSERT INTO version_objects_stage SELECT * FROM tag_vo_in")
    return paths


def run_phase(ctx, name, fn, schema, work, ingest):
    """Runs fn on the chunks of work in the workers, and gives their rows to
    ingest, many chunks at a time"""
    start = time.monotonic()
    jobs = [(fn, schema, i, chunk, ctx.project, ctx.repo_dir) for i, chunk in enumerate(work)]
    pending = []
    pending_bytes = 0
    for n, table in enumerate(ctx.pool.imap(run_worker, jobs), 1):
        if time.monotonic() - last_line >= log_interval:
            log(
                "%s: %s, %d%% of %d blobs, %s so far"
                % (
                    ctx.label,
                    name,
                    100 * n // len(jobs),
                    sum(map(len, work)),
                    fmt_secs(time.monotonic() - start),
                )
            )
        if table.num_rows:  # Arrow prints a warning when it reads empty ones
            pending.append(table)
            pending_bytes += table.nbytes
        if pending and (pending_bytes >= ingest_bytes or n == len(jobs)):
            ingest(ctx, pa.concat_tables(pending))
            pending = []
            pending_bytes = 0


def ingest_batch(conn, rows):
    """Load an Arrow table in the batch table"""
    conn.register("batch_in", rows)
    conn.execute("CREATE OR REPLACE TEMP TABLE batch AS FROM batch_in")


def assign_idents(ctx):
    """Give an id to the new names of the batch, in order of appearance"""
    added = ctx.conn.execute(
        """
        INSERT INTO idents (identid, name)
        SELECT ? + row_number() OVER (ORDER BY min(seq)) - 1, name
        FROM batch
        WHERE name NOT IN (SELECT name FROM idents)
        GROUP BY name""",
        [ctx.next_ids["idents"]],
    ).fetchone()[0]
    ctx.next_ids["idents"] += added


def ingest_defs(ctx, rows):
    """Rows of unknown types are kept as well: they are not shown, but their
    names are autocompleted and have references."""
    conn = ctx.conn
    ingest_batch(conn, rows)
    conn.execute("INSERT INTO tag_defs FROM batch")
    conn.execute(
        """
        DELETE FROM batch
        WHERE NOT (length(name) >= 2 AND name NOT LIKE '~%'
                   AND name NOT IN (SELECT unnest(?::VARCHAR[])))""",
        [IDENT_BLACKLIST],
    )
    assign_idents(ctx)
    conn.execute("""
        INSERT INTO defs_stage
        SELECT i.identid, c.blobid, c.defline, c.deftype, c.family::deffam
        FROM batch c JOIN idents i ON i.name = c.name""")


def ingest_docs(ctx, rows):
    conn = ctx.conn
    ingest_batch(conn, rows)
    assign_idents(ctx)
    conn.execute("""
        INSERT INTO docs_stage
        SELECT i.identid, d.blobid, d.line, d.family::reffam
        FROM batch d JOIN idents i ON i.name = d.name""")


def ingest_comps(ctx, rows):
    conn = ctx.conn
    ingest_batch(conn, rows)
    assign_idents(ctx)
    conn.execute("""
        INSERT INTO defs_stage
        SELECT i.identid, c.blobid, c.line, 'compatible', c.family::deffam
        FROM batch c JOIN idents i ON i.name = c.name""")


def ingest_refs(ctx, rows):
    """Skip names without a definition, and definitions themselves"""
    conn = ctx.conn
    ingest_batch(conn, rows)
    conn.execute("""
        INSERT INTO refs_stage
        SELECT i.identid, r.blobid, r.line, r.family::reffam
        FROM batch r
        JOIN idents i ON i.name = r.name
        WHERE EXISTS (SELECT 1 FROM defs_all d
                      WHERE d.identid = i.identid
                        AND d.deftype <> 'compatible')
          AND NOT EXISTS (SELECT 1 FROM tag_deflines t
                          WHERE t.blobid = r.blobid AND t.defline = r.line
                            AND t.name = r.name)""")


def ingest_comps_docs(ctx, rows):
    """Skip strings that are not in a C or DTS file"""
    conn = ctx.conn
    ingest_batch(conn, rows)
    conn.execute("""
        INSERT INTO docs_stage
        SELECT i.identid, b.blobid, b.line, 'B'::reffam
        FROM batch b JOIN idents i ON i.name = b.name
        WHERE EXISTS (SELECT 1 FROM defs_all d
                      WHERE d.identid = i.identid
                        AND d.deftype = 'compatible')""")


def remove_new_file(data_dir):
    """Removes the new file of an interrupted run"""
    for name in os.listdir(data_dir):
        if name.startswith("data.duckdb.new"):  # with its .wal and .tmp
            path = os.path.join(data_dir, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)


def run(project_dir):
    """Index the new tags of a project, given its directory that has repo/ and
    data/, and is named after it.

    Workers are spawned: the __main__ of the caller has to be importable."""
    project_dir = os.path.abspath(project_dir)
    project = os.path.basename(project_dir)
    repo_dir = os.path.join(project_dir, "repo")
    data_dir = os.path.join(project_dir, "data")

    if not os.path.isdir(data_dir):
        raise UpdateError("%s: data directory %s does not exist" % (project, data_dir))
    if not os.path.isdir(repo_dir):
        raise UpdateError("%s: repository %s does not exist" % (project, repo_dir))

    if project not in projects.PROJECTS:
        raise UpdateError("unknown project, add it to elixir/projects.py")

    remove_new_file(data_dir)

    run_start = time.monotonic()
    pool = None
    conn = None
    try:
        # A process that has DuckDB threads cannot be forked
        pool = multiprocessing.get_context("spawn").Pool(num_threads)

        db_path = os.path.join(data_dir, "data.duckdb")
        new_path = db_path + ".new"
        # The references of a Linux tag need gigabytes. Leave RAM for the workers
        ram_gb = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) >> 30
        memory_limit = os.environ.get("ELIXIR_DDB_MEM", "%dGB" % max(1, ram_gb // 4))
        try:
            conn = data.connect_rw(db_path, threads=num_threads, memory_limit=memory_limit)
        except duckdb.IOException as e:
            # Most likely a web server that has the database open
            raise UpdateError("%s: cannot open the database for writing: %s" % (project, e)) from e

        done = {row[0] for row in conn.execute("SELECT tag FROM versions").fetchall()}
        versions, unknown_tags = projects.get_versions(
            project, [repo.decode(tag) for tag in repo.git_lines(repo_dir, "tag")]
        )
        for tag in unknown_tags:
            log("%s: skipping unknown tag %s, see elixir/projects.py" % (project, tag))

        # Oldest first
        tags = [v.tag for v in reversed(versions) if v.tag not in done]
        log(
            "%s: %d new tags, %d already indexed (repo %s, data %s)"
            % (project, len(tags), len(done), repo_dir, data_dir)
        )

        new_blobs = index_tags(Ctx(conn, pool, project, repo_dir, read_next_ids(conn)), tags)

        # The sorted tables go to a new file, that replaces the old one once it
        # is checked. Until then, the next run can start from the old one.
        staged = data.has_staged_rows(conn)
        if staged:
            conn.close()  # all its data is in the file after that
            conn = None
            size = os.path.getsize(db_path)
            log("%s: sorting the tables into a new file" % project)
            start = time.monotonic()
            try:
                data.compact(db_path, new_path, num_threads, memory_limit)
            except duckdb.Error as e:
                remove_new_file(data_dir)  # the disk may be full
                raise UpdateError("%s: cannot sort the tables: %s" % (project, e)) from e
            conn = data.connect_rw(new_path, num_threads, memory_limit)
            log(
                "%s: sorted in %s, from %d to %d MiB"
                % (
                    project,
                    fmt_secs(time.monotonic() - start),
                    size >> 20,
                    os.path.getsize(new_path) >> 20,
                )
            )
        log("%s: checking the database" % project)
        start = time.monotonic()
        violations = data.check_invariants(conn)
        log("%s: checked in %s" % (project, fmt_secs(time.monotonic() - start)))
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()
        if conn is not None:
            conn.close()

    for v in violations:
        log("%s: INVARIANT VIOLATION: %s" % (project, v))
    if violations:
        remove_new_file(data_dir)
        raise UpdateError("%s: %d invariant violations" % (project, len(violations)))

    if staged:
        os.replace(new_path, db_path)
    remove_new_file(data_dir)

    wall = time.monotonic() - run_start

    log(
        "%s: done, %d tags and %d blobs added in %s, database of %d MiB"
        % (project, len(tags), new_blobs, fmt_secs(wall), os.path.getsize(db_path) >> 20)
    )
