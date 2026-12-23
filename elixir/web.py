#  This file is part of Elixir, a source code cross-referencer.
#
#  Copyright (C) 2017--2020 Mikaël Bouillot <mikael.bouillot@bootlin.com>
#  and contributors.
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

import datetime
import hashlib
import math
import os
import re
from collections import Counter, namedtuple
from html import escape
from pathlib import Path
from typing import Any
from urllib import parse

import falcon
import jinja2

from . import results
from .api import ApiIdentGetterResource
from .families import FAMILIES, get_file_family, valid_family
from .filters import FilterContext, Link, get_links
from .projects import PROJECTS
from .query import (
    MAX_FILE_SYMBOLS,
    MAX_LINKED_SIZE,
    FileSymbol,
    IdentToken,
    Query,
    SymbolInstance,
    open_queries,
)
from .repo import decode
from .search import Suggestion, find_closest, parse_searched_ident, search
from .web_utils import (
    CURRENT_DIR,
    Config,
    IdentConverter,
    ProjectConverter,
    RequestContext,
    VersionList,
    get_elixir_repo_url,
    get_elixir_version_string,
    validate_ident,
    validate_project,
    validate_version,
)

ELIXIR_VERSION_STRING = get_elixir_version_string()
ELIXIR_REPO_LINK = get_elixir_repo_url(ELIXIR_VERSION_STRING)

DEFAULT_PROJECT = "linux"


# Error with extra information about browsed project,
# to be used in project/version URLs
class ElixirProjectError(falcon.errors.HTTPError):
    def __init__(
        self,
        title,
        description,
        project=None,
        version=None,
        query=None,
        status=falcon.HTTP_BAD_REQUEST,
        extra_template_args=None,
        **kwargs,
    ):
        self.project = project
        self.version = version
        self.query = query
        self.extra_template_args = extra_template_args or {}
        super().__init__(status, title=title, description=description, **kwargs)


# Generate a summary of error details for a bug report
def generate_error_details(req, resp, title, details):
    return (
        f"Request date: {datetime.datetime.now()}\n"
        + f"Path: {req.path}\n"
        + f"Query string: {req.query_string}\n"
        + f"Method: {req.method}\n"
        + f"Status code: {resp.status}\n"
        + f"Error title: {title}\n"
        + f"Error details: {details}\n"
    )


def get_github_issue_url(details: str):
    body = (
        "TODO: add information on how you reached the error here and "
        + "validate the details below.\n\n"
        + "---\n\n"
        + details
    )

    return "https://github.com/bootlin/elixir/issues/new?body=" + parse.quote(body)


# Generate an error page, with the project if the exception has one
def get_error_page(req, resp, exception):
    report_error_details = generate_error_details(req, resp, exception.title, exception.description)

    template_ctx = {
        "projects": get_projects(req.context.queries),
        "source_base_url": "/",
        "elixir_version_string": req.context.config.version_string,
        "elixir_repo_url": req.context.config.repo_url,
        "referer": req.referer if req.referer != req.uri else None,
        "bug_report_url": get_github_issue_url(report_error_details),
        "home_page_url": "/",
        "report_error_details": report_error_details,
        "error_title": exception.title,
    }

    if (
        getattr(exception, "project", None) is not None
        and getattr(exception, "query", None) is not None
    ):
        # Add details about current project
        query = exception.query
        project = exception.project
        version = exception.version

        if version not in query.versions:
            # If details about current version are not available, make base links
            # point to latest.
            # current_tag is not set to latest to avoid latest being highlighted in the sidebar
            version = query.get_version_name("latest") or "latest"

        template_ctx = {
            **template_ctx,
            "current_project": project,
            "current_tag": version,
            "versionless_url": "source",
            "version_list_url": get_version_list_url(req.context, project),
            "home_page_url": get_source_base_url(project, version),
            "source_base_url": get_source_base_url(project, version),
            "search_url": get_search_url(project, version),
        }

    if exception.description is not None:
        template_ctx["error_details"] = exception.description

    template_ctx = {
        **template_ctx,
        **getattr(exception, "extra_template_args", {}),
    }

    template = req.context.jinja_env.get_template("error.html")
    result = template.render(template_ctx)

    return result


