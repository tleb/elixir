#  This file is part of Elixir, a source code cross-referencer.
#
#  Copyright (C) 2017--2020 Mikaël Bouillot <mikael.bouillot@bootlin.com>
#  and contributors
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

import codecs
import logging
import os
import re
from typing import NamedTuple

import duckdb

from . import data, projects, repo
from .families import FAMILIES, get_file_family, ident_name
from .lexers import get_lexer
from .lexers.utils import TokenType
from .repo import decode

logger = logging.getLogger(__name__)


# DuckDB does not use the index of idents for a list parameter: there is one ?
# per name
def _placeholders(values):
    return ", ".join("?" * len(values))


# The names that start with a prefix are those in [prefix, _after_prefix(prefix)[
def _after_prefix(prefix):
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


# An indexed identifier in the text of a file: text[start:end]
# In Kconfig files, the text does not have all of the name: see families.ident_name()
class IdentToken(NamedTuple):
    start: int
    end: int
    name: str


class SymbolInstance(NamedTuple):
    path: str
    lines: list[int]
    type: str | None = None

    def __str__(self):
        lines = ",".join(map(str, self.lines))
        type_repr = f" , type: {self.type}" if self.type else ""
        return f"Symbol in path: {self.path}, line: {lines}{type_repr}"


# types: those of ctags in the version that is searched, once they are looked up
class FoundIdent(NamedTuple):
    identid: int
    name: str
    nrefs: int
    types: list[str] = []


MAX_FILE_SYMBOLS = 5000
# In characters. Larger files, mostly generated headers, have no links
MAX_LINKED_SIZE = 2_000_000


# A definition in a file
class FileSymbol(NamedTuple):
    name: str
    type: str
    line: int


# One symbol per file, from a list that can have several, sorted by path
def merge_files(symbols):
    lines = {}
    for symbol in symbols:
        lines.setdefault(symbol.path, set()).update(symbol.lines)
    return [SymbolInstance(path, sorted(lines[path])) for path in sorted(lines)]


# Opens the projects of root that have a database, ex: "/srv/elixir-data/".
# New databases are only used after a restart.
def open_queries(root):
    queries = {}
    for project in sorted(projects.PROJECTS):
        project_dir = os.path.join(root, project)
        db = os.path.join(project_dir, "data", "data.duckdb")
        if os.path.exists(db) and os.path.exists(os.path.join(project_dir, "repo")):
            try:
                queries[project] = Query(project_dir)
            except duckdb.Error:
                # The other projects still work
                logger.exception("cannot open %s", db)
    return queries


