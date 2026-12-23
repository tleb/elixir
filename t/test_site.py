# Follow all the links of the site, on the project of history.py
#
# This file is part of Elixir, a source code cross-referencer.
#
# Elixir is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Elixir is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with Elixir.  If not, see <http://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import hashlib
import html
import posixpath
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote, urldefrag, urljoin

import history
import pytest
from falcon import testing

from elixir import repo, web
from elixir.web import get_application

# Defined in a newer version, when the file that has it was already indexed: it
# is a link, but its page has nothing in older versions
LATE_IDENTS = {
    f"/linux/{tag}{family}/ident/late_name" for tag in ("v6.1", "v6.2") for family in ("", "/C")
}


@pytest.fixture(scope="module")
def client(history_dir):
    return testing.TestClient(get_application(str(history_dir.parent)))


@pytest.fixture(scope="module")
def pages(client):
    """All the pages found by following links from /: URL -> response"""
    pages = {}
    todo = ["/"]
    while todo:
        url = todo.pop()
        if url in pages:
            continue
        page = pages[url] = client.simulate_get(url)
        if "location" in page.headers:
            todo.append(page.headers["location"])
        elif is_html(page):
            todo += links(url, page.text)
    return pages


def is_html(page):
    return page.status_code == 200 and page.headers["content-type"].startswith("text/html")


def links(url, text):
    urls = {
        urldefrag(urljoin(url, html.unescape(u))).url
        for u in re.findall(r'<a [^>]*?href="(.*?)"', text)
    }
    # Apache handles ?ui=
    return {u for u in urls if u.startswith("/") and "?ui=" not in u}


@pytest.fixture(scope="module")
def tree(history_dir):
    """(tag, path) of the files and directories that are shown -> content of
    files, target of symlinks, or None for directories"""
    tree = {}
    for tag in history.TAGS:
        for line in history.git(history_dir / "repo", "ls-tree", "-rtz", tag).split(b"\0")[:-1]:
            meta, path = line.split(b"\t")
            mode, type, hash = meta.decode().split()
            path = path.decode()
            if type == "commit" or path.startswith("."):
                continue
            content = None
            if type == "blob":
                content = history.git(history_dir / "repo", "cat-file", "blob", hash)
            if mode == "120000":
                content = history.Symlink(
                    posixpath.normpath(posixpath.join(posixpath.dirname(path), content.decode()))
                )
            tree[tag, path] = content
    return tree


def source_url(tag, path):
    return f"/linux/{tag}/source/{quote(path)}"


def test_links(pages):
    for url, page in pages.items():
        if not is_html(page):
            continue
        for link in links(url, page.text):
            expected = (404,) if link in LATE_IDENTS else (200, 302)
            assert pages[link].status_code in expected, (url, link)


