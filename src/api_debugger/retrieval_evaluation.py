"""Compare hybrid and keyword-only retrieval with public contract labels."""

import argparse
import json
from fractions import Fraction
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from api_debugger.config import CorpusReadSettings
from api_debugger.corpus_retrieval import RESULT_LIMIT, CorpusRetriever, SearchMode

SCOPE = ("public",)
RECALL_TARGET = 0.85


class EvidenceLabel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_path: str
    section_anchor: str
    api_version: str


class QueryLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    category: Literal["exact", "paraphrase", "version_conflict", "unanswerable"]
    query: str = Field(min_length=1, max_length=512)
    api_version: Literal["v1", "v2"] | None
    expected: list[EvidenceLabel]


def evaluate(retriever: CorpusRetriever, labels: list[QueryLabel], mode: SearchMode) -> dict:
    recall = Fraction(0)
    hit_at_1 = 0
    answerable = 0
    evidence_hits = evidence_total = 0
    top1_misses = []
    recall_misses = []
    unanswerable = []
    query_results = []
    for case in labels:
        hits = retriever.search(case.query, SCOPE, case.api_version, mode=mode)
        returned = [
            EvidenceLabel(source_path=hit.source_path, section_anchor=hit.section_anchor, api_version=hit.api_version)
            for hit in hits
        ]
        expected = set(case.expected)
        query_results.append({
            "id": case.id, "category": case.category, "api_version": case.api_version,
            "query": case.query, "returned_chunk_ids": [hit.chunk_id for hit in hits],
            "evidence_hits": len(expected.intersection(returned)), "evidence_total": len(expected),
        })
        if not expected:
            unanswerable.append({
                "id": case.id, "returned": len(hits),
                "first_result": returned[0].model_dump() if returned else None,
            })
            continue
        answerable += 1
        found = expected.intersection(returned)
        evidence_hits += len(found)
        evidence_total += len(expected)
        recall += Fraction(len(found), len(expected))
        if returned and returned[0] in expected:
            hit_at_1 += 1
        else:
            top1_misses.append(case.id)
        if missing := expected - found:
            recall_misses.append({
                "id": case.id, "missing": [
                    item.model_dump() for item in sorted(
                        missing, key=lambda item: (item.source_path, item.section_anchor, item.api_version),
                    )
                ],
            })

    score = float(recall / answerable)
    return {
        "queries": query_results, "answerable": answerable, "recall_at_5": score, "meets_recall_target": score >= RECALL_TARGET,
        "answerable_with_full_recall": answerable - len(recall_misses),
        "expected_evidence_found": evidence_hits, "expected_evidence_total": evidence_total,
        "hit_at_1": hit_at_1 / answerable, "hit_at_1_count": hit_at_1,
        "recall_misses": recall_misses, "top1_misses": top1_misses,
        "unanswerable": {"count": len(unanswerable), "with_results": sum(case["returned"] > 0 for case in unanswerable),
                         "cases": unanswerable},
    }


LABELS_PATH = Path(__file__).resolve().parents[2] / "eval" / "retrieval-queries.json"


def compare_retrieval(retriever: CorpusRetriever, queries: Path = LABELS_PATH) -> dict:
    from hashlib import sha256

    raw = queries.read_bytes()
    labels = TypeAdapter(list[QueryLabel]).validate_json(raw)
    if (len(labels) < 30 or len({case.id for case in labels}) != len(labels)
            or {case.category for case in labels} != {"exact", "paraphrase", "version_conflict", "unanswerable"}
            or any((case.category == "unanswerable") == bool(case.expected) for case in labels)):
        raise ValueError("invalid retrieval labels")
    return {
        "snapshot_id": retriever.snapshot_id, "scopes": SCOPE, "limit": RESULT_LIMIT,
        "labels_sha256": sha256(raw).hexdigest(), "recall_target": RECALL_TARGET,
        "hybrid": evaluate(retriever, labels, "hybrid"),
        "keyword_only": evaluate(retriever, labels, "keyword"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=LABELS_PATH)
    args = parser.parse_args()
    try:
        report = compare_retrieval(CorpusRetriever(CorpusReadSettings.from_environment()), args.queries)
    except Exception:
        print(json.dumps({"status": "failed", "code": "retrieval_evaluation_failed"}))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0