# Versions are passed to the methods of this class by name, such as 23.1.8.
# The database has their tags.
class Query:
    # project_dir has repo/ and data/, and is named after the project
    def __init__(self, project_dir):
        self.repo_dir = os.path.join(project_dir, "repo")
        self.project = os.path.basename(os.path.normpath(project_dir))
        self.db = data.connect_ro(os.path.join(project_dir, "data", "data.duckdb"))

        rows = self.db.execute("SELECT tag, versionid FROM versions ORDER BY tag").fetchall()
        self._versionids = dict(rows)
        versions, _ = projects.get_versions(self.project, self._versionids)
        self.versions = {version.name: version for version in versions}  # newest first
        self.version_menu = projects.version_menu(self.versions)
        # Name, tag, former name, latest or latest-rc -> name
        self._url_names = {url: v.name for v in versions for url in v.url_names}
        self._url_names.update((name, name) for name in self.versions)
        if versions:
            self._url_names["latest"] = projects.latest_version(versions).name
            self._url_names["latest-rc"] = projects.latest_version(versions, rc=True).name

    def close(self):
        self.db.close()

    # A connection only has the result of its last query: threads need their own.
    # They share the memory of the database, and making one takes 4 µs
    def _execute(self, query, params):
        return self.db.cursor().execute(query, params)

    # Returns the name of a version given by name, tag or former name, or as
    # latest or latest-rc. None if it is not indexed
    def get_version_name(self, version):
        return self._url_names.get(version)

    def _tag(self, name):
        version = self.versions.get(name)
        return version.tag if version else name

    def _versionid(self, name):
        return self._versionids.get(self._tag(name))

    # Which of these names are compatible strings
    def dts_comp_exists_many(self, idents):
        names = sorted(set(idents))
        if not names:
            return set()
        # In one step, DuckDB would filter on has_comp instead of using the index
        rows = self._execute(
            "WITH found AS MATERIALIZED (SELECT name, has_comp FROM idents WHERE name IN ("
            + _placeholders(names)
            + ")) SELECT name FROM found WHERE has_comp",
            names,
        ).fetchall()
        return {name for (name,) in rows}

    # Which of these paths are files, or directories that have files
    def files_exist(self, version, paths):
        if not paths:
            return set()
        rows = self._execute(
            """
            WITH files AS (SELECT filepath FROM version_objects WHERE versionid = ?)
            SELECT path FROM (SELECT unnest(?::VARCHAR[]) AS path)
            WHERE trim(path, '/') IN (
                FROM files UNION ALL SELECT parse_dirpath(filepath, 'forward_slash') FROM files)""",
            [self._versionid(version), list(paths)],
        ).fetchall()
        return {path for (path,) in rows}

    # Which of these words are links in a file of this family
    def _linked_words(self, family, words):
        if not words:
            return set()
        family = FAMILIES[family]
        def_mask = sum(FAMILIES[f].bit for f in family.links)
        macro_mask = FAMILIES["C"].bit if family.c_macros else 0
        rows = self._execute(
            "SELECT name FROM idents WHERE name IN ("
            + _placeholders(words)
            + ") AND (def_fams & ? <> 0 OR macro_fams & ? <> 0)",
            [*sorted(words), def_mask, macro_mask],
        ).fetchall()
        return {name for (name,) in rows}

    # Returns the text of a file, and the identifiers in it that have a page.
    # They are found like when indexing references.
    # The text is normalized like Pygments does, for positions to stay valid
    # Example: v3.1-rc10 /Makefile
    def get_file_with_idents(self, version, path):
        content = repo.get_file(self.repo_dir, self._tag(version), path)
        content = content.removeprefix(codecs.BOM_UTF8)
        content = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        text = decode(content)

        family = get_file_family(path)
        if family is None or len(text) > MAX_LINKED_SIZE:
            return text, []

        idents = [
            IdentToken(*token.span, ident_name(token.token, family))
            for token in get_lexer(path, self.project).lex(text)
            if token.token_type == TokenType.IDENTIFIER
        ]
        linked = self._linked_words(family, {ident.name for ident in idents})
        return text, [ident for ident in idents if ident.name in linked]

    # Returns the definitions of a file, sorted by line. Struct members and the
    # labels of C functions are left out: they are too many to be useful.
    # Generated headers can have 200,000 macros: stops after MAX_FILE_SYMBOLS.
    def get_file_symbols(self, version, path):
        row = self._execute(
            "SELECT blobid FROM version_objects WHERE versionid = ? AND filepath = ?",
            [self._versionid(version), path[1:]],
        ).fetchone()
        if row is None:
            return []
        # In one step, DuckDB would filter on deftype instead of using the index
        rows = self._execute(
            """
            WITH d AS MATERIALIZED (
                SELECT identid, deftype, defline, family FROM defs WHERE blobid = ?)
            SELECT DISTINCT identid, deftype, defline FROM d
            WHERE list_contains(?::VARCHAR[], deftype) AND deftype <> 'member'
              AND NOT (deftype = 'label' AND family = 'C')
            ORDER BY defline, identid LIMIT ?""",
            [row[0], list(data.VALID_DEFTYPES), MAX_FILE_SYMBOLS],
        ).fetchall()
        if not rows:
            return []
        identids = sorted({identid for identid, _, _ in rows})
        names = dict(
            self._execute(
                "SELECT identid, name FROM idents WHERE identid IN ("
                + _placeholders(identids)
                + ")",
                identids,
            ).fetchall()
        )
        return [FileSymbol(names[identid], type, line) for identid, type, line in rows]

    # Returns the files whose name is spelled about the same as that of a path,
    # those that are in similar directories first
    def find_closest_files(self, version, path):
        rows = self._execute(
            """
            WITH files AS MATERIALIZED (
                SELECT filepath,
                       jaro_similarity(lower(parse_filename(filepath, false, 'forward_slash')), ?)
                           AS similarity
                FROM version_objects WHERE versionid = ?),
            best AS (SELECT similarity FROM files ORDER BY similarity DESC LIMIT 10)
            SELECT filepath FROM files WHERE similarity >= (SELECT min(similarity) FROM best)
            ORDER BY similarity DESC, jaro_similarity(filepath, ?) DESC, filepath
            LIMIT 10""",
            [path.rpartition("/")[2].lower(), self._versionid(version), path],
        ).fetchall()
        return [path for (path,) in rows]

    # Number of characters to add, remove, replace or swap
    def distances(self, text, names):
        rows = self._execute(
            "SELECT name, damerau_levenshtein(?, name) FROM (SELECT unnest(?::VARCHAR[]) AS name)",
            [text, names],
        ).fetchall()
        return dict(rows)

    # Returns the contents (trees or blobs) of the specified directory
    # as (type, name, size, permissions) lists
    # Example: v3.1-rc10 /arch
    def get_dir_contents(self, version, path):
        entries = repo.get_dir(self.repo_dir, self._tag(version), path)
        return [[decode(field) for field in entry] for entry in entries]

    # Returns the type (blob or tree) of the given path
    def get_file_type(self, version, path):
        return repo.get_type(self.repo_dir, self._tag(version), path)

    # Returns the bytes of a file
    def get_file_raw(self, version, path):
        return repo.get_file(self.repo_dir, self._tag(version), path)

    # The names that start with a text, the most used ones of all versions
    # CONFIG_FOO_BAR starts with foo too
    def find_names(self, text):
        config = "CONFIG_" + text.upper()
        # A range is faster than starts_with(), as idents is sorted by name. OR
        # instead of UNION would read all names.
        rows = self._execute(
            """
            (SELECT identid, name, nrefs FROM idents
             WHERE name >= ? AND name < ? AND (has_def OR has_comp)
             ORDER BY nrefs DESC LIMIT 50)
            UNION
            (SELECT identid, name, nrefs FROM idents
             WHERE name >= ? AND name < ? AND has_def
             ORDER BY nrefs DESC LIMIT 50)
            UNION
            SELECT identid, name, nrefs FROM idents WHERE name = ? AND (has_def OR has_comp)
            UNION
            SELECT identid, name, nrefs FROM idents WHERE name = ? AND has_def""",
            [text, _after_prefix(text), config, _after_prefix(config), text, config],
        ).fetchall()
        return [FoundIdent(*row) for row in rows]

    # A name that a version uses, it can be without defining it. None if it does not
    def find_used_ident(self, version, name):
        row = self._execute(
            """
            SELECT i.identid, i.name, i.nrefs FROM idents i JOIN refs r USING (identid)
            JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = r.blobid
            WHERE i.identid = ? LIMIT 1""",
            [self._versionid(version), self._identid(name, "A")],
        ).fetchone()
        return FoundIdent(*row) if row else None

    # Like find_names(), for those that contain a text of at least 3 letters, in any case
    def find_names_containing(self, text):
        text = text.lower()
        # These trigrams cover the text. The others would only remove some of the
        # names that have the same ones in another order.
        trigrams = {text[i : i + 3] for i in range(0, len(text) - 2, 3)} | {text[-3:]}
        rows = self._execute(
            """
            SELECT rank FROM trigrams WHERE trigram IN (SELECT unnest(?::VARCHAR[]))
            GROUP BY rank HAVING count(*) = ? ORDER BY rank LIMIT 1000""",
            [list(trigrams), len(trigrams)],
        ).fetchall()
        names = self._names_by_rank([rank for (rank,) in rows])
        return [name for name in names if text in name.name.lower()][:50]

    # Those with the most references first
    def _names_by_rank(self, ranks):
        if not ranks:
            return []
        rows = self._execute(
            "SELECT identid, name, nrefs FROM idents WHERE rank IN ("
            + _placeholders(ranks)
            + ") ORDER BY rank",
            ranks,
        ).fetchall()
        return [FoundIdent(*row) for row in rows]

    # Returns those of these names that a version defines, with their types. This takes
    # most of the time of a search: 0.5 ms per name, more for those used everywhere
    def get_defined(self, version, names):
        types = dict(
            self._execute(
                """
                SELECT d.identid, list(DISTINCT d.deftype)
                FROM defs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
                WHERE d.identid IN (SELECT unnest(?::INTEGER[]))
                  AND (d.deftype = 'compatible' OR list_contains(?::VARCHAR[], d.deftype))
                GROUP BY d.identid""",
                [
                    self._versionid(version),
                    [name.identid for name in names],
                    list(data.VALID_DEFTYPES),
                ],
            ).fetchall()
        )
        return [name._replace(types=types[name.identid]) for name in names if name.identid in types]

    # The same for names that are spelled about the same: with few different letters,
    # among those that have the most trigrams of the text
    def find_closest_idents(self, version, text, max_distance):
        padded = "  " + text.lower()
        trigrams = {padded[i : i + 3] for i in range(len(padded) - 2)}
        # The rarest ones are enough, others are in up to a million names
        rows = self._execute(
            """
            SELECT trigram FROM trigrams WHERE trigram IN (SELECT unnest(?::VARCHAR[]))
            GROUP BY trigram ORDER BY count(*), trigram LIMIT 10""",
            [list(trigrams)],
        ).fetchall()
        rows = self._execute(
            """
            SELECT rank FROM trigrams WHERE trigram IN (SELECT unnest(?::VARCHAR[]))
            GROUP BY rank ORDER BY count(*) DESC, rank LIMIT 1000""",
            [[trigram for (trigram,) in rows]],
        ).fetchall()
        names = self._names_by_rank([rank for (rank,) in rows])
        distances = self.distances(text, [name.name for name in names])
        close = [name for name in names if distances[name.name] <= max_distance]
        return [(ident, distances[ident.name]) for ident in self.get_defined(version, close)]

    # Files and directories, those end with a slash, that match a text:
    # - as it is
    # - or in parts that each start a word: "mmslub" finds mm/slub.c
    # - or in parts that are close to each other: "drvclk" finds drivers/clk/
    # Returns at most 300 (path, whether it is the second case)
    def find_paths(self, version, text):
        text = text.strip("/")
        chars = [re.escape(char) for char in text]
        exact = re.escape(text)
        words = "(?:^|[^a-z0-9])" + "(?:.*[^a-z0-9])?".join(chars)
        close = "(?:^|[^a-z0-9])" + ".{0,4}?".join(chars)
        # Too many paths have the same few letters
        pattern = exact if len(text) < 4 else f"{exact}|{words}|{close}"
        return self._execute(
            # The files of a directory that matches also do
            """
            WITH files AS MATERIALIZED (
                SELECT filepath FROM version_objects
                WHERE versionid = ? AND regexp_matches(filepath, ?, 'i')),
            parents AS (
                SELECT DISTINCT string_split(parse_dirpath(filepath, 'forward_slash'), '/') AS parts
                FROM files WHERE contains(filepath, '/')),
            paths AS (
                SELECT filepath AS path FROM files
                UNION ALL
                SELECT DISTINCT unnest(list_transform(
                    range(1, len(parts) + 1),
                    lambda i: array_to_string(parts[:i], '/') || '/')) FROM parents)
            SELECT path, regexp_matches(path, ?, 'i')
            FROM paths WHERE regexp_matches(path, ?, 'i')
            ORDER BY regexp_matches(path, ?, 'i') DESC, regexp_matches(path, ?, 'i') DESC,
                2 DESC, length(path)
            LIMIT 300""",
            [
                self._versionid(version),
                pattern,
                words,
                pattern,
                f"(?:^|/){exact}[^/]*/?$",  # starts the name
                exact,
            ],
        ).fetchall()

    # Returns the id of a name that has a definition, in any version, or None
    # Compatible strings are not definitions for the families that do not show them
    def _identid(self, ident, family):
        row = self._execute(
            "SELECT identid, has_def, has_comp FROM idents WHERE name = ?", [ident]
        ).fetchone()
        if row is None:
            return None
        identid, has_def, has_comp = row
        family = FAMILIES[family]
        found = family.defs and has_def or family.compatibles and has_comp
        return identid if found else None

    # Whether a name is defined in any version
    def ident_exists(self, ident, family):
        return self._identid(ident, family) is not None

    # Runs a query of (path, lines) rows
    def _symbols(self, query, params, type=None):
        rows = self._execute(query, params).fetchall()
        return [SymbolInstance(path, lines, type) for path, lines in rows]

    # The files of this family that have a compatible string
    def _compatibles(self, version, ident, family, type=None):
        return self._symbols(
            """
            SELECT vo.filepath, list(d.defline ORDER BY d.defline)
            FROM defs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND d.deftype = 'compatible' AND d.family = ?
            GROUP BY vo.filepath ORDER BY vo.filepath""",
            [self._versionid(version), self._identid(ident, "B"), family],
            type,
        )

    # One symbol per definition, or per file for compatible strings
    def get_definitions(self, version, ident, family):
        compatibles = []
        if FAMILIES[family].compatibles:
            compatibles = self._compatibles(version, ident, "C", "compatible")
        rows = self._execute(
            """
            SELECT vo.filepath, [d.defline], d.deftype
            FROM defs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND list_contains(?::VARCHAR[], d.deftype)
              AND (list_contains(?::VARCHAR[], d.family::VARCHAR)
                   OR ? AND d.family = 'C' AND d.deftype = 'macro')
            ORDER BY d.deftype DESC, vo.filepath, d.defline""",
            [
                self._versionid(version),
                self._identid(ident, family),
                list(data.VALID_DEFTYPES),
                list(FAMILIES[family].defs),
                FAMILIES[family].c_macros,
            ],
        ).fetchall()
        return [SymbolInstance(*row) for row in rows] + compatibles

    # One symbol per file
    def get_references(self, version, ident, family):
        compatibles = []
        if FAMILIES[family].compatibles:
            compatibles = self._compatibles(version, ident, "D")
        references = self._symbols(
            """
            SELECT vo.filepath, r.reflines
            FROM refs r JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = r.blobid
            WHERE r.identid = ? AND list_contains(?::VARCHAR[], r.family::VARCHAR)
            ORDER BY vo.filepath""",
            [
                self._versionid(version),
                self._identid(ident, family),
                list(FAMILIES[family].refs),
            ],
        )
        return merge_files(references + compatibles) if compatibles else references

    # One symbol per file
    def get_documentation(self, version, ident, family):
        return self._symbols(
            """
            SELECT vo.filepath, list(d.line ORDER BY d.line)
            FROM docs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND (d.family = 'B' AND ? OR d.family <> 'B' AND ?)
            GROUP BY vo.filepath ORDER BY vo.filepath""",
            [
                self._versionid(version),
                self._identid(ident, family),
                FAMILIES[family].compatibles,
                bool(FAMILIES[family].defs),
            ],
        )
