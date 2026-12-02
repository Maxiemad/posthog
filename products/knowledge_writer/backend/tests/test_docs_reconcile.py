from __future__ import annotations

import re
import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from unittest.mock import patch

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.facade.contracts import AdapterVerdict, DocsRequest, IntakeOutcome, IntakeStatus
from products.knowledge_writer.backend.logic import docs_reconcile
from products.knowledge_writer.backend.logic.docs_reconcile import (
    ClaimCheck,
    ClaimChecks,
    reconcile_docs,
    start_reconcile_runs,
)
from products.knowledge_writer.backend.logic.facts_store import read_available_facts
from products.knowledge_writer.backend.logic.grounding import MAX_GROUNDING_SOURCE_CHARACTERS
from products.knowledge_writer.backend.logic.records import SourceChange, source_change_of
from products.knowledge_writer.backend.tests.test_facts_store import (
    LIMITS_FILE,
    OBSERVABILITY_PAGE,
    SOURCE_REPOSITORY,
    WRITER,
    FakeGitHub,
    FakeResponse,
    sample_register_files,
)

DOCSMAP_FILE = "facts/ai-observability/docsmap.json"
API_FACTS_FILE = "facts/ai-observability/facts/api.jsonl"
SOURCE_HEAD = "d" * 40
LIMIT_CLAIM_ID = "CLM-ai-obs-003"
CURRENT_LIMIT = "pub const AI_MAX_BYTES: usize = 12_000_000;"
VALIDATION_SENTENCE = "PostHog validates `$ai_generation` event properties before ingestion."
OUTDATED_SENTENCE = "AI events support payloads up to 5 MB by default."


class ReconcileGitHub(FakeGitHub):
    def __init__(self, files: dict[str, str]) -> None:
        super().__init__(files)
        self.source_files = {
            LIMITS_FILE: f"{CURRENT_LIMIT}\n",
            OBSERVABILITY_PAGE: f"## Events and limits\n\n{OUTDATED_SENTENCE}\n\n{VALIDATION_SENTENCE}\n",
        }

    def _gh_graphql(self, query: str, variables: dict[str, Any], *, endpoint: str) -> dict[str, Any]:
        return {"repository": {"defaultBranchRef": {"target": {"oid": SOURCE_HEAD}}}}

    def api_request(self, method: str, path: str, **kwargs: Any) -> FakeResponse:
        prefix = f"/repos/{SOURCE_REPOSITORY}/contents/"
        if not path.startswith(prefix):
            return super().api_request(method, path, **kwargs)
        assert kwargs["params"] == {"ref": SOURCE_HEAD}
        text = self.source_files.get(path.removeprefix(prefix))
        return FakeResponse(404) if text is None else FakeResponse(200, text=text)


@pytest.fixture
def github(tmp_path: Path) -> ReconcileGitHub:
    return ReconcileGitHub(sample_register_files(tmp_path))


@pytest.fixture(autouse=True)
def empty_cache() -> Iterator[None]:
    with patch.object(docs_reconcile, "cache", FakeCache()):
        yield


class FakeCache(dict[str, object]):
    def set(self, key: str, value: object, timeout: float) -> None:
        self[key] = value

    def delete(self, key: str) -> None:
        self.pop(key, None)


def set_claim(github: FakeGitHub, claim_id: str, **piece_fields: Any) -> None:
    files = github.files_by_commit[github.head]
    docsmap = json.loads(files[DOCSMAP_FILE])
    for piece in docsmap["pages"][OBSERVABILITY_PAGE]["pieces"]:
        if piece["claimId"] == claim_id:
            piece.update(piece_fields)
    files[DOCSMAP_FILE] = json.dumps(docsmap)


def reconciled(
    github: FakeGitHub,
    *,
    quote: str | None = CURRENT_LIMIT,
    answers_every_claim: bool = True,
    status: IntakeStatus = "started",
    has_budget: bool = True,
) -> tuple[list[DocsRequest], int]:
    submitted: list[DocsRequest] = []

    def submit(verdict: AdapterVerdict, *, team_id: int) -> IntakeOutcome:
        assert verdict.request is not None
        submitted.append(verdict.request)
        return IntakeOutcome(status=status)

    def judge(client: object, output_format: object, *, content: str, **kwargs: Any) -> ClaimChecks:
        claim_ids = re.findall(r"^(CLM-[\w-]+): ", content, re.MULTILINE) if answers_every_claim else []
        return ClaimChecks(claims=[ClaimCheck(claim_id=listed, contradicting_quote=quote) for listed in claim_ids])

    reader = cast(GitHubIntegration, github)
    with (
        patch.object(docs_reconcile, "facts_github", return_value=reader),
        patch.object(docs_reconcile, "docs_github", return_value=reader),
        patch.object(docs_reconcile, "source_repository_github", return_value=reader),
        patch.object(docs_reconcile, "submit", submit),
        patch.object(docs_reconcile, "has_reconcile_budget", return_value=has_budget),
        patch.object(docs_reconcile, "build_anthropic_client"),
        patch.object(docs_reconcile, "parse_structured_output", side_effect=judge) as judged,
    ):
        started_count = start_reconcile_runs(WRITER, "octocat", limit=2)
    assert started_count == (len(submitted) if status == "started" else 0)
    return submitted, judged.call_count


