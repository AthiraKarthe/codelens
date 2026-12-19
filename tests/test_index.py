"""Ground-truth tests on tests/fixtures/mini_pipeline.

Every expectation here was checked by hand against the fixture source. When you add
a fixture case for a new C++ pattern, add its expected facts here first.
"""
import shutil
from pathlib import Path

import pytest

from codelens.indexer import index_repo
from codelens.parser_cpp import normalize_type
from codelens.query import CodeIndex

FIXTURE = Path(__file__).parent / "fixtures" / "mini_pipeline"


@pytest.fixture(scope="module")
def ix(tmp_path_factory):
    repo = tmp_path_factory.mktemp("repo") / "mini_pipeline"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns(".codelens"))
    index_repo(repo)
    return CodeIndex(repo / ".codelens" / "index.db")


def one(ix, name):
    hits = ix.find(name)
    assert len(hits) == 1, hits
    return hits[0]


def edges(ix, name):
    """{call text: (resolution, sorted target qnames)}"""
    out = {}
    for c in ix.callees(one(ix, name)["id"]):
        out[c["text"]] = (c["resolution"], sorted(t["qname"] for t in c["targets"]))
    return out


def test_functions_found(ix):
    names = {f["qname"] for f in ix.search("", limit=100)}
    assert names == {
        "cvlite::Image::empty", "cvlite::ImageLoader::load", "cvlite::ImageLoader::validate",
        "cvlite::Stage::~Stage", "cvlite::Resize::Resize", "cvlite::Blur::Blur", "cvlite::clamp",
        "cvlite::(anonymous)::sample", "cvlite::Resize::apply", "cvlite::Blur::apply",
        "cvlite::Pipeline::add", "cvlite::Pipeline::run", "run_default", "main",
        "cvlite::FrameCache::get", "cvlite::warm", "cvlite::LoaderTest::LoadFixture",
        "cvlite::LoaderTest::TEST_F(LoaderTest, LoadsFixture)",
        "cvlite::TEST(StagesTest, BlurRejectsZeroKernel)",
    }


def test_out_of_line_definition_gets_header_doc(ix):
    c = ix.card(one(ix, "ImageLoader::load")["id"])
    assert c["file"] == "src/image.cpp" and c["line"] == 7
    assert c["doc"].startswith("Read a raw grayscale image")
    assert c["doc_source"] == "include/image.h:19"
    assert [d["file"] for d in c["declarations"]] == ["include/image.h"]


def test_typed_local_receiver_is_exact(ix):
    e = edges(ix, "Pipeline::run")
    assert e["loader.load"] == ("exact", ["cvlite::ImageLoader::load"])
    assert e["img.empty"] == ("exact", ["cvlite::Image::empty"])


def test_virtual_dispatch_through_range_for_element_type(ix):
    # for (auto& s : stages_) where stages_ is std::vector<std::unique_ptr<Stage>>
    e = edges(ix, "Pipeline::run")
    assert e["s->apply"] == ("virtual", ["cvlite::Blur::apply", "cvlite::Resize::apply"])


def test_implicit_this_call(ix):
    assert edges(ix, "ImageLoader::load")["validate"] == ("exact", ["cvlite::ImageLoader::validate"])


def test_field_chain_into_std_is_external(ix):
    e = edges(ix, "ImageLoader::load")
    assert e["img.pixels.resize"][0] == "external"
    assert e["f.read"][0] == "external"


def test_anonymous_namespace_and_template(ix):
    assert edges(ix, "Resize::apply")["sample"] == ("exact", ["cvlite::(anonymous)::sample"])
    assert edges(ix, "sample")["clamp"] == ("exact", ["cvlite::clamp"])


def test_lambda_is_local_and_its_return_not_counted(ix):
    assert edges(ix, "Blur::apply")["avg"] == ("local", [])
    c = ix.card(one(ix, "Blur::apply")["id"])
    assert c["returns_at"] == [41]


def test_qualified_type_receiver(ix):
    e = edges(ix, "run_default")
    assert e["p.run"] == ("exact", ["cvlite::Pipeline::run"])
    assert e["p.add"] == ("exact", ["cvlite::Pipeline::add"])


