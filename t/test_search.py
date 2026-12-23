# Tests of elixir/search.py
#
# This file is part of Elixir, a source code cross-referencer.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import os
import re
import subprocess

import pytest
from falcon import testing

from elixir import data
from elixir.query import Query
from elixir.search import _find_best, search
from elixir.web import get_application

OLD, NEW = 0, 1  # versions

# name -> (types, number of references, versions)
IDENTS = {
    "clk_prepare": (["function"], 900, [OLD, NEW]),
    "clk_prepare_enable": (["function"], 5000, [OLD, NEW]),
    "clk_pre_rate_change": (["member"], 6000, [OLD, NEW]),
    "clk_prepare_old": (["function"], 90000, [OLD]),
    "devm_clk_prepare": (["function"], 40, [NEW]),
    "clk": (["struct", "member"], 20000, [NEW]),
    "smp_processor_id": (["macro"], 3000, [NEW]),
    "CONFIG_SMP": (["config"], 1500, [NEW]),
    "smp": (["member"], 4, [NEW]),
    "CONFIG_SLUB": (["config"], 40, [NEW]),
    "slub_debug": (["variable"], 10, [NEW]),
    "file_operations": (["struct"], 9000, [NEW]),
    "ARM_smccc_Smc": (["macro"], 1, [NEW]),
    "arm,gic-v3": (["compatible"], 0, [NEW]),
    "sched": (["member"], 0, [NEW]),
    "config_item": (["struct"], 100, [NEW]),
    "a_b": (["function"], 1, [NEW]),
    "axb": (["function"], 1, [NEW]),
}
PATHS = [
    "Makefile",
    "arch/arm64/configs/defconfig",
    "drivers/clk/clk-composite.c",
    "drivers/clk/clk-conf.c",
    "drivers/clk/clk.c",
    "drivers/clk/imx/clk-composite-8m.c",
    "drivers/i2c/i2c-core-base.c",
    "drivers/i2c/i2c-core.h",
    "drivers/i2c/busses/i2c-coreish.c",
    "fs/ext4/fsync.c",
    "include/linux/fs.h",
    "kernel/sched/core.c",
    "kernel/sched/fair.c",
    "mm/slub.c",
    "samples/a+b (c).c",
    "tools/include/fs.h",
]


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    root = tmp_path_factory.mktemp("search")
    (root / "linux" / "data").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", root / "linux" / "repo"], check=True)
    db = root / "linux" / "data" / "data.duckdb"
    conn = data.connect_rw(db)
    conn.execute("INSERT INTO versions (versionid, tag) VALUES (0, 'v6.0'), (1, 'v6.1')")
    # The files of both versions, then a file per version that defines all of its names
    blobs = [*PATHS, "old.c", "new.c"]
    for blobid, path in enumerate(blobs):
        conn.execute("INSERT INTO blobs VALUES (?, ?)", [blobid, str(blobid).encode()])
        for version in (OLD, NEW):
            if path != ("new.c", "old.c")[version]:
                row = [version, blobid, path]
                conn.execute("INSERT INTO version_objects_stage VALUES (?, ?, ?)", row)
    for identid, (name, (types, nrefs, versions)) in enumerate(IDENTS.items()):
        conn.execute("INSERT INTO idents (identid, name) VALUES (?, ?)", [identid, name])
        for version in versions:
            for type in types:
                row = [identid, blobs.index(("old.c", "new.c")[version]), type]
                conn.execute("INSERT INTO defs_stage VALUES (?, ?, 1, ?, 'C')", row)
        if nrefs:
            row = [identid, blobs.index("Makefile"), list(range(nrefs))]
            conn.execute("INSERT INTO refs_stage VALUES (?, ?, ?, 'C')", row)
    conn.close()
    data.compact(db, f"{db}.new")
    os.replace(f"{db}.new", db)
    return root


@pytest.fixture(scope="module")
def client(root):
    return testing.TestClient(get_application(str(root)))


@pytest.fixture(scope="module")
def names(root):
    query = Query(str(root / "linux"))
    yield lambda text, version="v6.1": [s.name for s in search(query, version, text)]
    query.close()


