#!/usr/bin/env python3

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


import os
from io import BytesIO
from typing import NamedTuple
from urllib import parse

from . import data_duckdb as dd
from . import lib, projects, repo
from .lib import decode, tokenizeFile


# A list parameter does not use the index of idents: there is one ? per name
def _placeholders(values):
    return ", ".join("?" * len(values))


class SymbolInstance(NamedTuple):
    path: str
    lines: list[int]
    type: str | None = None

    def __str__(self):
        lines = ",".join(map(str, self.lines))
        type_repr = f" , type: {self.type}" if self.type else ""
        return f"Symbol in path: {self.path}, line: {lines}{type_repr}"


# Returns a Query class instance or None if the project is not in projects.PROJECTS
# or if it has no database yet
# basedir: absolute path to parent directory of all project data directories, ex: "/srv/elixir-data/"
# project: name of the project, directory in basedir, ex. "linux"
#
# Instances are kept as long as the process, as opening a database is slow. New
# databases are only used after a restart.
_query_cache = {}


def get_query(basedir, project):
    if project not in projects.PROJECTS:
        return None

    datadir = basedir + "/" + project + "/data"
    repodir = basedir + "/" + project + "/repo"

    if not os.path.exists(datadir + "/data.duckdb") or not os.path.exists(repodir):
        return None

    key = (basedir, project)
    if key not in _query_cache:
        _query_cache[key] = Query(datadir, repodir)
    return _query_cache[key]


# The versions of a project that are in its database
class IndexedVersions:
    def __init__(self, project, repo_dir, tags_in_db):
        tags = [decode(tag) for tag in repo.git_lines(repo_dir, "tag")]
        self.versions = []  # newest first
        self.by_name = {}  # name -> Version
        self.url_names = {}  # tag or former name -> name

        for version in projects.get_versions(project, tags)[0]:
            if version.tag in tags_in_db:
                self.versions.append(version)
                self.by_name[version.name] = version
                for url_name in version.url_names:
                    self.url_names[url_name] = version.name

        self.menu = projects.version_menu(self.by_name)