# Validates project and version, returns project, version and query.
# Redirects requests with latest, latest-rc, or the tag or a former name of a version.
# To be used in project/version URLs
def validate_project_and_version(req, project, version):
    ctx = req.context
    project = validate_project(parse.unquote(project))
    if project is None:
        raise ElixirProjectError("Error", "Invalid project name")

    query = ctx.queries.get(project)
    if not query:
        raise ElixirProjectError("Error", "Unknown project", status=falcon.HTTP_NOT_FOUND)

    version = validate_version(parse.unquote(version))
    if version is None:
        raise ElixirProjectError("Error", "Invalid version", project=project, query=query)

    name = query.get_version_name(version)
    if name is None:
        raise ElixirProjectError(
            "Error",
            "Unknown version",
            project=project,
            version=version,
            query=query,
            status=falcon.HTTP_NOT_FOUND,
        )

    if name != version:
        parts = req.path.split("/")
        parts[2] = parse.quote(name, safe="")
        location = "/".join(parts)
        if req.query_string:
            location += "?" + req.query_string
        if version in ("latest", "latest-rc"):
            raise falcon.HTTPFound(location)
        raise falcon.HTTPMovedPermanently(location)

    return project, name, query


# Quotes the path of a file for a URL
def quote_path(path: str) -> str:
    return parse.quote(path, safe="/,+=:;@")


# Returns base url of source pages
# project and version are assumed to be unquoted
def get_source_base_url(project: str, version: str) -> str:
    return f"/{parse.quote(project, safe='')}/{parse.quote(version, safe='')}/source"


