#!/usr/bin/env python3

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
# DuckDB allows one writer process. Workers thus write their rows to Arrow
# files, which the parent loads while they handle the next blobs. These rows
# have a seq, as DuckDB does not read files in a given order: with it, two
# builds of the same versions have the same ids.

import importlib.metadata
import multiprocessing
import os
import shutil
import sys
import time
from datetime import datetime

import duckdb
import pyarrow as pa
import pyarrow.dataset as pads

import elixir.lib as lib
from elixir import data_duckdb as dd
from elixir import parse, projects, repo
from elixir.find_compatible_dts import FindCompatibleDTS
from elixir.lexers import TokenType
from elixir.project_utils import get_lexer


class UpdateError(Exception):
    """A failure of run(), with a message for the log"""


chunk_size = 256  # Max blobs per work unit; chunks() caps it further

# A container may have fewer CPUs than the host, which cpu_count() ignores
try:
    num_threads = len(os.sched_getaffinity(0)) or 1
except AttributeError:  # no affinity API on this platform
    num_threads = os.cpu_count() or 1

log_verbose = os.environ.get("ELIXIR_LOG_VERBOSE") == "1"

log_interval = 30  # seconds without a line before a tag reports its progress
slow_tag = 10  # seconds from which a tag tells where its time went

bindings_dir = b"Documentation/devicetree/bindings"

max_samples = 10  # lexer-error samples kept for the verbose dump

compatibles_parser = FindCompatibleDTS()