def test_files(pages, tree):
    for (tag, path), content in tree.items():
        url = source_url(tag, path)
        if isinstance(content, history.Symlink):
            assert url not in pages  # linked as their target
        elif content is not None:
            assert pages[url + "?raw"].content == content
            blocks = re.findall(r'<div class="code">(.*?)</div>', pages[url].text, re.S)
            code = "".join(blocks)
            code = html.unescape(re.sub("<.*?>", "", code))
            text = repo.decode(content.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n"))
            text = text.replace("\r", "\n")
            assert code.strip("\n") == text.strip("\n"), url

    found = {url for url, page in pages.items() if "/source/" in url and is_html(page)}
    assert found <= {source_url(tag, path) for tag, path in tree}


def test_symbols(pages):
    page = pages["/linux/v6.0/source/drivers/led.c"].text
    sidebar = page.split('<nav class="symbols"')[1].split("</nav>")[0]
    symbols = {}
    for group in sidebar.split("<h3>")[1:]:
        symbols[group.split(" <")[0]] = re.findall(r'<a href="#L(\d+)".*?>(.*?)</a>', group)
    assert symbols == {"Functions": [("7", "led_init")], "Variables": [("12", "led_match")]}

    # No sidebar without symbols
    sidebar = 'aria-label="Symbols of this file" hidden>'
    assert sidebar not in page
    assert sidebar in pages["/linux/v6.0/source/empty.c"].text


def test_raw(client):
    text = client.simulate_get("/linux/v6.0/source/drivers/led.h?text")
    download = client.simulate_get("/linux/v6.0/source/drivers/led.h?raw")
    assert text.content == download.content == b"struct led {\n\tint on;\n};\n"
    assert text.headers["content-type"] == "text/plain; charset=utf-8"
    assert "content-disposition" not in text.headers
    assert "content-disposition" in download.headers
    for page in (text, download):
        assert page.headers["content-security-policy"].startswith("sandbox")
    assert client.simulate_get("/linux/v6.0/source/none?text").status_code == 404


def test_directories(pages, tree):
    directories = [key for key, content in tree.items() if content is None]
    for tag, directory in directories + [(tag, "") for tag in history.TAGS]:
        expected = [("directory", source_url(tag, posixpath.dirname(directory)), "../")]
        if not directory:
            expected = []
        for (other_tag, path), content in tree.items():
            if other_tag != tag or posixpath.dirname(path) != directory:
                continue
            name = posixpath.basename(path)
            if isinstance(content, history.Symlink):
                target = posixpath.relpath(content, directory or ".")
                expected.append(("symlink", source_url(tag, content), f"{name} -> {target}"))
            elif content is None:
                expected.append(("directory", source_url(tag, path), name + "/"))
            else:
                expected.append(("file", source_url(tag, path), name))

        page = pages[source_url(tag, directory).rstrip("/")]
        entries = [
            (kind, re.search('href="(.*?)"', cell)[1], html.unescape(re.sub("<.*?>", "", cell)))
            for kind, cell in re.findall(r'<td class="name (\w+)">(.*?)</td>', page.text)
            if kind != "submodule"
        ]
        expected = [(kind, url.rstrip("/"), text) for kind, url, text in expected]
        assert sorted(entries) == sorted(expected), (tag, directory)
        assert f"ls -lh {directory or '.'}/<" in page.text


def test_directory_entries():
    class FakeQuery:
        def get_dir_contents(self, version, path):
            return [
                ["tree", "lib", "-", "040000"],
                ["commit", "ext", "-", "160000"],
                ["blob", "logo.PNG", "43792", "100644"],
                ["blob", "run", "1421", "100755"],
                ["blob", "to", "8", "120000"],
            ]

        def get_file_raw(self, version, path):
            return b"../a b"

    entries = web.get_directory_entries(FakeQuery(), "/p/v1/source", "v1", "/dir")
    assert entries == [
        ("directory", "drwxr-xr-x", "-", "lib", "/p/v1/source/dir/lib", None),
        ("submodule", "drwxr-xr-x", "-", "ext", None, None),
        ("image", "-rw-r--r--", "43K", "logo.PNG", "/p/v1/source/dir/logo.PNG", None),
        ("executable", "-rwxr-xr-x", "1.4K", "run", "/p/v1/source/dir/run", None),
        ("symlink", "lrwxrwxrwx", "8", "to", "/p/v1/source/a%20b", "../a b"),
    ]
    assert web.count_directory_entries(entries) == "1 directory, 1 submodule, 3 files"


def test_format_size():
    # From ls -lh
    sizes = {0: "0", 1023: "1023", 1024: "1.0K", 10137: "9.9K", 10138: "10K"}
    sizes |= {1047552: "1023K", 1047553: "1.0M", 1048577: "1.1M"}
    assert {size: web.format_size(size) for size in sizes} == sizes


def test_lines_of_identifiers(pages, tree):
    """The lines that a page links to have the identifier, or start its documentation"""
    checked = 0
    for url, page in pages.items():
        if "/ident/" not in url or page.status_code != 200:
            continue
        tag, name = url.split("/")[2], unquote(url.split("/")[-1].split("?")[0])
        for path, line in re.findall(r'href="/linux/[^/]+/source/([^"]+)#L(\d+)"', page.text):
            text = repo.decode(tree[tag, unquote(path)]).split("\n")[int(line) - 1]
            assert name.removeprefix("CONFIG_") in text or text == "/**", (url, path, line)
            checked += 1
    assert checked > 100


def test_definitions_are_sorted_by_path(pages):
    page = pages["/linux/v6.1/C/ident/shared"].text
    paths = re.findall(r'class="definition" href="/linux/v6.1/source/(.*?)#L', page)
    assert paths == ["a.c", "copy/lib.c", "lib.c"]


def test_version_menu(pages):
    for url, page in pages.items():
        if is_html(page) and url != "/linux/versions":
            _, _, version, versionless_url = url.split("/", 3)
            assert f'data-page="{versionless_url.partition("?")[0]}"' in page.text, url
            assert f'<summary class="icon-tag">{version}</summary>' in page.text, url


def test_compatible_strings_are_part_of_everything(client):
    def search(family):
        params = {"version": "v6.2", "family": family}
        return client.simulate_get("/api/ident/linux/acme,led", params=params).json

    assert search("A") == search("B")
    assert all(search("A").values())
    assert not any(search("C").values())


def test_static_files(pages):
    static = Path(web.CURRENT_DIR, "static")
    text = "".join(page.text for page in pages.values() if is_html(page))
    urls = set(re.findall(r"""["']/static/(.*?)["']""", text))
    names = {url.partition("?")[0] for url in urls}
    assert names >= {"style.css", "script.js", "matches.js", "fonts/lxr.ttf", "img/2penguins.svg"}
    for url in urls:
        name, _, query = url.partition("?")
        hash = hashlib.sha256((static / name).read_bytes()).hexdigest()[:12]
        assert query == f"h={hash}"

    # These files are not templates: their URLs would not have a checksum
    for file in [*static.glob("*.css"), *static.glob("*.js")]:
        assert "/static/" not in file.read_text(), file


def test_error_page_is_escaped(client):
    headers = {"Accept": "text/html", "Referer": 'http://a/"><script>alert(1)</script>'}
    page = client.simulate_get("/linux/v6.0/none", headers=headers)
    assert page.status_code == 400
    assert "Go back" in page.text
    assert "<script>alert" not in page.text


def test_unusual_paths(client):
    for path in ("d%C3%A9j%C3%A0.c", "with%20space.c"):
        page = client.simulate_get(f"/linux/latest/source/{path}")
        assert page.headers["location"] == f"/linux/v6.3/source/{path}"
        page = client.simulate_get(f"/linux/v6.0/source/{path}/")
        assert page.headers["location"] == f"/linux/v6.0/source/{path}"
    assert client.simulate_get("/linux/v6.0/source/a%00b").status_code == 400
    assert client.simulate_get("/linux/v6.0/source/%FF").status_code == 404


def test_threads(client, pages):
    urls = [url for url, page in pages.items() if is_html(page)][:200]
    with ThreadPoolExecutor(4) as pool:
        results = pool.map(client.simulate_get, urls)
        assert all(page.text == pages[url].text for url, page in zip(urls, results, strict=True))