@pytest.mark.parametrize("state", ["contradicted", "stale"])
def test_a_claim_the_current_code_contradicts_starts_one_run_on_its_products_facts(
    github: ReconcileGitHub, state: str
) -> None:
    set_claim(github, LIMIT_CLAIM_ID, state=state)

    (request,), _ = reconciled(github)

    assert request.suggested_page_urls == ("https://posthog.com/docs/ai-engineering/observability",)
    assert OUTDATED_SENTENCE in request.evidence and CURRENT_LIMIT in request.evidence
    source = source_change_of(request)
    assert source == SourceChange(
        repository=SOURCE_REPOSITORY,
        commit_sha=SOURCE_HEAD,
        author_login="octocat",
        paths=(LIMITS_FILE,),
        product="ai-observability",
    )
    reader = cast(GitHubIntegration, github)
    facts = read_available_facts(WRITER, replace(source, paths=("outside/the/product.py",)), reader, reader)
    assert facts is not None and facts.product_slug == "ai-observability"
    assert reconciled(github) == ([], 0)


@pytest.mark.parametrize("skipped", ["fresh", "flagged fact", "sentence gone", "file gone", "file too large"])
def test_a_claim_that_cannot_be_checked_starts_nothing(github: ReconcileGitHub, skipped: str) -> None:
    set_claim(github, LIMIT_CLAIM_ID, state="fresh" if skipped == "fresh" else "contradicted")
    files = github.files_by_commit[github.head]
    if skipped == "flagged fact":
        files[API_FACTS_FILE] = files[API_FACTS_FILE].replace('"flag": null', '"flag": "ai-limits"')
    if skipped == "sentence gone":
        github.source_files[OBSERVABILITY_PAGE] = "AI events support payloads up to 12 MB by default."
    if skipped == "file gone":
        del github.source_files[LIMITS_FILE]
    if skipped == "file too large":
        github.source_files[LIMITS_FILE] += " " * MAX_GROUNDING_SOURCE_CHARACTERS

    assert reconciled(github) == ([], 0)


@pytest.mark.parametrize("answers_every_claim", [False, True])
def test_a_judged_page_is_not_judged_again_while_held(github: ReconcileGitHub, answers_every_claim: bool) -> None:
    set_claim(github, LIMIT_CLAIM_ID, state="stale")
    quote = "pub const AI_MAX_BYTES: usize = 99;"

    assert reconciled(github, quote=quote, answers_every_claim=answers_every_claim) == ([], 1)
    assert reconciled(github) == ([], 0)


@pytest.mark.parametrize("blocked_by", ["capped", "no budget"])
def test_a_page_whose_run_could_not_start_is_tried_again(github: ReconcileGitHub, blocked_by: str) -> None:
    set_claim(github, LIMIT_CLAIM_ID, state="contradicted")

    if blocked_by == "capped":
        reconciled(github, status="capped")
    if blocked_by == "no budget":
        assert reconciled(github, has_budget=False) == ([], 1)

    assert len(reconciled(github)[0]) == 1


@pytest.mark.parametrize(
    ("reviewer", "is_flag_on", "open_pull_requests", "in_flight", "starts"),
    [
        ("octocat", True, [object()] * 2, 2, True),
        ("octocat", True, [object()] * 2, 3, False),
        ("octocat", True, None, 0, False),
        ("octocat", False, [], 0, False),
        ("", True, [], 0, False),
    ],
)
def test_reconcile_runs_only_with_a_reviewer_the_flag_and_free_slots(
    monkeypatch: pytest.MonkeyPatch,
    reviewer: str,
    is_flag_on: bool,
    open_pull_requests: list[object] | None,
    in_flight: int,
    starts: bool,
) -> None:
    monkeypatch.setenv("KNOWLEDGE_WRITER_RECONCILE_REVIEWER", reviewer)
    with (
        patch.object(docs_reconcile, "writer_settings", return_value=WRITER),
        patch.object(docs_reconcile, "Team"),
        patch.object(docs_reconcile, "is_derived_knowledge_enabled", return_value=is_flag_on),
        patch.object(docs_reconcile, "open_writer_pull_requests", return_value=open_pull_requests),
        patch.object(docs_reconcile, "in_flight_writer_run_count", return_value=in_flight),
        patch.object(docs_reconcile, "start_reconcile_runs", return_value=0) as started,
    ):
        reconcile_docs()

    assert started.called == starts


def test_files_that_do_not_fit_together_are_judged_apart(github: ReconcileGitHub) -> None:
    set_claim(github, LIMIT_CLAIM_ID, state="contradicted")
    set_claim(github, "CLM-ai-obs-014", state="contradicted")
    github.source_files["rust/capture/src/ai.rs"] = "x" * (MAX_GROUNDING_SOURCE_CHARACTERS - 100)

    assert reconciled(github, quote=None) == ([], 2)