def chunks(idxs):
    # Most tags have few new blobs: share them between all workers
    size = min(chunk_size, max(1, -(-len(idxs) // num_threads)))
    for i in range(0, len(idxs), size):
        yield idxs[i : i + size]


def log(msg):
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

ipc_batch_rows = 65536


class IpcWriter:
    """Writes rows to an Arrow file, in batches to bound the memory used"""

    def __init__(self, path, schema):
        self.sink = pa.OSFile(path, "wb")
        self.writer = pa.ipc.new_file(self.sink, schema)
        self.schema = schema
        self.buf = []

    def add(self, row):
        self.buf.append(row)
        if len(self.buf) >= ipc_batch_rows:
            self.flush()

    def flush(self):
        if self.buf:
            cols = {
                f.name: pa.array([row[i] for row in self.buf], type=f.type)
                for i, f in enumerate(self.schema)
            }
            self.writer.write_batch(pa.RecordBatch.from_pydict(cols, schema=self.schema))
            self.buf = []

    def close(self):
        self.flush()
        self.writer.close()
        self.sink.close()


def scratch_path(data_dir, phase, tag_no, chunk_no):
    return os.path.join(data_dir, "tmp-arrow-%s-%04d-%04d.arrow" % (phase, tag_no, chunk_no))


def write_chunk(path, schema, rows):
    w = IpcWriter(path, schema)
    for row in rows:
        w.add(row)
    w.close()


defTypeR = dd.defTypeR
ident_blacklist = [name.decode() for name in lib.blacklist]

# The functions below run in worker processes, that share nothing with the
# parent. They return the path of the file they write.


def update_definitions(item):
    phase, tag_no, chunk_no, triples, project, repo_dir, data_dir = item
    metas = []
    items = []
    for idx, filename, hash in triples:
        family = lib.getFileFamily(filename)
        if family in [None, "M"]:
            continue

        metas.append((idx, family))
        items.append((repo.get_blob(repo_dir, hash), filename, family))

    lines_by_blob = parse.parse_defs(items)

    rows = []
    seq = chunk_no << 32
    for (idx, family), lines in zip(metas, lines_by_blob, strict=True):
        for ln in lines:
            ident, type, line = ln.split(b" ")
            type = type.decode()
            rows.append(
                (seq, lib.decode(ident), idx, int(line.decode()), defTypeR.get(type, type), family)
            )
            seq += 1

    path = scratch_path(data_dir, phase, tag_no, chunk_no)
    write_chunk(path, DEFS_SCHEMA, rows)
    return path


def _docs_chunk(item):
    phase, tag_no, chunk_no, triples, project, repo_dir, data_dir = item
    metas = []
    blobs = []
    for idx, filename, hash in triples:
        family = lib.getFileFamily(filename)
        if family in [None, "M"]:
            continue

        metas.append((idx, family))
        blobs.append(repo.get_blob(repo_dir, hash))

    lines = parse.parse_docs(blobs)

    rows = []
    seq = chunk_no << 32
    for (idx, family), out in zip(metas, lines, strict=True):
        for ln in out:
            ident, line = ln.split(b" ")
            rows.append((seq, lib.decode(ident), idx, int(line.decode()), family))
            seq += 1

    path = scratch_path(data_dir, phase, tag_no, chunk_no)
    write_chunk(path, DOCS_SCHEMA, rows)
    return path


def update_compatibles(item):
    phase, tag_no, chunk_no, triples, project, repo_dir, data_dir = item
    rows = []
    seq = chunk_no << 32
    for idx, filename, hash in triples:
        family = lib.getFileFamily(filename)
        if family in [None, "K", "M"]:
            continue

        for ln in compatibles_parser.run(repo.get_blob_lines(repo_dir, hash), family):
            ident, line = ln.split(" ")
            rows.append((seq, ident, idx, int(line), family))
            seq += 1

    path = scratch_path(data_dir, phase, tag_no, chunk_no)
    write_chunk(path, DOCS_SCHEMA, rows)
    return path


def ident_str(tok):
    return tok if type(tok) is str else lib.decode(tok)


def _refs_lex_chunk(item):
    """All identifiers of the files. Those without a definition are dropped
    later, in SQL. Also returns the number of lexer errors, and some."""
    phase, tag_no, chunk_no, triples, project, repo_dir, data_dir = item
    rows = []
    errors = 0
    samples = []
    for idx, filename, hash in triples:
        # getFileFamily expects a basename; the name-based families
        # (kconfig*, makefile*) must match in subdirectories too
        family = lib.getFileFamily(os.path.basename(filename))
        if family is None:
            continue

        lexer = get_lexer(filename, project)
        if lexer is None:
            continue

        try:
            code = repo.get_blob(repo_dir, hash).decode()
        except UnicodeDecodeError:
            code = repo.get_blob(repo_dir, hash).decode("raw_unicode_escape")

        prefix = ""
        # Kconfig values are saved as CONFIG_<value>
        if family == "K":
            prefix = "CONFIG_"

        idents = {}
        for token_type, token, _, line in lexer(code).lex():
            if token_type == TokenType.ERROR:
                errors += 1
                if len(samples) < max_samples:
                    samples.append((token, filename, line))
                continue

            token = prefix + token

            if token_type != TokenType.IDENTIFIER:
                continue

            # We only index CONFIG_??? in makefiles
            config_or_not_makefile = family != "M" or token.startswith("CONFIG_")
            if config_or_not_makefile:
                if token in idents:
                    idents[token].append(line)
                else:
                    idents[token] = [line]

        for ident, lines in idents.items():
            for line in lines:
                rows.append((ident_str(ident), idx, line, family))

    path = scratch_path(data_dir, phase, tag_no, chunk_no)
    write_chunk(path, REFS_SCHEMA, rows)
    return path, errors, samples


def update_compatibles_bindings(item):
    phase, tag_no, chunk_no, triples, project, repo_dir, data_dir = item
    rows = []
    seq = chunk_no << 32
    for idx, _, hash in triples:
        family = "B"
        for ln in compatibles_parser.run(repo.get_blob_lines(repo_dir, hash), family):
            ident, line = ln.split(" ")
            rows.append((seq, ident, idx, int(line), family))
            seq += 1

    path = scratch_path(data_dir, phase, tag_no, chunk_no)
    write_chunk(path, DOCS_SCHEMA, rows)
    return path


# Load files once there is this much: each load has a fixed cost
ingest_scratch_bytes = 64 << 20


def run(repo_dir, data_dir, project=None):
    """Index the new tags of a project, given its <root>/<project>/{repo,data}
    directories.

    Workers are spawned: the __main__ of the caller has to be importable."""
    repo_dir = os.path.abspath(repo_dir)
    data_dir = os.path.abspath(data_dir)
    layout_project = os.path.basename(os.path.dirname(data_dir))
    assert layout_project == os.path.basename(os.path.dirname(repo_dir)), (
        "project layout mismatch: %s and %s do not sit in the same project "
        "directory" % (data_dir, repo_dir)
    )
    if project is None:
        project = layout_project
    else:
        assert project == layout_project, "project %s does not match the layout of %s" % (
            project,
            data_dir,
        )

    if not os.path.isdir(data_dir):
        raise UpdateError("%s: data directory %s does not exist" % (project, data_dir))
    if not os.path.isdir(repo_dir):
        raise UpdateError("%s: repository %s does not exist" % (project, repo_dir))

    if project not in projects.PROJECTS:
        raise UpdateError("unknown project, add it to elixir/projects.py")

    dts_comp_support = int(projects.PROJECTS[project].dts_comp)

    try:
        pkg_version = importlib.metadata.version("elixir")
    except importlib.metadata.PackageNotFoundError:
        pkg_version = "unknown (not installed)"
    rev = os.environ.get("ELIXIR_VERSION")
    knobs = (
        " ".join("%s=%s" % kv for kv in sorted(os.environ.items()) if kv[0].startswith("ELIXIR_"))
        or "no ELIXIR_* setting"
    )
    log(
        "%s, elixir %s%s, python %s, %d workers, %s"
        % (
            datetime.now().strftime("%Y-%m-%d"),
            pkg_version,
            " (rev %s)" % rev if rev else "",
            sys.version.split()[0],
            num_threads,
            knobs,
        )
    )

    lexer_errors = 0
    lexer_error_samples = []  # the first ERROR tokens, verbose mode only

    new_hashes = {}  # idx -> blob hash (ids -> every later phase)
    new_filenames = {}  # idx -> filename (ids -> defs, docs, comps, refs)
    file_paths = {}  # idx -> path (vers -> refs, comps_docs)
    bindings = {}  # idx -> hash, new DT bindings documentation (vers -> comps_docs)
    known_bindings = set()  # idx of those of earlier tags

    # Files of an interrupted run
    def sweep_scratch():
        for name in os.listdir(data_dir):
            if name.startswith("tmp-arrow-"):
                os.remove(os.path.join(data_dir, name))
            elif name.startswith("data.duckdb.new"):  # with its .wal and .tmp
                path = os.path.join(data_dir, name)
                shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)

    sweep_scratch()

    def count_lexer_errors(count, samples):
        nonlocal lexer_errors
        lexer_errors += count
        if len(lexer_error_samples) < max_samples:
            lexer_error_samples.extend(samples[: max_samples - len(lexer_error_samples)])

    def _unpack_refs(result):
        path, errors, samples = result
        count_lexer_errors(errors, samples)
        return path

    def _unpack_plain(path):
        return path

    run_start = time.monotonic()
    pool = None
    conn = None
    violations = []

    try:
        # A process that has DuckDB threads cannot be forked
        pool = multiprocessing.get_context("spawn").Pool(num_threads)

        db_path = os.path.join(data_dir, "data.duckdb")
        new_path = db_path + ".new"
        # The references of a Linux tag need gigabytes. Leave RAM for the workers
        ram_gb = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) >> 30
        memory_limit = os.environ.get("ELIXIR_DDB_MEM", "%dGB" % max(1, ram_gb // 4))
        try:
            conn = dd.connect_rw(db_path, threads=num_threads, memory_limit=memory_limit)
        except duckdb.IOException as e:
            # Most likely a web server that has the database open
            raise UpdateError("%s: cannot open the database for writing: %s" % (project, e)) from e

        done = {row[0] for row in conn.execute("SELECT tag FROM versions").fetchall()}
        versions, unknown_tags = projects.get_versions(
            project, [lib.decode(tag) for tag in repo.git_lines(repo_dir, "tag")]
        )
        for tag in unknown_tags:
            log("%s: skipping unknown tag %s, see elixir/projects.py" % (project, tag))

        # Oldest first
        tag_buf = [v.tag.encode() for v in reversed(versions) if v.tag not in done]

        num_tags = len(tag_buf)

        log(
            "%s: %d new tags, %d already indexed (repo %s, data %s)"
            % (project, num_tags, len(done), repo_dir, data_dir)
        )

        if dts_comp_support and tag_buf:
            known_bindings.update(
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT blobid FROM version_objects_all"
                    " WHERE starts_with(filepath, ?)",
                    [lib.decode(bindings_dir)],
                ).fetchall()
            )

        def ingest_batch(files):
            """Load the files in the batch table"""
            conn.register("batch_in", pads.dataset([str(f) for f in files], format="ipc"))
            conn.execute("CREATE OR REPLACE TEMP TABLE batch AS FROM batch_in")

        def init_tag_tables():
            conn.execute("""
                CREATE OR REPLACE TEMP TABLE tag_defs (
                    seq BIGINT, name VARCHAR, blobid INTEGER, defline INTEGER,
                    deftype VARCHAR, family VARCHAR)""")

        def assign_idents():
            """Give an id to the new names of the batch, in order of appearance"""
            next_id = conn.execute("SELECT coalesce(max(identid) + 1, 0) FROM idents").fetchone()[0]
            conn.execute(
                """
                INSERT INTO idents (identid, name)
                SELECT ? + row_number() OVER (ORDER BY min(seq)) - 1, name
                FROM batch
                WHERE name NOT IN (SELECT name FROM idents)
                GROUP BY name""",
                [next_id],
            )

        def ingest_defs(files):
            """Rows of unknown types are kept as well: they are not shown, but their
            names are autocompleted and have references."""
            ingest_batch(files)
            conn.execute("INSERT INTO tag_defs FROM batch")
            conn.execute(
                """
                DELETE FROM batch
                WHERE NOT (length(name) >= 2 AND name NOT LIKE '~%'
                           AND name NOT IN (SELECT unnest(?::VARCHAR[])))""",
                [ident_blacklist],
            )
            assign_idents()
            conn.execute("""
                INSERT INTO defs_stage
                SELECT i.identid, c.blobid, c.defline, c.deftype, c.family::deffam
                FROM batch c JOIN idents i ON i.name = c.name""")

        def ingest_docs(files):
            ingest_batch(files)
            assign_idents()
            conn.execute("""
                INSERT INTO docs_stage
                SELECT i.identid, d.blobid, d.line, d.family::reffam
                FROM batch d JOIN idents i ON i.name = d.name""")

        def ingest_comps(files):
            ingest_batch(files)
            assign_idents()
            conn.execute("""
                INSERT INTO defs_stage
                SELECT i.identid, c.blobid, c.line, 'compatible', c.family::deffam
                FROM batch c JOIN idents i ON i.name = c.name""")

        def begin_refs_ingest():
            """The name defined on each line, the last one if there are many"""
            conn.execute("""
                CREATE OR REPLACE TEMP TABLE tag_deflines AS
                SELECT blobid, defline, arg_max(name, seq) AS name
                FROM tag_defs GROUP BY blobid, defline""")

        def ingest_refs(files):
            """Skip names without a definition, and definitions themselves"""
            ingest_batch(files)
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

        def ingest_comps_docs(files):
            """Skip strings that are not in a C or DTS file"""
            ingest_batch(files)
            conn.execute("""
                INSERT INTO docs_stage
                SELECT i.identid, b.blobid, b.line, 'B'::reffam
                FROM batch b JOIN idents i ON i.name = b.name
                WHERE EXISTS (SELECT 1 FROM defs_all d
                              WHERE d.identid = i.identid
                                AND d.deftype = 'compatible')""")

        def update_blob_ids(blobs):
            """Add the new blobs. Returns their ids, and the id of each of blobs"""
            table = pa.table(
                {
                    "seq": pa.array(range(len(blobs)), type=pa.uint32()),
                    "blobhash": pa.array([b[0] for b in blobs], type=pa.binary()),
                    "filename": pa.array([lib.decode(b[1]) for b in blobs], type=pa.string()),
                    "filepath": pa.array([lib.decode(b[2]) for b in blobs], type=pa.string()),
                }
            )
            conn.register("tag_blobs_in", table)
            conn.execute("CREATE OR REPLACE TEMP TABLE tag_blobs AS SELECT * FROM tag_blobs_in")

            next_id = conn.execute("SELECT coalesce(max(blobid) + 1, 0) FROM blobs").fetchone()[0]
            conn.execute(
                """
                CREATE OR REPLACE TEMP TABLE tag_new AS
                SELECT ? + row_number() OVER (ORDER BY first_seq) - 1 AS blobid,
                       blobhash, filename
                FROM (SELECT blobhash, min(seq) AS first_seq, arg_min(filename, seq) AS filename
                      FROM tag_blobs b
                      WHERE NOT EXISTS (SELECT 1 FROM blobs k WHERE k.blobhash = b.blobhash)
                      GROUP BY blobhash)""",
                [next_id],
            )
            conn.execute("INSERT INTO blobs SELECT blobid, blobhash, filename FROM tag_new")

            occ_blobids = [
                row[0]
                for row in conn.execute("""
                SELECT b.blobid FROM tag_blobs t
                JOIN blobs b ON b.blobhash = t.blobhash
                ORDER BY t.seq""").fetchall()
            ]

            idxes = []
            for blobid, blobhash, filename in conn.execute(
                "SELECT blobid, blobhash, filename FROM tag_new ORDER BY blobid"
            ).fetchall():
                idxes.append(blobid)
                new_hashes[blobid] = blobhash
                new_filenames[blobid] = filename
            return idxes, occ_blobids

        def update_versions(tag, blobs, occ_blobids):
            versionid = conn.execute(
                "SELECT coalesce(max(versionid) + 1, 0) FROM versions"
            ).fetchone()[0]
            conn.execute("INSERT INTO versions VALUES (?, ?)", [versionid, lib.decode(tag)])

            table = pa.table(
                {
                    "versionid": pa.array([versionid] * len(blobs), type=pa.uint32()),
                    "blobid": pa.array(occ_blobids, type=pa.uint32()),
                    "filepath": pa.array([lib.decode(b[2]) for b in blobs], type=pa.string()),
                }
            )
            conn.register("tag_vo_in", table)
            conn.execute("INSERT INTO version_objects_stage SELECT * FROM tag_vo_in")

            for (hash, _f, path), blobid in zip(blobs, occ_blobids, strict=True):
                file_paths[blobid] = path
                # These may be old blobs: files get moved into the directory
                if (
                    dts_comp_support
                    and path.startswith(bindings_dir)
                    and blobid not in known_bindings
                ):
                    bindings[blobid] = hash
            known_bindings.update(bindings)

        def index_tag(tag, tag_no):
            """Returns the duration, the number of new blobs and {phase: duration}"""
            file_paths.clear()
            bindings.clear()
            new_hashes.clear()
            new_filenames.clear()

            wall = last_log = time.monotonic()
            phases = {}
            phase = "ids"

            blobs = repo.list_blobs(repo_dir, tag)

            conn.execute("BEGIN TRANSACTION")
            try:
                init_tag_tables()

                idxes, occ_blobids = update_blob_ids(blobs)

                update_versions(tag, blobs, occ_blobids)

                def pool_phase(name, fn, chunks_list, unpack, ingest):
                    nonlocal phase, last_log
                    phase = name
                    start = time.monotonic()
                    items = [
                        (name, tag_no, ci, chunk, project, repo_dir, data_dir)
                        for ci, chunk in enumerate(chunks_list)
                    ]
                    pending = []
                    pending_bytes = 0

                    def flush():
                        nonlocal pending_bytes
                        if not pending:
                            return
                        files = pending[:]
                        ingest(files)
                        for path in files:
                            os.remove(path)
                        del pending[:]
                        pending_bytes = 0

                    for n, result in enumerate(pool.imap(fn, items), 1):
                        if time.monotonic() - last_log >= log_interval:
                            last_log = time.monotonic()
                            log(
                                "%s %s (%d/%d): %s, %d%% of %d blobs, %s so far"
                                % (
                                    project,
                                    lib.decode(tag),
                                    tag_no,
                                    num_tags,
                                    name,
                                    100 * n // len(items),
                                    sum(map(len, chunks_list)),
                                    fmt_secs(last_log - wall),
                                )
                            )
                        pending.append(unpack(result))
                        pending_bytes += os.path.getsize(pending[-1])
                        if pending_bytes >= ingest_scratch_bytes:
                            flush()
                    flush()
                    phases[name] = time.monotonic() - start

                work = list(chunks(idxes))
                triple_chunks = [
                    [(idx, new_filenames[idx], new_hashes[idx]) for idx in chunk] for chunk in work
                ]

                pool_phase("defs", update_definitions, triple_chunks, _unpack_plain, ingest_defs)

                pool_phase("docs", _docs_chunk, triple_chunks, _unpack_plain, ingest_docs)

                if dts_comp_support:
                    pool_phase(
                        "comps", update_compatibles, triple_chunks, _unpack_plain, ingest_comps
                    )

                refs_chunks = [
                    [(idx, lib.decode(file_paths[idx]), new_hashes[idx]) for idx in chunk]
                    for chunk in work
                ]

                if refs_chunks:
                    begin_refs_ingest()
                pool_phase("refs", _refs_lex_chunk, refs_chunks, _unpack_refs, ingest_refs)

                if dts_comp_support:
                    bchunks = [
                        [(idx, file_paths[idx], bindings[idx]) for idx in chunk]
                        for chunk in chunks(list(bindings))
                    ]

                    pool_phase(
                        "comps_docs",
                        update_compatibles_bindings,
                        bchunks,
                        _unpack_plain,
                        ingest_comps_docs,
                    )

                conn.execute("COMMIT")
            except BaseException as e:
                log(
                    "%s %s (%d/%d): stopped during %s, %s; the next run starts from this tag"
                    % (project, lib.decode(tag), tag_no, num_tags, phase, type(e).__name__)
                )
                conn.execute("ROLLBACK")
                raise

            return time.monotonic() - wall, len(idxes), phases

        done_tags = 0
        done_blobs = 0

        for tag_no, tag in enumerate(tag_buf, 1):
            tag_wall, blobs, phases = index_tag(tag, tag_no)
            done_tags += 1
            done_blobs += blobs

            detail = ""
            if tag_wall >= slow_tag:
                detail = " (%s)" % ", ".join("%s %s" % (k, fmt_secs(s)) for k, s in phases.items())
            log(
                "%s %s (%d/%d): %d new blobs in %s%s"
                % (project, lib.decode(tag), done_tags, num_tags, blobs, fmt_secs(tag_wall), detail)
            )

        # The sorted tables go to a new file, that replaces the old one once it
        # is checked. Until then, the next run can start from the old one.
        staged = dd.has_staged_rows(conn)
        if staged:
            conn.close()  # all its data is in the file after that
            conn = None
            size = os.path.getsize(db_path)
            log("%s: sorting the tables into a new file" % project)
            start = time.monotonic()
            try:
                dd.compact(db_path, new_path, num_threads, memory_limit)
            except duckdb.Error as e:
                sweep_scratch()  # the disk may be full
                raise UpdateError("%s: cannot sort the tables: %s" % (project, e)) from e
            conn = dd.connect_rw(new_path, num_threads, memory_limit)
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
        violations = dd.check_invariants(conn)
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
        sweep_scratch()
        raise UpdateError("%s: %d invariant violations" % (project, len(violations)))

    if staged:
        os.replace(new_path, db_path)
    sweep_scratch()

    wall = time.monotonic() - run_start

    if log_verbose:
        for token, filename, line in lexer_error_samples:
            log("%s: lexer error token %r at %s:%d" % (project, token, filename, line))

    if lexer_errors:
        hint = "" if log_verbose else ", ELIXIR_LOG_VERBOSE=1 shows the first ones"
        log("%s: %d lexer errors%s" % (project, lexer_errors, hint))
    log(
        "%s: done, %d tags and %d blobs added in %s, database of %d MiB"
        % (project, num_tags, done_blobs, fmt_secs(wall), os.path.getsize(db_path) >> 20)
    )
