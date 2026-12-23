# Tests of elixir/results.py
#
# This file is part of Elixir, a source code cross-referencer.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import html
import re

import pytest
from falcon import testing

from elixir import results
from elixir.query import SymbolInstance
from elixir.web import get_application


def test_split_code():
    def split(code, ident, path="a.c"):
        return results.split_code(code, ident, path)

    assert split("\tfoo(foobar, a->foo);", "foo") == [
        ("foo", True),
        ("(foobar, a->", False),
        ("foo", True),
        (");", False),
    ]
    assert split("config FOO", "CONFIG_FOO", "Kconfig") == [("config ", False), ("FOO", True)]
    assert split('"acme,led";', "acme,led") == [('"', False), ("acme,led", True), ('";', False)]
    assert split("other", "foo") == [("other", False)]
    assert split("", "foo") == []

    parts = split("a" * 1000 + " foo " + "b" * 1000, "foo")
    assert [text for text, is_ident in parts if is_ident] == ["foo"]
    assert parts[0][0].startswith("…a") and parts[-1][0].endswith("b…")
    assert sum(len(text) for text, _ in parts) == results.MAX_CODE_LENGTH + 2


def test_definitions():
    symbols = [SymbolInstance(f"{i}.c", [i], "member") for i in range(12)]
    symbols.append(SymbolInstance("a.c", [3], "function"))
    # Never leaves out only one
    for per_type, offset, members, rest in (
        (10, 0, 10, 2),
        (11, 0, 12, 0),
        (5, 5, 5, 2),
        (5, 10, 2, 0),
    ):
        shown = results.get_definitions(symbols, per_type, offset)
        assert [(type, len(lines), len(more)) for type, _, lines, more in shown] == [
            ("member", members, rest),
            ("function", 0 if offset else 1, 0),
        ]


def test_titles():
    assert results.get_title("function", 1) == "Function definition"
    assert results.get_title("macro", 2) == "Macro definitions"
    documentation = [
        SymbolInstance("Documentation/devicetree/bindings/a.yaml", [1]),
        SymbolInstance("a.c", [2]),
    ]
    symbols = results.add_documentation([SymbolInstance("b.c", [3], "macro")], documentation)
    titles = [results.get_title(symbol.type, 2) for symbol in symbols]
    assert titles == ["Documentation comments", "Macro definitions", "Devicetree bindings"]


@pytest.mark.parametrize("count, shown", [(2, 2), (3, 3), (4, 4), (5, 3), (9, 3)])
def test_split_lines(count, shown):
    lines = list(range(1, count + 1))
    assert results.split_lines(lines, 3) == (lines[:shown], lines[shown:])


def test_directories():
    paths = ["Makefile", "arch/arm/a.c", "arch/arm/mm/b.c", "arch/x.c", "arch-old/c.c", "b/d.c"]
    files = [SymbolInstance(path, [1]) for path in paths]
    assert results.get_directories(files) == [
        ("arch", "arch", 3, [("arch/arm", "arm", 2, [])]),
        ("arch-old", "arch-old", 1, []),
        ("b", "b", 1, []),
    ]


@pytest.mark.parametrize(
    "family, directory, command",
    [
        ("A", "", "git grep -n foo"),
        ("A", "a b", "git grep -n foo -- 'a b/'"),
        ("C", "", "git grep -n foo -- '*.[chS]'"),
        ("D", "arch/arm", "git grep -n foo -- 'arch/arm/*.dts' 'arch/arm/*.dtsi'"),
    ],
)
def test_command(family, directory, command):
    assert results.get_command("foo", family, directory) == command


@pytest.fixture(scope="module")
def client(history_dir):
    return testing.TestClient(get_application(str(history_dir.parent)))


def get_files(page):
    """path -> lines"""
    text = page.text.split('<div class="files">')[1]
    return {
        html.unescape(re.sub("<.*?>", "", section.split("</h3>")[0])): [
            (int(n), html.unescape(re.sub("<.*?>", "", code)))
            for n, code in re.findall(r"<span>(\d+)</span><code>(.*?)</code>", section)
        ]
        for section in text.split("<h3>")[1:]
    }


def get_definitions(page):
    """title -> [(path:line, code)]"""
    text = page.text.split('<div class="definitions"')[1].split('<div class="references"')[0]
    return {
        re.sub("<.*?>", "", section.split("</h2>")[0]): [
            tuple(html.unescape(re.sub("<.*?>", "", part)) for part in definition)
            for definition in re.findall(
                r'class="location">(.*?)</span>\s*<code>(.*?)</code>', section
            )
        ]
        for section in re.split("<h2.*?>", text)[1:]
    }