def test_throws_and_signals(ix):
    c = ix.card(one(ix, "ImageLoader::load")["id"])
    assert [(t["line"], t["text"]) for t in c["throws"]] == [(10, 'std::runtime_error("cannot open " + path)')]
    assert [(s["category"], s["evidence"]) for s in c["signals"]] == [("file_io", "std::ifstream")]
    run = ix.card(one(ix, "Pipeline::run")["id"])
    assert ("locking", "std::lock_guard") in [(s["category"], s["evidence"]) for s in run["signals"]]


def test_reachable_effects_from_main(ix):
    e = ix.reachable_effects(one(ix, "main")["id"])
    throws = {t["text"]: t["path"] for t in e["throws"]}
    assert throws['std::runtime_error("cannot open " + path)'] == [
        "main", "run_default", "cvlite::Pipeline::run", "cvlite::ImageLoader::load"]
    # Blur::apply's invalid_argument is reachable through virtual dispatch
    assert 'std::invalid_argument("kernel must be positive")' in throws
    assert {s["category"] for s in e["signals"]} == {"env", "file_io", "locking", "stdio"}


def test_callers_and_path(ix):
    callers = ix.callers(one(ix, "Blur::apply")["id"])
    assert [(c["caller"]["qname"], c["line"], c["resolution"]) for c in callers] == [
        ("cvlite::Pipeline::run", 20, "virtual"),
        ("cvlite::TEST(StagesTest, BlurRejectsZeroKernel)", 19, "exact")]
    hops = ix.path(one(ix, "main")["id"], one(ix, "ImageLoader::validate")["id"])
    assert [h["function"]["qname"] for h in hops] == [
        "main", "run_default", "cvlite::Pipeline::run", "cvlite::ImageLoader::load",
        "cvlite::ImageLoader::validate"]


def test_file_line_lookup(ix):
    assert ix.at("src/stages.cpp", 33)["qname"] == "cvlite::Blur::apply"     # inside the lambda
    assert ix.at("/build/agent/repo/src/image.cpp", 10)["qname"] == "cvlite::ImageLoader::load"
    assert ix.at("src/image.cpp", 21) is None


def test_incremental_reindex(tmp_path):
    repo = tmp_path / "r"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns(".codelens"))
    first = index_repo(repo)
    again = index_repo(repo)
    assert first.files_parsed == 8 and again.files_parsed == 0 and again.files_unchanged == 8
    f = repo / "src" / "image.cpp"
    f.write_text(f.read_text().replace("return img.width > 0", "return img.width > 1"))
    third = index_repo(repo)
    assert third.files_parsed == 1
    assert third.resolution == first.resolution


def test_export_macro_class_still_parsed(ix):
    # `class CVLITE_EXPORT ImageLoader {` must not turn into a function named ImageLoader
    c = ix.card(one(ix, "ImageLoader::load")["id"])
    assert c["class"]["qname"] == "cvlite::ImageLoader" and c["class"]["line"] == 16


def test_default_args_from_declaration(ix):
    # get(int, bool = false) declared in the header, defined without the default, called with 1 arg
    assert edges(ix, "warm")["cache.get"] == ("exact", ["cvlite::FrameCache::get"])
    assert edges(ix, "FrameCache::get")["loader_.load"] == ("exact", ["cvlite::ImageLoader::load"])


def test_gtest_bodies_run_in_fixture_scope(ix):
    e = edges(ix, "TEST_F(LoaderTest, LoadsFixture)")
    assert e["LoadFixture"] == ("exact", ["cvlite::LoaderTest::LoadFixture"])
    e = edges(ix, "TEST(StagesTest, BlurRejectsZeroKernel)")
    assert e["b.apply"] == ("exact", ["cvlite::Blur::apply"])
    callers = {c["caller"]["qname"] for c in ix.callers(one(ix, "ImageLoader::load")["id"])}
    assert callers == {"cvlite::Pipeline::run", "cvlite::FrameCache::get", "cvlite::LoaderTest::LoadFixture"}


@pytest.mark.parametrize("raw,expected", [
    ("const std::unique_ptr<cvlite::Stage>&", "cvlite::Stage"),
    ("std::lock_guard<std::mutex>", "std::lock_guard"),
    ("const Image&", "Image"),
    ("::ns::Foo<int>*", "ns::Foo"),
])
def test_normalize_type(raw, expected):
    assert normalize_type(raw) == expected
