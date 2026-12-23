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

"""What the page of an identifier shows, from the symbols that Query returns"""

import re
import shlex
from collections import Counter
from itertools import groupby
from typing import NamedTuple

from .families import FAMILIES, get_file_family
from .query import Query, SymbolInstance
from .repo import decode

FILES_PER_PAGE = 300
# This shows 90% of the files of Linux in full
LINES_PER_FILE = 6
# Struct members can have thousands of definitions. The second one is for pages that
# only have one type. Each definition can be in another file to read.
DEFINITIONS_PER_TYPE = 100
DEFINITIONS_PER_PAGE = 300
# Some files have all of their code on one line
MAX_CODE_LENGTH = 200
BINDINGS_DIR = "Documentation/devicetree/bindings/"
# The others are "Function definition", "Macro definition"...
TITLES = {
    "binding": "Devicetree binding",
    "compatible": "Compatible string definition",
    "documentation": "Documentation comment",
    "externvar": "External variable definition",
}


# A line of code: parts are (text, whether it is the identifier)
class CodeLine(NamedTuple):
    path: str
    number: int
    parts: list[tuple[str, bool]]


# rest: line numbers of the references that are not in lines
class File(NamedTuple):
    path: str
    lines: list[CodeLine]
    rest: list[int]


# more: number of definitions that are after those of lines
# next: number of definitions that come before those
class Definitions(NamedTuple):
    type: str
    title: str
    count: int
    lines: list[CodeLine]
    more: int
    next: int


# files: number of files with references
class Directory(NamedTuple):
    path: str
    name: str
    files: int
    children: list["Directory"]


# Finds an identifier in a line. In Kconfig files, CONFIG_FOO is written FOO
def split_code(code: str, ident: str, path: str) -> list[tuple[str, bool]]:
    if get_file_family(path) == "K":
        ident = ident.removeprefix("CONFIG_")
    code = code.strip()
    parts = re.split(rf"(?<!\w)({re.escape(ident)})(?!\w)", code)
    if len(code) > MAX_CODE_LENGTH:
        # Keep the first match
        start = max(0, len(parts[0]) - MAX_CODE_LENGTH // 2) if len(parts) > 1 else 0
        cut = code[start : start + MAX_CODE_LENGTH]
        parts = re.split(rf"(?<!\w)({re.escape(ident)})(?!\w)", cut)
        parts[0] = "…" * (start > 0) + parts[0]
        parts[-1] += "…" * (start + MAX_CODE_LENGTH < len(code))
    return [(text, i % 2 == 1) for i, text in enumerate(parts) if text]


# Reads the code of (path, line) pairs
def read_lines(
    q: Query, version: str, ident: str, lines: list[tuple[str, int]]
) -> dict[tuple[str, int], CodeLine]:
    files = {
        path: q.get_file_raw(version, "/" + path).split(b"\n")
        for path in {path for path, _ in lines}
    }
    result = {}
    for path, number in lines:
        content = files[path]
        code = decode(content[number - 1]) if number <= len(content) else ""
        if code.lstrip().startswith("/**") and number < len(content):
            # The text of a documentation comment is below its first line
            code = decode(content[number]).strip().removeprefix("*")
        result[path, number] = CodeLine(path, number, split_code(code, ident, path))
    return result


# Returns the lines to show, about count of them, and the others
def split_lines(lines: list, count: int) -> tuple[list, list]:
    # The line that says "1 more" would take as much space
    if len(lines) <= count + 1:
        return lines, []
    return lines[:count], lines[count:]


# Gives a type to documentation, that is shown like definitions: comments before them,
# devicetree bindings after
def add_documentation(
    definitions: list[SymbolInstance], documentation: list[SymbolInstance]
) -> list[SymbolInstance]:
    bindings = [
        s._replace(type="binding") for s in documentation if s.path.startswith(BINDINGS_DIR)
    ]
    comments = [
        s._replace(type="documentation")
        for s in documentation
        if not s.path.startswith(BINDINGS_DIR)
    ]
    return comments + definitions + bindings


# per_type: number of definitions to show, about
# offset: number of definitions to skip
def get_definitions(symbols: list[SymbolInstance], per_type: int, offset: int = 0) -> list[tuple]:
    """(type, total, (path, line) pairs, those left out after them), in the same order"""
    result = []
    for type, group in groupby(symbols, key=lambda symbol: symbol.type):
        lines = [(symbol.path, line) for symbol in group for line in symbol.lines]
        result.append((type, len(lines), *split_lines(lines[offset:], per_type)))
    return result


def get_title(type: str, count: int) -> str:
    title = TITLES.get(type) or f"{type.capitalize()} definition"
    return title if count == 1 else title + "s"


# Two levels of directories, with their number of files. Files are sorted by path.
def get_directories(files: list[SymbolInstance]) -> list[Directory]:
    counts = Counter()
    for file in files:
        parts = file.path.split("/")[:-1]
        counts.update("/".join(parts[:n]) for n in (1, 2) if n <= len(parts))
    directories = {}
    for path in sorted(counts):
        parent, _, name = path.rpartition("/")
        directory = Directory(path, name, counts[path], [])
        if parent:
            directories[parent].children.append(directory)
        else:
            directories[path] = directory
    return list(directories.values())


# The command that would find about the same references
def get_command(ident: str, family: str, directory: str) -> str:
    command = f"git grep -n {shlex.quote(ident)}"
    patterns = FAMILIES[family].patterns
    if directory:
        directory += "/"
        patterns = [directory + pattern for pattern in patterns] or [directory]
    if patterns:
        command += " -- " + " ".join(shlex.quote(pattern) for pattern in patterns)
    return command