def get_current(page):
    """The links of the sidebar that are selected"""
    links = re.findall(r'<a href="([^"]*)"[^>]*aria-current="true">([^<]*) <span>', page.text)
    return {name: html.unescape(url) for url, name in links}


def test_definitions_page(client):
    url = "/linux/v6.1/ident/led_init"
    expected = {
        "Prototype definition": [("include/linux/led.h:2", "int led_init(void);")],
        "Function definition": [("drivers/led.c:7", "int led_init(void)")],
        "Documentation comment": [("drivers/led.c:4", "led_init() - start the LED")],
    }
    page = client.simulate_get(url)
    assert get_definitions(page) == expected
    assert next(iter(get_definitions(page))) == "Documentation comment"
    assert get_current(page) == {"all files": url}
    # The sidebar leads to each type
    for type in ("documentation", "prototype", "function"):
        assert f'<a href="#{type}">{type} <span>1</span>' in page.text
        assert page.text.count(f'<h2 id="{type}">') == 1
    page = client.simulate_get(url + "?dir=arch")
    assert get_definitions(page) == expected
    assert get_current(page) == {"arch": url + "?dir=arch"}
    # A page with only one type, for "Show more"
    page = client.simulate_get(url + "?type=function")
    assert get_definitions(page) == {"Function definition": expected["Function definition"]}
    assert f'<a href="{url}#prototype">' in page.text
    assert get_definitions(client.simulate_get(url + "?type=none")) == expected

    page = client.simulate_get("/linux/v6.2/ident/acme,led")
    assert get_definitions(page) == {
        "Compatible string definition": [("drivers/led.c:13", '{ .compatible = "acme,led" },')],
        "Devicetree binding": [
            ("Documentation/devicetree/bindings/led.txt:2", "- compatible: acme,led")
        ],
    }


def test_more_definitions(client, monkeypatch):
    url = "/linux/v6.1/C/ident/shared"
    monkeypatch.setattr(results, "DEFINITIONS_PER_TYPE", 1)
    page = client.simulate_get(url)
    assert [path for path, _ in get_definitions(page)["Variable definitions 3"]] == ["a.c:2"]
    assert f'href="{url}?type=variable&amp;type_offset=1">Show more (2 left)' in page.text
    page = client.simulate_get(url + "?type=variable&type_offset=1")
    paths = [path for path, _ in get_definitions(page)["Variable definitions 3"]]
    assert paths == ["copy/lib.c:2", "lib.c:2"]
    assert "Show more" not in page.text


def test_references_page(client, monkeypatch):
    url = "/linux/v6.1/ident/led_count"
    expected = {
        "a.c": [(3, "int a = led_count + removed_later() + late_name;")],
        "drivers/led.c": [(9, "return LED_MAX + led_count;")],
    }
    assert get_files(client.simulate_get(url)) == expected

    page = client.simulate_get(url + "?dir=drivers")
    assert get_files(page) == {"drivers/led.c": expected["drivers/led.c"]}
    assert "git grep -n led_count -- drivers/" in page.text
    assert get_files(client.simulate_get(url + "?dir=driver")) == {}

    monkeypatch.setattr(results, "FILES_PER_PAGE", 1)
    page = client.simulate_get(url)
    assert get_files(page) == {"a.c": expected["a.c"]}
    assert f'href="{url}?offset=1"' in page.text
    page = client.simulate_get(url + "?offset=1")
    assert get_files(page) == {"drivers/led.c": expected["drivers/led.c"]}
    assert "Show more" not in page.text
    for offset in ("-1", "x", ""):
        page = client.simulate_get(url, params={"offset": offset})
        assert get_files(page) == {"a.c": expected["a.c"]}


def test_limit(client):
    """Searches limited to a family have a link that removes the limit"""
    page = client.simulate_get("/linux/v6.1/C/ident/led_count")
    assert "C and assembly only" in page.text
    assert 'class="limit" href="/linux/v6.1/ident/led_count"' in page.text
    page = client.simulate_get("/linux/v6.1/ident/led_count")
    assert 'class="limit"' not in page.text


def test_escaping(client):
    """Code, paths and parameters are all shown"""
    page = client.simulate_get("/linux/v6.0/K/ident/CONFIG_LED")
    assert "<mark>LED</mark>" in page.text
    page = client.simulate_get(
        "/linux/v6.1/A/ident/led_count", params={"dir": '"><script>alert(1)</script>'}
    )
    assert "<script>alert" not in page.text