@pytest.mark.parametrize(
    "text, expected",
    [
        # Names that are used a lot first, struct members after functions
        ("clk_pre", ["clk_prepare_enable", "clk_prepare", "clk_pre_rate_change"]),
        # A dash or an extension is for files, short paths first
        ("clk-co", ["drivers/clk/clk-conf.c", "drivers/clk/clk-composite.c"]),
        ("clk.c", ["drivers/clk/clk.c"]),
        ("fs.h", ["include/linux/fs.h", "tools/include/fs.h"]),
        ("i2c/core", ["drivers/i2c/i2c-core.h", "drivers/i2c/i2c-core-base.c"]),
        ("drivers/clk/clk.c", ["drivers/clk/clk.c"]),
        ("/drivers/i2c/", ["drivers/i2c/"]),
        # Exact names first, whatever they are
        ("clk", ["clk"]),
        ("smp", ["smp", "CONFIG_SMP"]),
        ("sched", ["sched", "kernel/sched/"]),
        ("slub", ["CONFIG_SLUB", "mm/slub.c", "slub_debug"]),
        # With other words between
        ("clk_enable", ["clk_prepare_enable"]),
        ("clk_change", ["clk_pre_rate_change"]),
        ("cl_prep_en", ["clk_prepare_enable"]),
        ("enable_clk", []),
        # In another case, or elsewhere in the name
        ("CLK_PREPARE", ["clk_prepare"]),
        ("arm_smccc", ["ARM_smccc_Smc"]),
        ("operations", ["file_operations"]),
        ("config", ["config_item", "CONFIG_SMP", "CONFIG_SLUB"]),
        # As in code
        ("struct file_operations", ["file_operations"]),
        ("struct file_operations *", ["file_operations"]),
        ("clk_prepare(", ["clk_prepare", "clk_prepare_enable"]),
        ("clk_prepare(clk);", ["clk_prepare", "clk_prepare_enable"]),
        ("&slub_debug,", ["slub_debug"]),
        # Only names of that type, without files
        ("struct clk", ["clk"]),
        ("struct config", ["config_item"]),
        ("clk(", ["clk_prepare_enable", "clk_prepare", "devm_clk_prepare"]),
        ("smp(", ["smp_processor_id"]),
        # Nothing of that type, but it is used
        ("enum clk", ["clk"]),
        ("enum slub", []),
        ("struct", []),
        # In parts
        ("mmslub", ["mm/slub.c"]),
        ("schedfair", ["kernel/sched/fair.c"]),
        ("arm64defconfig", ["arch/arm64/configs/defconfig"]),
        ("drvclk", ["drivers/clk/clk.c", "drivers/clk/"]),
        ("arm,gic", ["arm,gic-v3"]),
        # Characters that are special in patterns
        ("a_b", ["a_b"]),
        ("a+b (c)", ["samples/a+b (c).c"]),
        ("%", []),
        (".*", []),
        ("clk_prepaer", []),
        ("", []),
        ("///", []),
    ],
)
def test_ranking(names, text, expected):
    assert names(text)[: len(expected) or None] == expected


def test_only_names_of_the_version(names):
    assert "clk_prepare_old" in names("clk_prepare", "v6.0")
    assert "clk_prepare_old" not in names("clk_prepare", "v6.1")
    assert "devm_clk_prepare" in names("clk_prepare", "v6.1")
    assert "devm_clk_prepare" not in names("clk_prepare", "v6.0")
    # It is still used, but not defined
    assert names("clk_prepare_old", "v6.1") == ["clk_prepare_old"]


