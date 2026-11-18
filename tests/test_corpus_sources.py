"""Manifest validation and public source parsing without network or model access."""

from pathlib import Path

import pytest
import yaml

from api_debugger.corpus_sources import CorpusError, load_corpus, markdown_sections

pytestmark = pytest.mark.offline
MANIFEST = Path("knowledge/manifest.yaml")


@pytest.mark.parametrize("case", ["duplicate", "traversal", "unknown_field", "symlink", "malformed_openapi"])
def test_rejects_unapproved_corpus_sources(tmp_path, case):
    manifest = yaml.safe_load(MANIFEST.read_text())
    entry = manifest["documents"][0]
    manifest["documents"] = [entry]
    if case == "duplicate":
        manifest["documents"].append(entry.copy())
    elif case == "traversal":
        entry["path"] = "../private.md"
    elif case == "unknown_field":
        entry["operator_notes"] = "excluded"
    elif case == "symlink":
        (tmp_path / "private.md").write_text("# Unapproved source\n\nThis must stay outside the corpus.")
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / entry["path"]).symlink_to(tmp_path / "private.md")
    else:
        entry = dict(manifest["documents"][0], format="openapi", path="broken.yaml")
        manifest["documents"] = [entry]
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        (corpus / entry["path"]).write_text("openapi: 3.1.0\npaths: {/v1: {get: false}}")

    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(manifest))
    expected = "invalid_corpus_source" if case in ("symlink", "malformed_openapi") else "invalid_corpus_manifest"
    with pytest.raises(CorpusError, match=expected):
        load_corpus(path)


def test_markdown_preserves_fenced_examples_and_distinct_anchors():
    sections = list(markdown_sections(
        "# API\n\n## Query\n\n```text\n# sample\nGET /v1/customers?cursor=abc\n```\n\n"
        "Query\n-----\n\nRequest data.customers.\n"
    ))
    assert [section.anchor for section in sections] == ["#query", "#query-1"]
    assert sections[0].title == "API / Query"
    assert sections[0].body == "```text\n# sample\nGET /v1/customers?cursor=abc\n```"
    assert sections[1].body == "Request data.customers."
