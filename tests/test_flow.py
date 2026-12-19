"""Flow diagram data + HTML output, checked against the hand-verified fixture."""
import json
import re
import shutil
from pathlib import Path

import pytest

from codelens.cli import main
from codelens.flow import build_flow, render_html
from codelens.indexer import index_repo
from codelens.query import CodeIndex

FIXTURE = Path(__file__).parent / "fixtures" / "mini_pipeline"


@pytest.fixture(scope="module")
def ix(tmp_path_factory):
    repo = tmp_path_factory.mktemp("repo") / "mini_pipeline"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns(".codelens"))
    index_repo(repo, log=lambda m: None)
    return CodeIndex(repo / ".codelens" / "index.db")


def fid(ix, name):
    return ix.find(name)[0]["id"]


def labels(data):
    return {n["label"] for n in data["nodes"]}


def test_down_flow_contains_virtual_targets_and_edges(ix):
    d = build_flow(ix, fid(ix, "Pipeline::run"), depth=2)
    assert {"Pipeline::run", "ImageLoader::load", "Resize::apply", "Blur::apply", "Image::empty"} <= labels(d)
    by = {n["id"]: n["label"] for n in d["nodes"]}
    edges = {(by[e["from"]], by[e["to"]]): e for e in d["edges"]}
    assert edges[("Pipeline::run", "Blur::apply")]["res"] == "virtual"
    assert edges[("Pipeline::run", "Blur::apply")]["sites"][0]["line"] == 20
    assert edges[("Pipeline::run", "ImageLoader::load")]["res"] == "exact"


def test_node_facts_and_source(ix):
    d = build_flow(ix, fid(ix, "ImageLoader::load"), depth=1)
    n = next(n for n in d["nodes"] if n["label"] == "ImageLoader::load")
    assert n["throws"][0][0] == 10 and "runtime_error" in n["throws"][0][1]
    assert ["file_io"] == sorted({s[1] for s in n["signals"]})
    assert n["source"][0].startswith("Image ImageLoader::load")
    assert len(n["source"]) == n["end_line"] - n["line"] + 1
    assert n["doc_source"] == "include/image.h:19"


def test_up_flow_and_test_labels(ix):
    d = build_flow(ix, fid(ix, "ImageLoader::load"), depth=3, up=True)
    assert d["mode"] == "up"
    assert {"Pipeline::run", "run_default", "main", "FrameCache::get", "warm",
            "TEST_F(LoaderTest, LoadsFixture)"} <= labels(d)
    # edges stay caller -> callee in both modes
    by = {n["id"]: n["label"] for n in d["nodes"]}
    assert ("main", "run_default") in {(by[e["from"]], by[e["to"]]) for e in d["edges"]}


def test_embed_depth_and_beyond(ix):
    d = build_flow(ix, fid(ix, "main"), depth=1, extra_levels=0)
    assert labels(d) == {"main", "run_default"}
    rd = next(n for n in d["nodes"] if n["label"] == "run_default")
    assert rd["beyond"] == 3  # Pipeline::add, Pipeline::run, Image::empty not embedded


def test_max_nodes_cap(ix):
    d = build_flow(ix, fid(ix, "main"), depth=3, max_nodes=3)
    assert len(d["nodes"]) == 3 and d["capped"]


def test_html_is_self_contained_and_escaped(ix):
    html = render_html(build_flow(ix, fid(ix, "main")))
    assert "__DATA__" not in html and "__TITLE__" not in html
    assert not re.search(r"<script[^>]+src=|<link[^>]+href=|https?://(?!www\.w3\.org)", html)
    payload = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S).group(1)
    assert "<" not in payload  # source code like `a < b` or `</script>` cannot break out
    assert json.loads(payload)["root"] == fid(ix, "main")


def test_cli_writes_file(ix, tmp_path, capsys):
    out = tmp_path / "f.html"
    assert main(["flow", "Pipeline::run", "--db", str(ix.db_path), "-o", str(out)]) == 0
    assert out.exists() and "wrote" in capsys.readouterr().out