@pytest.mark.parametrize("batch", [1, 2, 5])
def test_batches(root, monkeypatch, batch):
    """Names are looked up until no other one can be better: the result is the same as
    with all of them"""
    query = Query(str(root / "linux"))

    def best(text, limit):
        monkeypatch.setattr("elixir.search.MAX_SUGGESTIONS", limit)
        names = query.find_names(text)
        found = _find_best(query, "v6.1", text, names)
        return sorted(found.values(), key=lambda s: (-s.score, s.name))[:limit]

    texts = ("c", "clk", "clk_pre", "s", "sm", "f", "a", "d", "CONFIG_", "nothing")
    expected = {(text, n): best(text, 100)[:n] for text in texts for n in (1, 2, 3, 10)}
    monkeypatch.setattr("elixir.search.FIRST_BATCH", batch)
    assert {key: best(*key) for key in expected} == expected
    query.close()


def test_closest(client):
    def closest(url):
        page = client.simulate_get(url)
        assert page.status_code == 404
        assert "Nothing named" in page.text
        return re.findall(r'<a href="/linux/v6.1/(.*?)"><span class="kind', page.text)

    # Swapped, missing and different letters, also at the start
    assert closest("/linux/v6.1/search?q=clk_prepaer")[0] == "ident/clk_prepare"
    assert closest("/linux/v6.1/search?q=file_opertions") == ["ident/file_operations"]
    assert closest("/linux/v6.1/ident/klk_prepare_enable") == ["ident/clk_prepare_enable"]
    assert closest("/linux/v6.1/search?q=smp_procesor_id") == ["ident/smp_processor_id"]
    assert closest("/linux/v6.1/search?q=struct+file_opertions") == ["ident/file_operations"]
    assert closest("/linux/v6.1/search?q=nothing_like_this") == []
    assert closest("/linux/v6.1/search?q=%3Cb%3E") == []

    # Files that moved, those in similar directories first
    assert closest("/linux/v6.1/source/mm/core/slub.c") == ["source/mm/slub.c"]
    assert closest("/linux/v6.1/source/include/uapi/linux/fs.h") == [
        "source/include/linux/fs.h",
        "source/tools/include/fs.h",
    ]
    assert closest("/linux/v6.1/search?q=defconfgi")[0] == "source/arch/arm64/configs/defconfig"

    # Crawlers find links to names of other versions: no slow search for those
    page = client.simulate_get("/linux/v6.0/ident/sched")
    assert page.status_code == 404
    assert "defined in another version" in page.text
    assert "Closest names" not in page.text


def test_long_text(names):
    """No time or memory that explodes"""
    for text in ("a" * 5000, "a/" * 2000, "a_" * 2000, "é" * 1000):
        assert names(text) == []


def test_suggestions(client):
    page = client.simulate_get("/acp", params={"p": "linux", "v": "v6.1", "q": "slub"})
    assert page.json == [
        {"kind": "config", "name": "CONFIG_SLUB", "url": "/linux/v6.1/ident/CONFIG_SLUB"},
        {"kind": "file", "name": "mm/slub.c", "url": "/linux/v6.1/source/mm/slub.c"},
        {"kind": "variable", "name": "slub_debug", "url": "/linux/v6.1/ident/slub_debug"},
    ]
    params = {"p": "linux", "v": "v6.1", "q": "drivers/clk/"}
    assert client.simulate_get("/acp", params=params).json[0] == {
        "kind": "directory",
        "name": "drivers/clk/",
        "url": "/linux/v6.1/source/drivers/clk",
    }
    for params in ({}, {"p": "none", "q": "a"}, {"p": "linux", "v": "v1", "q": "a"}):
        assert client.simulate_get("/acp", params=params).status_code == 404


def test_form(client):
    """The form opens the first suggestion"""

    def submit(text):
        return client.simulate_get("/linux/v6.1/search", params={"q": text})

    for text, url in {
        "clk_pre": "/linux/v6.1/ident/clk_prepare_enable",
        "CLK": "/linux/v6.1/ident/clk",
        " slub.c ": "/linux/v6.1/source/mm/slub.c",
        "arm,gic": "/linux/v6.1/ident/arm%2Cgic-v3",
        "struct clk *": "/linux/v6.1/ident/clk",
        "": "/linux/v6.1/source",
    }.items():
        assert submit(text).status_code == 302
        assert submit(text).headers["location"] == url
    assert submit("<b>none").status_code == 404
    assert "<b>" not in submit("<b>none").text