# Converts ParsedSourcePath to a string with corresponding URL path
def stringify_source_path(project: str, version: str, path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    path = f"{get_source_base_url(project, version)}{quote_path(path)}"
    return path.rstrip("/")


# Handles the '/' URL
class IndexResource:
    def on_get(self, req, resp):
        ctx = req.context
        project = DEFAULT_PROJECT

        query = ctx.queries.get(project)
        if not query:
            raise ElixirProjectError(
                "Error",
                f"Unknown default project: {project}",
                status=falcon.HTTP_INTERNAL_SERVER_ERROR,
            )

        version = query.get_version_name("latest") or "latest"
        resp.status = falcon.HTTP_FOUND
        resp.location = stringify_source_path(project, version, "/")
        return


# Handles source URLs, those of the root directory have no path
class SourceResource:
    def on_get(self, req, resp, project: str, version: str, path: str = ""):
        project, version, query = validate_project_and_version(req, project, version)

        path = parse.unquote(path)
        if not path.startswith("/") and len(path) != 0:
            path = f"/{path}"

        if path.endswith("/"):
            resp.status = falcon.HTTP_MOVED_PERMANENTLY
            resp.location = stringify_source_path(project, version, path)
            return

        # It cannot be in the argument of a command
        if "\0" in path:
            raise ElixirProjectError(
                "Error",
                "Path contains characters that are not allowed",
                project=project,
                version=version,
                query=query,
            )

        raw_param = req.get_param("raw")
        if raw_param is not None and raw_param.strip() != "0":
            generate_raw_source(resp, query, project, version, path, download=True)
        elif req.get_param("text") is not None:
            generate_raw_source(resp, query, project, version, path, download=False)
        else:
            resp.content_type = falcon.MEDIA_HTML
            resp.status, resp.text = generate_source_page(
                req.context, query, project, version, path
            )


# Returns the URL of an ident page
# family: "A" searches everything, it is not in the URL
# project, version and ident are assumed to be unquoted
def stringify_ident_path(project, version, family, ident) -> str:
    family = "" if family == "A" else f"/{parse.quote(family, safe='')}"
    project = parse.quote(project, safe="")
    version = parse.quote(version, safe="")
    return f"/{project}/{version}{family}/ident/{parse.quote(ident, safe='')}"


# Returns the URL that the search form is sent to
def get_search_url(project: str, version: str) -> str:
    return f"/{parse.quote(project, safe='')}/{parse.quote(version, safe='')}/search"


def get_suggestion_url(project: str, version: str, suggestion: Suggestion) -> str:
    if suggestion.kind in ("file", "directory"):
        return stringify_source_path(project, version, suggestion.name)
    return stringify_ident_path(project, version, "A", suggestion.name)


# Suggestions of the search bar, as JSON
class SuggestionsResource:
    def on_get(self, req, resp):
        project = validate_project(req.get_param("p"))
        query = req.context.queries.get(project)
        if not query:
            raise falcon.HTTPNotFound(title="Unknown project")
        version = query.get_version_name(req.get_param("v") or "latest")
        if version is None:
            raise falcon.HTTPNotFound(title="Unknown version")

        resp.media = [
            {
                "kind": suggestion.kind,
                "name": suggestion.name,
                "url": get_suggestion_url(project, version, suggestion),
            }
            for suggestion in search(query, version, req.get_param("q") or "")
        ]


# Handles the search form, opens the first suggestion
class SearchResource:
    def on_get(self, req, resp, project: str, version: str):
        project, version, query = validate_project_and_version(req, project, version)

        text = (req.get_param("q") or "").strip()
        if not text:
            raise falcon.HTTPFound(stringify_source_path(project, version, ""))

        suggestions = search(query, version, text)
        if suggestions:
            raise falcon.HTTPFound(get_suggestion_url(project, version, suggestions[0]))

        resp.content_type = falcon.MEDIA_HTML
        resp.status = falcon.HTTP_NOT_FOUND
        resp.text = generate_not_found_page(
            req.context,
            project,
            version,
            text,
            f"{get_search_url(project, version)}?q={parse.quote_plus(text)}",
            closest=find_closest(query, version, text),
            in_other_version=query.ident_exists(parse_searched_ident(text)[0], "A"),
        )


# Handles the search form of previous versions of Elixir, that other sites link to
class IdentSearchResource:
    def on_get(self, req, resp, project: str, version: str):
        project, version, query = validate_project_and_version(req, project, version)

        ident = req.get_param("i")
        if ident is None:
            resp.status = falcon.HTTP_FOUND
            resp.location = stringify_source_path(project, version, "")
            return

        family = req.get_param("f")
        if not valid_family(family):
            family = "A"

        ident = ident.strip()
        if not ident:
            raise ElixirProjectError(
                "Error",
                "Invalid identifier",
                project=project,
                version=version,
                query=query,
            )

        resp.status = falcon.HTTP_MOVED_PERMANENTLY
        resp.location = stringify_ident_path(project, version, family, ident)


# Returns the number of files that come before those of this page
def get_offset(req, name: str) -> int:
    offset = req.get_param(name) or ""
    return int(offset) if re.fullmatch("[0-9]{1,9}", offset) else 0


# Handles ident URLs, the family is optional
# Path parameters are assumed to be unquoted by converters
class IdentResource:
    def on_get(self, req, resp, project: str, version: str, ident: str, family: str = "A"):
        project, version, query = validate_project_and_version(req, project, version)

        family = parse.unquote(family)
        if not valid_family(family):
            family = "A"

        ident = parse.unquote(ident)
        validated_ident = validate_ident(ident)
        if validated_ident is None:
            raise ElixirProjectError(
                "Error",
                "Invalid identifier",
                project=project,
                version=version,
                query=query,
                extra_template_args={"searched_text": ident},
            )

        ident = validated_ident

        resp.content_type = falcon.MEDIA_HTML
        if req.get_param("popup") is not None:
            resp.text = generate_ident_popup(req.context, query, project, version, family, ident)
            return
        resp.status, resp.text = generate_ident_page(
            req.context,
            query,
            project,
            version,
            family,
            ident,
            directory=(req.get_param("dir") or "").strip("/"),
            offset=get_offset(req, "offset"),
            type=req.get_param("type"),
            type_offset=get_offset(req, "type_offset"),
        )


# Handles /{project}/versions, the contents of the version menu. It is not in each
# page as Linux has thousands of versions
# ?list=<hash> is for script.js: only the list, that browsers can keep
class VersionsResource:
    def on_get(self, req, resp, project: str):
        query = req.context.queries.get(project)
        if not query:
            raise ElixirProjectError("Error", "Unknown project", status=falcon.HTTP_NOT_FOUND)

        version_list = req.context.version_lists[project]
        resp.content_type = falcon.MEDIA_HTML
        hash = req.get_param("list")
        if hash is not None:
            resp.text = version_list.html
            # During an update, processes can have different lists
            if hash == version_list.hash:
                resp.cache_control = ("public", "max-age=31536000", "immutable")
            return

        version = query.get_version_name("latest") or "latest"
        url = get_source_base_url(project, version)
        resp.text = req.context.jinja_env.get_template("versions.html").render(
            get_layout_template_context(req.context, url, project, version),
            version_list=version_list.html,
        )


# Handles /{project}/{version} URL, without path
class IncompleteURLRedirectResource:
    def on_get(self, req, resp, project: str, version: str = "latest"):
        ctx = req.context

        query = ctx.queries.get(project)
        if not query:
            raise ElixirProjectError(
                "Error",
                f"Unknown default project: {project}",
                status=falcon.HTTP_INTERNAL_SERVER_ERROR,
            )

        version = version or "latest"
        version = query.get_version_name(version) or version

        resp.status = falcon.HTTP_FOUND
        resp.location = stringify_source_path(project, version, "/")


# Handles /{project}/{version}/... URLs with unknown "command"
class UnknownPathResource:
    def on_get(
        self,
        req,
        resp,
        project: str,
        version: str,
        family: str = "",
        subcmd: str = "",
        path: str = "",
    ):
        project, version, query = validate_project_and_version(req, project, version)

        raise ElixirProjectError(
            "Error",
            "Invalid path",
            project=project,
            version=version,
            query=query,
        )


# Tuple of project name and URL to root of that project
# Used to render project list
ProjectEntry = namedtuple("ProjectEntry", "name, url")


def get_projects(queries: dict[str, Query]) -> list[ProjectEntry]:
    return [ProjectEntry(p, f"/{p}/latest/source") for p in queries]


def get_version_lists(
    queries: dict[str, Query], jinja_env: jinja2.Environment
) -> dict[str, VersionList]:
    template = jinja_env.get_template("version_list.html")
    lists = {}
    for project, query in queries.items():
        html = template.render(project=project, versions=query.version_menu)
        lists[project] = VersionList(html, hashlib.sha256(html.encode()).hexdigest()[:12])
    return lists


def get_version_list_url(ctx: RequestContext, project: str) -> str:
    return f"/{project}/versions?list={ctx.version_lists[project].hash}"


# Returns template context used by the layout template
# url: URL of the page
# project: name of the project
# version: version of the project
def get_layout_template_context(
    ctx: RequestContext, url: str, project: str, version: str
) -> dict[str, Any]:
    return {
        "projects": get_projects(ctx.queries),
        # Without the project and the version, ex: "source/mm/slub.c"
        "versionless_url": url.split("/", 3)[3],
        "version_list_url": get_version_list_url(ctx, project),
        "elixir_version_string": ctx.config.version_string,
        "elixir_repo_url": ctx.config.repo_url,
        "source_base_url": get_source_base_url(project, version),
        "search_url": get_search_url(project, version),
        "current_project": project,
        "current_tag": parse.unquote(version),
    }


# Generate raw source response
# download: whether browsers should save the file or show it as text
def generate_raw_source(resp, query, project, version, path, download):
    type = query.get_file_type(version, path)
    if type != "blob":
        raise ElixirProjectError(
            "File not found",
            "This file does not exist.",
            status=falcon.HTTP_NOT_FOUND,
            query=query,
            project=project,
            version=version,
        )
    else:
        resp.data = query.get_file_raw(version, path)
        if download:
            resp.content_type = "application/octet-stream"
            resp.downloadable_as = path.split("/")[-1]
        else:
            resp.content_type = "text/plain; charset=utf-8"
            resp.set_header("X-Content-Type-Options", "nosniff")
        # Cache for 24 hours
        resp.cache_control = ("max-age=86400",)
        # Sandbox result just in case
        resp.set_header("Content-Security-Policy", "sandbox; default-src 'none'")


# Number of lines in each block of a source page, see format_code()
LINES_PER_BLOCK = 100


# Guesses file format based on filename, returns the lines of code as HTML
def highlight(filename: str, code: str, links: list[Link]) -> list[str]:
    import pygments
    import pygments.lexers
    from pygments.lexers.asm import GasLexer
    from pygments.lexers.r import SLexer

    from .formatter import LinkFormatter

    try:
        lexer = pygments.lexers.guess_lexer_for_filename(filename, code)
        if filename.endswith(".S") and isinstance(lexer, SLexer):
            lexer = GasLexer()
    except pygments.util.ClassNotFound:
        lexer = pygments.lexers.get_lexer_by_name("text")

    lexer.stripnl = False
    # Pygments closes its tags at the end of each line, so lines can be split
    formatter = LinkFormatter(links, nowrap=True)
    return pygments.highlight(code, lexer, formatter).removesuffix("\n").split("\n")


# Returns code formatted as HTML
#
# Lines are grouped in blocks, which each have their line numbers and their code. Browsers
# skip the layout of blocks that are off-screen (see content-visibility in style.css).
# Otherwise, they need a lot of time on big files, for example on each change of zoom level.
# The code is not in <pre> elements, as Firefox adds an empty line between them when copying.
def format_code(filename: str, code: str, links: list[Link]) -> str:
    if len(code) > MAX_LINKED_SIZE:
        lines = escape(code).removesuffix("\n").split("\n")
    else:
        lines = highlight(filename, code, links)

    digits = len(str(len(lines)))
    # Length of the longest line, to reserve the width of the page
    columns = max(len(line.expandtabs(8)) for line in code.split("\n"))
    result = [f'<div class="highlight" style="--digits: {digits}; --columns: {columns}">\n']
    for start in range(0, len(lines), LINES_PER_BLOCK):
        block = list(enumerate(lines[start : start + LINES_PER_BLOCK], start + 1))
        result += [
            f'<div class="code-block" style="--lines: {len(block)}">\n<div class="linenos">',
            *(f'<a id="L{n}" href="#L{n}">{n}</a>' for n, _ in block),
            '</div>\n<div class="code">',
            *(f'<span id="codeline-{n}">{line}\n</span>' for n, line in block),
            "</div>\n</div>\n",
        ]
    result.append("</div>\n")
    return "".join(result)


# Generate formatted HTML of a file, with links (for ex. to identifiers)
# q: Query object
# project: name of the requested project
# version: requested version of the project
# path: path to the file in the repository
# code, idents: see Query.get_file_with_idents()
def generate_source(
    q: Query, project: str, version: str, path: str, code: str, idents: list[IdentToken]
) -> str:
    _, fname = os.path.split(path)
    family = get_file_family(path)

    def get_ident_url(ident, ident_family):
        return stringify_ident_path(project, version, ident_family, ident)

    filter_ctx = FilterContext(
        q,
        version,
        family,
        path,
        idents,
        get_ident_url,
        lambda path: stringify_source_path(project, version, path),
        lambda rel_path: stringify_source_path(
            project, version, f"{os.path.dirname(path)}/{rel_path}"
        ),
    )

    links = get_links(filter_ctx, PROJECTS[project], code) if len(code) <= MAX_LINKED_SIZE else []
    return format_code(fname, code, links)


# Groups of symbols in the sidebar of source pages, with the types that they have
SYMBOL_GROUPS = {
    "Functions": ("function", "prototype"),
    "Types": ("struct", "union", "enum", "typedef"),
    "Variables": ("variable", "externvar"),
    "Macros": ("macro", "define"),
    "Enumerators": ("enumerator",),
    "Configuration": ("config",),
    "Labels": ("label",),
}


# Returns the groups that are not empty, as (title, symbols)
def group_symbols(symbols: list[FileSymbol]) -> list[tuple[str, list[FileSymbol]]]:
    groups = [
        (title, [symbol for symbol in symbols if symbol.type in types])
        for title, types in SYMBOL_GROUPS.items()
    ]
    return [group for group in groups if group[1]]


# Modes of Git, as shown by ls
MODES = {
    "040000": "drwxr-xr-x",
    "160000": "drwxr-xr-x",  # submodule
    "120000": "lrwxrwxrwx",
    "100755": "-rwxr-xr-x",
}

IMAGE_EXTENSIONS = (".bmp", ".gif", ".ico", ".jpeg", ".jpg", ".pbm", ".png", ".ppm", ".svg")


# Like ls -h: two significant digits, rounded up
def format_size(size: int) -> str:
    unit = ""
    for next_unit in "KMG":
        if math.ceil(size) < 1024:
            break
        size /= 1024
        unit = next_unit
    if unit and size <= 9.9:
        return f"{math.ceil(size * 10) / 10}{unit}"
    return f"{math.ceil(size)}{unit}"


# Represents a line of ls -lh
# kind: directory, submodule, symlink, executable, image or file
# mode, size: as shown by ls
# url: absolute URL of the file, None for submodules
# target: contents of a symlink, None for others
DirectoryEntry = namedtuple("DirectoryEntry", "kind, mode, size, name, url, target")


# Returns a list of DirectoryEntry objects with information about files in a directory
# base_url: file URLs will be created by appending file path to this URL. It shouldn't end with a slash
# version: requested version of the project
# path: path to the directory in the repository
def get_directory_entries(q: Query, base_url, version: str, path: str) -> list[DirectoryEntry]:
    dir_entries = []

    for type, name, size, perm in q.get_dir_contents(version, path):
        file_path = f"{path}/{name}"
        url = f"{base_url}{quote_path(file_path)}"
        target = None

        if type == "tree":
            kind = "directory"
        elif type == "commit":
            kind, url = "submodule", None
        elif perm == "120000":
            kind = "symlink"
            target = decode(q.get_file_raw(version, file_path))
            url = f"{base_url}{quote_path(os.path.abspath(f'{path}/{target}'))}"
        elif perm == "100755":
            kind = "executable"
        elif name.lower().endswith(IMAGE_EXTENSIONS):
            kind = "image"
        else:
            kind = "file"

        size = format_size(int(size)) if type == "blob" else "-"
        mode = MODES.get(perm, "-rw-r--r--")
        dir_entries.append(DirectoryEntry(kind, mode, size, name, url, target))

    return dir_entries


# Returns the last line of a directory page, ex: "1 directory, 20 files"
def count_directory_entries(entries: list[DirectoryEntry]) -> str:
    kinds = [entry.kind for entry in entries]
    directories, submodules = kinds.count("directory"), kinds.count("submodule")
    counts = [(directories, "directory", "directories")]
    if submodules:
        counts.append((submodules, "submodule", "submodules"))
    counts.append((len(kinds) - directories - submodules, "file", "files"))
    return ", ".join(f"{n} {one if n == 1 else many}" for n, one, many in counts)


# Generates response (status code and optionally HTML) of the `source` route
def generate_source_page(
    ctx: RequestContext, q: Query, project: str, version: str, path: str
) -> tuple[int, str]:

    status = falcon.HTTP_OK
    source_base_url = get_source_base_url(project, version)

    type = q.get_file_type(version, path)

    # Generate breadcrumbs
    path_split = path.split("/")[1:]
    path_temp = ""
    breadcrumb_urls = []
    for p in path_split:
        path_temp += "/" + p
        breadcrumb_urls.append((p, f"{source_base_url}{quote_path(path_temp)}"))

    if type == "tree":
        back_path = os.path.dirname(path[:-1])
        if back_path == "/":
            back_path = ""

        dir_entries = get_directory_entries(q, source_base_url, version, path)
        template_ctx = {
            "dir_entries": dir_entries,
            "dir_counts": count_directory_entries(dir_entries),
            "back_url": f"{source_base_url}{quote_path(back_path)}" if path != "" else None,
        }
        template = ctx.jinja_env.get_template("tree.html")
    elif type == "blob":
        code, idents = q.get_file_with_idents(version, path)
        symbols = q.get_file_symbols(version, path)
        template_ctx = {
            "code": generate_source(q, project, version, path, code, idents),
            "without_links": len(code) > MAX_LINKED_SIZE,
            "symbol_groups": group_symbols(symbols),
            "symbol_count": f"{len(symbols):,}" + "+" * (len(symbols) == MAX_FILE_SYMBOLS),
            "path": path,
        }
        template = ctx.jinja_env.get_template("source.html")
    else:
        page = generate_not_found_page(
            ctx,
            project,
            version,
            path[1:],
            stringify_source_path(project, version, path),
            closest=find_closest(q, version, path, idents=False),
            breadcrumb_urls=breadcrumb_urls,
        )
        return (falcon.HTTP_NOT_FOUND, page)

    # Create titles like this:
    # root path: "Linux source code (v5.5.6) - Bootlin"
    # first level path: "arch - Linux source code (v5.5.6) - Bootlin"
    # deeper paths: "Makefile - arch/um/Makefile - Linux source code (v5.5.6) - Bootlin"
    if path == "":
        title_path = ""
    elif len(path_split) == 1:
        title_path = f"{path_split[0]} - "
    else:
        title_path = f"{path_split[-1]} - {'/'.join(path_split)} - "

    # Create template context
    data = {
        **get_layout_template_context(
            ctx, stringify_source_path(project, version, path), project, version
        ),
        "title_path": title_path,
        "path": path,
        "breadcrumb_urls": breadcrumb_urls,
        **template_ctx,
    }

    return (status, template.render(data))


# Returns the part of the template context that ident pages and popups share
# definitions: see Query.get_definitions(), with documentation that has types
# files: files with references to show, among all of them
# definitions_offset: number of definitions of each type to skip
def get_results_context(
    q: Query,
    project: str,
    version: str,
    family: str,
    ident: str,
    definitions: list[SymbolInstance],
    files: list[SymbolInstance],
    definitions_per_type: int = results.DEFINITIONS_PER_TYPE,
    lines_per_file: int = results.LINES_PER_FILE,
    definitions_offset: int = 0,
) -> dict[str, Any]:
    by_type = results.get_definitions(definitions, definitions_per_type, definitions_offset)
    lines = [line for _, _, shown, _ in by_type for line in shown]
    by_file = [(file.path, *results.split_lines(file.lines, lines_per_file)) for file in files]
    lines += [(path, line) for path, shown, _ in by_file for line in shown]
    code = results.read_lines(q, version, ident, lines)
    return {
        "source_base_url": get_source_base_url(project, version),
        "searched_ident": ident,
        "ident_url": stringify_ident_path(project, version, family, ident),
        "definitions": [
            results.Definitions(
                type,
                results.get_title(type, count),
                count,
                [code[line] for line in shown],
                len(rest),
                definitions_offset + len(shown),
            )
            for type, count, shown, rest in by_type
        ],
        # To align the code
        "path_width": max(
            (len(f"{path}:{line}") for _, _, shown, _ in by_type for path, line in shown), default=0
        ),
        "files": [
            results.File(path, [code[path, line] for line in shown], rest)
            for path, shown, rest in by_file
        ],
    }


# Generates a summary of the ident page, that popup.js shows in source pages
def generate_ident_popup(
    ctx: RequestContext, q: Query, project: str, version: str, family: str, ident: str
) -> str:
    definitions = q.get_definitions(version, ident, family)
    documentation = q.get_documentation(version, ident, family)
    files = q.get_references(version, ident, family)
    data = {
        **get_results_context(
            q,
            project,
            version,
            family,
            ident,
            results.add_documentation(definitions, documentation),
            files[:3],
            definitions_per_type=3,
            lines_per_file=3,
        ),
        "definition_count": len(definitions),
        "file_count": len(files),
        "reference_count": sum(len(file.lines) for file in files),
    }
    return ctx.jinja_env.get_template("popup.html").render(data)


# Generates response (status code and optionally HTML) of the `ident` route
# directory: only show the references of this directory, all if empty
# offset: number of files with references to skip
# type: only show the definitions of this type, or documentation, all if None
# type_offset: number of them to skip
def generate_ident_page(
    ctx: RequestContext,
    q: Query,
    project: str,
    version: str,
    family: str,
    ident: str,
    directory: str,
    offset: int,
    type: str | None,
    type_offset: int,
) -> tuple[int, str]:

    definitions = q.get_definitions(version, ident, family)
    documentation = q.get_documentation(version, ident, family)
    all_files = q.get_references(version, ident, family)
    url = stringify_ident_path(project, version, family, ident)

    if not (definitions or documentation or all_files):
        # Links lead to names of other versions, but not to unknown names: this
        # is not slow for crawlers
        in_other_version = q.ident_exists(ident, "A")
        page = generate_not_found_page(
            ctx,
            project,
            version,
            ident,
            url,
            closest=[] if in_other_version else find_closest(q, version, ident),
            in_other_version=in_other_version,
            limit=FAMILIES[family].limit,
            unlimited_url=stringify_ident_path(project, version, "A", ident),
        )
        return (falcon.HTTP_NOT_FOUND, page)

    files = [f for f in all_files if not directory or f.path.startswith(directory + "/")]
    page = files[offset : offset + results.FILES_PER_PAGE]

    symbols = results.add_documentation(definitions, documentation)
    types = Counter(symbol.type for symbol in symbols for _ in symbol.lines)
    if type in types:
        symbols = [symbol for symbol in symbols if symbol.type == type]
        per_type = results.DEFINITIONS_PER_PAGE
    else:
        type, type_offset, per_type = None, 0, results.DEFINITIONS_PER_TYPE

    data = {
        **get_layout_template_context(ctx, url, project, version),
        **get_results_context(
            q,
            project,
            version,
            family,
            ident,
            symbols,
            page,
            definitions_per_type=per_type,
            definitions_offset=type_offset,
        ),
        "searched_text": ident,
        # To remove the limit to a family
        "limit": FAMILIES[family].limit,
        "unlimited_url": stringify_ident_path(project, version, "A", ident),
        "definition_count": sum(len(symbol.lines) for symbol in definitions),
        "file_count": len(files),
        "reference_count": sum(len(file.lines) for file in files),
        "all_file_count": len(all_files),
        "all_reference_count": sum(len(file.lines) for file in all_files),
        "directories": results.get_directories(all_files),
        "current_directory": directory,
        "types": types,
        "current_type": type,
        "offset": offset,
        "command": results.get_command(ident, family, directory),
    }

    return (falcon.HTTP_OK, ctx.jinja_env.get_template("ident.html").render(data))


# Generates the page of an identifier, a file or a search that has nothing
# url: URL of the page
# closest: names to suggest
# args: for the template
def generate_not_found_page(
    ctx: RequestContext,
    project: str,
    version: str,
    text: str,
    url: str,
    closest: list[Suggestion],
    **args,
) -> str:
    data = {
        **get_layout_template_context(ctx, url, project, version),
        "searched_text": text,
        "closest": [(s.kind, s.name, get_suggestion_url(project, version, s)) for s in closest],
        **args,
    }
    return ctx.jinja_env.get_template("not_found.html").render(data)


# Returns the directory of a path with its slash, and the name
def split_path(path: str) -> tuple[str, str]:
    directory, slash, name = path.rpartition("/")
    return directory + slash, name


# Returns ex: "1 file" or "9,531 files"
def format_count(n: int, name: str) -> str:
    return f"{n:,} {name}{'' if n == 1 else 's'}"


# Returns a URL with parameters, without those that are empty
def add_params(url: str, **params: Any) -> str:
    query = parse.urlencode({name: value for name, value in params.items() if value})
    return f"{url}?{query}" if query else url


# Returns the URL of each static file, with a checksum: browsers can keep them for a
# long time, see docker/000-default.conf
def get_static_urls() -> dict[str, str]:
    static = Path(CURRENT_DIR, "static")
    urls = {}
    for file in static.rglob("*"):
        if file.is_file():
            name = file.relative_to(static).as_posix()
            hash = hashlib.sha256(file.read_bytes()).hexdigest()[:12]
            urls[name] = f"/static/{name}?h={hash}"
    return urls


def get_jinja_env():
    loader = jinja2.FileSystemLoader(os.path.join(CURRENT_DIR, "templates"))
    env = jinja2.Environment(loader=loader, autoescape=True)
    env.filters["quote_path"] = quote_path
    env.filters["add_params"] = add_params
    env.filters["split_path"] = split_path
    env.filters["count"] = format_count
    # Fails when the file does not exist
    env.globals["static_url"] = get_static_urls().__getitem__
    return env


# see https://falcon.readthedocs.io/en/v3.1.2/user/recipes/raw-url-path.html
# Replaces the default, unquoted URL with a quoted version
# NOTE: this is non-standard and it's not guaranteed to work on all WSGI servers
class RawPathComponent:
    def process_request(self, req, _):
        raw_uri = req.env.get("RAW_URI") or req.env.get("REQUEST_URI")
        if raw_uri:
            req.path, _, _ = raw_uri.partition("?")
        else:
            req.path = quote_path(req.path)


# Adds request context to all requests
class RequestContextMiddleware:
    def __init__(self, context):
        self.context = context

    def process_request(self, req, _resp):
        req.context = self.context


# Serializes caught exceptions to JSON or HTML
# See https://falcon.readthedocs.io/en/stable/api/app.html#falcon.App.set_error_serializer
def error_serializer(req, resp, exception):
    preferred = req.client_prefers((falcon.MEDIA_HTML, falcon.MEDIA_JSON))

    if preferred is not None:
        if preferred == falcon.MEDIA_JSON:
            resp.data = exception.to_json()
            resp.content_type = falcon.MEDIA_JSON
        elif preferred == falcon.MEDIA_HTML:
            resp.text = get_error_page(req, resp, exception)
            resp.content_type = falcon.MEDIA_HTML

    resp.append_header("Vary", "Accept")


# Builds and returns the Falcon application
# root: directory of all projects, ex: "/srv/elixir-data/"
def get_application(root):
    queries = open_queries(root)
    jinja_env = get_jinja_env()
    context = RequestContext(
        Config(ELIXIR_VERSION_STRING, ELIXIR_REPO_LINK),
        queries,
        jinja_env,
        get_version_lists(queries, jinja_env),
    )
    app = falcon.App(
        middleware=[
            RawPathComponent(),
            RequestContextMiddleware(context),
        ]
    )

    app.router_options.converters["project"] = ProjectConverter
    app.router_options.converters["ident"] = IdentConverter

    app.set_error_serializer(error_serializer)

    app.add_route("/", IndexResource())
    app.add_route("/{project}/{version}/source/{path:path}", SourceResource())
    app.add_route("/{project}/{version}/source", SourceResource())
    app.add_route("/{project}/{version}/ident", IdentSearchResource())
    app.add_route("/{project}/{version}/ident/{ident}", IdentResource())
    app.add_route("/{project}/{version}/{family}/ident/{ident}", IdentResource())

    app.add_route("/{project}/{version}/search", SearchResource())
    app.add_route("/acp", SuggestionsResource())
    app.add_route("/api/ident/{project:project}/{ident:ident}", ApiIdentGetterResource())

    app.add_route("/{project}", IncompleteURLRedirectResource())
    app.add_route("/{project}/versions", VersionsResource())
    app.add_route("/{project}/{version}", IncompleteURLRedirectResource())
    app.add_route("/{project}/{version}/", IncompleteURLRedirectResource())
    app.add_route("/{project}/{version}/{family}", UnknownPathResource())
    app.add_route("/{project}/{version}/{family}/{subcmd}", UnknownPathResource())
    app.add_route("/{project}/{version}/{family}/{subcmd}/{path:path}", UnknownPathResource())

    return app