# Versions are passed to the methods of this class by name, such as 23.1.8.
# The database has their tags.
class Query:
    def __init__(self, data_dir, repo_dir):
        self.repo_dir = repo_dir
        # The project is named after the directory holding repo/ and data/
        self.project = os.path.basename(os.path.dirname(repo_dir))
        self.dts_comp_support = int(projects.PROJECTS[self.project].dts_comp)
        self.db = dd.connect_ro(os.path.join(data_dir, "data.duckdb"))
        self.file_cache = {}
        self.versionids = dict(self.db.execute("SELECT tag, versionid FROM versions").fetchall())
        self._indexed = None

    def close(self):
        self.db.close()

    @property
    def indexed(self):
        if self._indexed is None:
            self._indexed = IndexedVersions(self.project, self.repo_dir, self.versionids)
        return self._indexed

    # Returns the name of a version given by name, tag or former name, or None
    # if it is not indexed. Tags that are no version are their own name.
    def get_version_name(self, version):
        if version in self.indexed.by_name:
            return version
        if version in self.indexed.url_names:
            return self.indexed.url_names[version]
        if version in self.versionids:
            return version
        return None

    def _tag(self, name):
        version = self.indexed.by_name.get(name)
        return version.tag if version else name

    def _versionid(self, name):
        return self.versionids.get(self._tag(name))

    # Which of these URL-quoted names are compatible strings
    def dts_comp_exists_many(self, idents):
        names = sorted(set(idents))
        if not names:
            return set()
        rows = self.db.execute(
            "SELECT name, has_comp FROM idents WHERE name IN (" + _placeholders(names) + ")",
            names,
        ).fetchall()
        return {name for name, has_comp in rows if has_comp}

    # Returns True if file exists
    def file_exists(self, version, path):
        if version not in self.file_cache:
            version_cache = set()
            for (filepath,) in self.db.execute(
                "SELECT filepath FROM version_objects WHERE versionid = ?",
                [self._versionid(version)],
            ).fetchall():
                dirname, filename = os.path.split(filepath)
                version_cache.add(dirname)
                version_cache.add(filepath)

            self.file_cache[version] = version_cache

        return path.strip("/") in self.file_cache[version]

    # File family -> (def_fams mask, macro_fams mask): the identifiers that are
    # links in these files are those with one of these bits
    _DEF_CACHE_MASKS = {
        "C": (dd.FAM_BITS["C"] | dd.FAM_BITS["K"], 0),
        "K": (dd.FAM_BITS["K"], 0),
        "D": (dd.FAM_BITS["D"], dd.FAM_BITS["C"]),
        "M": (dd.FAM_BITS["K"], 0),
    }

    def _marks_for(self, family, words):
        # Which of these words are links in a file of this family
        if not words:
            return set()
        def_mask, macro_mask = self._DEF_CACHE_MASKS[family]
        # Filter in Python: with another condition, DuckDB does not use the index
        words = sorted(words)
        rows = self.db.execute(
            "SELECT name, def_fams, macro_fams FROM idents WHERE name IN ("
            + _placeholders(words)
            + ")",
            words,
        ).fetchall()
        return {
            name
            for name, def_fams, macro_fams in rows
            if (def_fams or 0) & def_mask or (macro_fams or 0) & macro_mask
        }

    # Returns the contents of the specified file
    # Tokens are marked for further processing
    # Example: v3.1-rc10 /Makefile
    def get_tokenized_file(self, version, path):
        family = lib.getFileFamily(os.path.basename(path))
        if family is None:
            return self.get_file_raw(version, path)

        tokens = list(tokenizeFile(self.repo_dir, self._tag(version), path, family))
        prefix = b"CONFIG_" if family == "K" else b""
        # Words are at odd positions, separators at even ones
        words = {decode(prefix + tok) for tok in tokens[1::2]}
        marks = self._marks_for(family, words)

        buffer = BytesIO()
        for i, tok in enumerate(tokens):
            if i % 2 == 1 and decode(prefix + tok) in marks:
                buffer.write(b"\033[31m" + prefix + tok + b"\033[0m")
            else:
                buffer.write(lib.unescape(tok))
        return decode(buffer.getvalue())

    # Returns the contents (trees or blobs) of the specified directory
    # as (type, name, size, permissions) lists
    # Example: v3.1-rc10 /arch
    def get_dir_contents(self, version, path):
        entries = repo.get_dir(self.repo_dir, self._tag(version), path)
        return [[decode(field) for field in entry] for entry in entries]

    # Returns the type (blob or tree) associated to
    # the given path. Example:
    # > ./query.py type v3.1-rc10 /Makefile
    # blob
    # > ./query.py type v3.1-rc10 /arch
    # tree
    def get_file_type(self, version, path):
        return decode(repo.get_type(self.repo_dir, self._tag(version), path)).strip()

    # Returns (definitions, references, documentation, whether the name exists)
    def search_ident(self, version, ident, family):
        if family == "B":
            return self.get_idents_comps(version, ident)
        return self.get_idents_defs(version, ident, family)

    # Returns a name, or None if nothing is indexed
    def get_latest_version(self, rc):
        version = projects.latest_version(self.indexed.versions, rc)
        return version.name if version else None

    def get_file_raw(self, version, path):
        return decode(repo.get_file(self.repo_dir, self._tag(version), path))

    # Family of a search -> families of the definitions it shows, and whether
    # it shows C macros
    _DEF_FAMS = {
        "A": (["C", "D", "K", "M"], False),
        "C": (["C"], False),
        "K": (["K"], False),
        "D": (["D"], True),
        "M": (["M"], False),
    }

    # Family of a search -> families of the references it shows
    _REF_FAMS = {
        "A": ["C", "D", "K", "M", "B"],
        "C": ["C"],
        "K": ["C", "K", "M"],
        "D": ["D"],
        "M": [],
    }

    def autocomplete_keys(self, ident_prefix, family):
        # At most 10 names, in byte order. Compatible strings are URL-quoted.
        if family == "B":
            prefix = parse.quote(ident_prefix)
            query = """
                SELECT name FROM idents
                WHERE name >= ? AND name < ? AND has_comp
                ORDER BY name LIMIT 10"""
        else:
            prefix = ident_prefix
            query = """
                SELECT name FROM idents
                WHERE name >= ? AND name < ? AND has_def
                ORDER BY name LIMIT 10"""

        # A range is faster than starts_with(), as idents is sorted by name
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1) if prefix else chr(0x10FFFF)
        rows = self.db.execute(query, [prefix, upper]).fetchall()
        if family == "B":
            return [parse.unquote(name) for (name,) in rows]
        return [name for (name,) in rows]

    def _lines_by_file(self, query, params, type=None):
        """Runs a query of (file, lines) rows"""
        rows = self.db.execute(query, params).fetchall()
        return [SymbolInstance(path, lines, type) for path, lines in rows]

    # Compatible strings are defined in C files, used in devicetrees and documented
    # in the devicetree bindings
    def get_idents_comps(self, version, ident):
        row = self.db.execute(
            "SELECT identid, has_comp FROM idents WHERE name = ?", [parse.quote(ident)]
        ).fetchone()
        if row is None or not row[1]:
            return [], [], [], False
        identid = row[0]

        versionid = self._versionid(version)

        comps = """
            SELECT vo.filepath, list(d.defline ORDER BY d.defline)
            FROM defs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND d.deftype = 'compatible' AND d.family = ?
            GROUP BY vo.filepath ORDER BY vo.filepath"""
        symbol_c = self._lines_by_file(comps, [versionid, identid, "C"], "compatible")
        symbol_dts = self._lines_by_file(comps, [versionid, identid, "D"])
        symbol_docs = self._lines_by_file(
            """
            SELECT vo.filepath, list(d.line ORDER BY d.line)
            FROM docs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND d.family = 'B'
            GROUP BY vo.filepath ORDER BY vo.filepath""",
            [versionid, identid],
        )

        return symbol_c, symbol_dts, symbol_docs, True

    def get_idents_defs(self, version, ident, family):
        row = self.db.execute(
            "SELECT identid, has_def FROM idents WHERE name = ?", [ident]
        ).fetchone()
        if row is None or not row[1]:
            return [], [], [], False
        identid = row[0]

        versionid = self._versionid(version)

        fams, c_macros = self._DEF_FAMS[family]
        rows = self.db.execute(
            """
            SELECT vo.filepath, d.deftype, d.defline
            FROM defs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND list_contains(?::VARCHAR[], d.deftype)
              AND (list_contains(?::VARCHAR[], d.family::VARCHAR)
                   OR ? AND d.family = 'C' AND d.deftype = 'macro')
            ORDER BY d.deftype DESC, vo.filepath, d.defline""",
            [versionid, identid, list(dd.VALID_DEFTYPES), fams, c_macros],
        ).fetchall()
        symbol_definitions = [SymbolInstance(path, [line], type) for path, type, line in rows]

        symbol_references = self._lines_by_file(
            """
            SELECT vo.filepath, list(r.refline ORDER BY r.refline)
            FROM refs r JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = r.blobid
            WHERE r.identid = ? AND list_contains(?::VARCHAR[], r.family::VARCHAR)
            GROUP BY vo.filepath ORDER BY vo.filepath""",
            [versionid, identid, self._REF_FAMS[family]],
        )

        symbol_doccomments = self._lines_by_file(
            """
            SELECT vo.filepath, list(d.line ORDER BY d.line)
            FROM docs d JOIN version_objects vo ON vo.versionid = ? AND vo.blobid = d.blobid
            WHERE d.identid = ? AND d.family <> 'B'
            GROUP BY vo.filepath ORDER BY vo.filepath""",
            [versionid, identid],
        )

        return symbol_definitions, symbol_references, symbol_doccomments, True
