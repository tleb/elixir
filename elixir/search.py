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

"""What the search bar suggests: identifiers, files and directories together.

Each gets a score, mostly from how it matches: the same name, then names that
start with the text, then those that have it at the start of a word, then
elsewhere. Names that are used a lot are above those that are not."""

import math
import re
from typing import NamedTuple

from .families import is_config
from .query import FoundIdent, Query
from .web_utils import validate_ident

MAX_SUGGESTIONS = 10
MAX_TEXT_LENGTH = 100
# Names to look up in the version at once, then twice as many each time
FIRST_BATCH = 20

# What the ctags types are shown as, the first one that a name has is used
KINDS = {
    "function": "function",
    "prototype": "function",
    "macro": "macro",
    "define": "macro",
    "config": "config",
    "struct": "struct",
    "union": "union",
    "enum": "enum",
    "typedef": "typedef",
    "variable": "variable",
    "externvar": "variable",
    "compatible": "compatible",
    "enumerator": "enumerator",
    "label": "label",
    "member": "member",
}
# Many of these have common names
KIND_SCORES = {"member": -10, "label": -10, "enumerator": -6, "variable": -4}


# kind: one of the values of KINDS, "identifier", "file" or "directory"
# name: directories end with a slash
class Suggestion(NamedTuple):
    score: float
    kind: str
    name: str


def _has_parts(parts: list[str], name: str) -> bool:
    position = 0
    for part in parts:
        position = name.find(part, position)
        if position == -1:
            return False
        position += len(part)
    return True


def _starts_word(text: str, name: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(text)}", name) is not None


def score_ident(text: str, ident: FoundIdent) -> Suggestion:
    kind = next((KINDS[type] for type in KINDS if type in ident.types), "identifier")
    if ident.name == text:
        return Suggestion(200, kind, ident.name)

    text = text.lower()
    name = ident.name.lower()
    # CONFIG_SMP is also a match for "smp", at the start
    if is_config(ident.name) and not "config_".startswith(text[:7]):
        name = name.removeprefix("config_")

    if name == text:
        score = 90
    elif name.startswith(text):
        score = 78
    elif _starts_word(text, name):
        score = 58
    else:
        score = 44
    score += 4 * math.log10(1 + ident.nrefs)
    score -= min(10, 0.3 * (len(name) - len(text)))
    return Suggestion(score + KIND_SCORES.get(kind, 0), kind, ident.name)


# words: whether each part of the text that is not next to the previous one starts a word
def score_path(text: str, path: str, words: bool) -> Suggestion:
    kind = "directory" if path.endswith("/") else "file"
    name = path.lower().rstrip("/")
    base = name.rpartition("/")[2]
    text = text.lower()
    looks_like_path = re.search("[/.-]", text) is not None
    looks_like_directory = text.endswith("/")
    text = text.strip("/")
    text_base = text.rpartition("/")[2]

    extra_length = abs(len(base) - len(text_base)) * 0.2
    if name == text:
        score = 110
    elif not _has_parts(text.split("/"), name):
        score = 34 if words else 20
        extra_length = (len(name) - len(text)) * 0.5
    elif base == text_base:
        score = 100
    elif base.partition(".")[0] == text_base:
        score = 98
    elif base.startswith(text_base):
        score = 76
    elif _starts_word(text_base, base):
        score = 70
    elif text_base in base:
        score = 52
    elif _starts_word(text, name):
        score = 46
    else:
        score = 40

    if looks_like_path:
        score += 25
    if kind == "directory":
        score += 10 if looks_like_directory else -6
    # Subsystems are used more than what is specific to an architecture or a driver
    if name.startswith("include/linux/"):
        score += 3
    score -= 1.5 * name.count("/") + min(10, extra_length)
    return Suggestion(score, kind, path)


# The name in code such as "struct clk *", "kfree(ptr);" or "&init_task"
_CODE = re.compile(r"[&*\s]*(?:(?:struct|union|enum)\s+)?(\w+)\s*(?:\(.*|[*;,\s]*)", re.ASCII)


def get_searched_ident(text: str) -> str:
    match = _CODE.fullmatch(text)
    return match.group(1) if match else text


def _find_best(q: Query, version: str, text: str, names: list[FoundIdent]) -> dict[str, Suggestion]:
    """The best of these names, at least MAX_SUGGESTIONS if the version defines as many"""
    # Kinds are only known for names of the version. They can only lower a score,
    # so this is the highest that each name can get.
    highest = [(score_ident(text, name).score, name) for name in names]
    highest.sort(key=lambda s: (-s[0], s[1].name))
    found = {}
    start, size = 0, FIRST_BATCH
    while start < len(highest):
        scores = [s.score for s in found.values()]
        if sum(score > highest[start][0] for score in scores) >= MAX_SUGGESTIONS:
            break
        batch = [name for _, name in highest[start : start + size]]
        for ident in q.get_defined(version, batch):
            found[ident.name] = score_ident(text, ident)
        start, size = start + size, size * 2
    return found


# Best first
def search(q: Query, version: str, text: str) -> list[Suggestion]:
    text = text.strip()[:MAX_TEXT_LENGTH]
    if not text:
        return []

    found = {}
    if len(text.strip("/")) >= 2:
        for path, words in q.find_paths(version, text):
            found[path] = score_path(text, path, words)

    text = get_searched_ident(text)
    if validate_ident(text) is not None:
        names = q.find_names(text)
        idents = _find_best(q, version, text, names)
        if text not in idents and (ident := q.find_used_ident(version, text)):
            idents[text] = score_ident(text, ident)
        found.update(idents)
        # This one is slower
        if len(text) >= 3 and len(found) < MAX_SUGGESTIONS:
            others = [name for name in q.find_names_containing(text) if name not in names]
            found.update(_find_best(q, version, text, others))

    return sorted(found.values(), key=lambda s: (-s.score, len(s.name), s.name))[:MAX_SUGGESTIONS]


# For names that do not exist: those with only a few different characters
# idents: whether to look for identifiers, which takes longer than files
def find_closest(q: Query, version: str, text: str, idents: bool = True) -> list[Suggestion]:
    text = text.strip().strip("/")[:MAX_TEXT_LENGTH]
    if len(text) < 3:
        return []
    found = []

    name = get_searched_ident(text)
    if idents and validate_ident(name) is not None:
        max_distance = max(2, len(name) // 4)
        for ident, distance in q.find_closest_idents(version, name, max_distance):
            suggestion = score_ident(name, ident)
            score = math.log10(1 + ident.nrefs) / 3 - distance
            found.append(suggestion._replace(score=score))

    base = text.rpartition("/")[2]
    paths = q.find_closest_files(version, text)
    distances = q.distances(base.lower(), list({path.rpartition("/")[2].lower() for path in paths}))
    for i, path in enumerate(paths):
        distance = distances[path.rpartition("/")[2].lower()]
        if distance <= max(1, len(base) // 4):
            found.append(Suggestion(-distance - i / 100, "file", path))

    return sorted(found, key=lambda s: (-s.score, s.name))[:MAX_SUGGESTIONS]
