from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from unittest.mock import patch

from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.knowledge_writer.backend.logic.facts_store import (
    AvailableFacts,
    FactsPushRefused,
    available_facts,
    push_staged_change,
)
from products.knowledge_writer.backend.logic.pull_requests import settle_staged_facts_change
from products.knowledge_writer.backend.logic.records import (
    PRODUCT_SLUG_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    SourceChange,
    source_change_json,
)
from products.knowledge_writer.backend.logic.server_commit import DocsCommitFailed
from products.knowledge_writer.backend.settings import WriterSettings
from products.knowledge_writer.facts_cli.tests.conftest import write_sample_aio_workspace

FACTS_REPOSITORY = "PostHog/context-mill"
FACTS_BRANCH = "feat/facts"
SOURCE_REPOSITORY = "PostHog/posthog"
MERGED_SHA = "a" * 40
WRITER = WriterSettings(
    team_id=2,
    user_id=1,
    docs_repository="PostHog/posthog.com",
    source_repositories=(SOURCE_REPOSITORY,),
    docs_paths=("contents/docs",),
    facts_repository=FACTS_REPOSITORY,
    facts_branch=FACTS_BRANCH,
)
MERGED_CHANGE = SourceChange(repository=SOURCE_REPOSITORY, commit_sha=MERGED_SHA, author_login="octocat")
FLAG_STATE = "products.knowledge_writer.backend.feature_flags.team_flag_state"


class FakeResponse:
    def __init__(self, status_code: int, body: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self.body = body
        self.text = text

    def json(self) -> Any:
        return self.body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"GitHub {self.status_code}")


class FakeGitHub:
    def __init__(self, files: dict[str, str]) -> None:
        self.files_by_commit: dict[str, dict[str, str]] = {"c0" * 20: files}
        self.head = "c0" * 20
        self.source_files: dict[str, str] = {}
        self.changed_paths: list[str] = ["products/ai_observability/backend/taggers.py"]
        self.trees: dict[str, dict[str, str]] = {}
        self.parents: dict[str, str] = {}
        self.branch_moves_during_push = False
        self.branch_reads_fail = False

    def get_branch_info(self, repository: str, branch_name: str) -> dict[str, Any]:
        if self.branch_reads_fail:
            raise RuntimeError("GitHub is down")
        assert (repository, branch_name) == ("context-mill", FACTS_BRANCH)
        return {"success": True, "exists": True, "commit_sha": self.head}

    def api_request(self, method: str, path: str, **kwargs: Any) -> FakeResponse:
        if path == "/graphql":
            return self.graphql(kwargs["json_body"])
        if method == "GET" and path.startswith(f"/repos/{FACTS_REPOSITORY}/git/trees/"):
            files = self.files_by_commit[path.rsplit("/", 1)[1]]
            return FakeResponse(200, {"tree": [{"path": name, "type": "blob"} for name in files], "truncated": False})
        if method == "GET" and path == f"/repos/{SOURCE_REPOSITORY}/commits/{MERGED_SHA}":
            diff = "".join(f"diff --git a/{name} b/{name}\n+changed\n" for name in self.changed_paths)
            return FakeResponse(200, text=diff)
        if path.startswith(f"/repos/{FACTS_REPOSITORY}/git/"):
            return self.git_write(method, path.removeprefix(f"/repos/{FACTS_REPOSITORY}/git/"), kwargs.get("json_body"))
        raise AssertionError(f"unexpected {method} {path}")

    def git_write(self, method: str, path: str, body: Any) -> FakeResponse:
        if method == "GET" and path.startswith("commits/"):
            return FakeResponse(200, {"tree": {"sha": path.split("/")[1]}})
        if (method, path) == ("POST", "trees"):
            files: dict[str, Any] = {**self.files_by_commit[body["base_tree"]]}
            for entry in body["tree"]:
                files.pop(entry["path"], None)
                if "content" in entry:
                    files[entry["path"]] = entry["content"]
            self.trees[f"tree{len(self.trees)}"] = files
            return FakeResponse(201, {"sha": f"tree{len(self.trees) - 1}"})
        if (method, path) == ("POST", "commits"):
            commit_sha = f"commit{len(self.files_by_commit)}"
            self.files_by_commit[commit_sha] = self.trees[body["tree"]]
            self.parents[commit_sha] = body["parents"][0]
            return FakeResponse(201, {"sha": commit_sha})
        assert (method, path) == ("PATCH", f"refs/heads/{FACTS_BRANCH}")
        assert body["force"] is False
        if self.branch_moves_during_push or self.parents[body["sha"]] != self.head:
            return FakeResponse(422)
        self.head = body["sha"]
        return FakeResponse(200, {})

    def graphql(self, body: dict[str, Any]) -> FakeResponse:
        variables = {**body["variables"]}
        repository = f"{variables.pop('owner')}/{variables.pop('name')}"
        objects = {alias: self.git_object(repository, alias, spec) for alias, spec in variables.items()}
        return FakeResponse(200, {"data": {"repository": objects}})

    def git_object(self, repository: str, alias: str, spec: str) -> dict[str, Any] | None:
        commit, path = spec.split(":", 1)
        files = self.files_by_commit.get(commit, {}) if repository == FACTS_REPOSITORY else self.source_files
        if alias.startswith("t"):
            text = files.get(path)
            return None if text is None else {"oid": path, "byteSize": len(text), "text": text}
        prefix = f"{path}/" if path else ""
        names = sorted({name[len(prefix) :].split("/")[0] for name in files if name.startswith(prefix)})
        return {
            "entries": [
                {"name": name, "oid": name, "mode": 0o100644 if f"{prefix}{name}" in files else 0o040000}
                for name in names
            ]
        }


def sample_register_files(tmp_path: Path) -> dict[str, str]:
    facts_dir = write_sample_aio_workspace(tmp_path).facts_dir
    return {
        path.relative_to(facts_dir.parent).as_posix(): path.read_text(encoding="utf-8")
        for path in facts_dir.rglob("*")
        if path.is_file()
    }


def find_facts(
    github: FakeGitHub, *, is_flag_on: bool = True, writer: WriterSettings = WRITER
) -> AvailableFacts | None:
    reader = cast(GitHubIntegration, github)
    with patch(FLAG_STATE, return_value=is_flag_on):
        return available_facts(
            cast(Team, SimpleNamespace(id=2)), writer, MERGED_CHANGE, facts_github=lambda: reader, source_github=reader
        )


def test_a_merge_in_a_registered_product_launches_on_the_facts_branch_head(tmp_path: Path) -> None:
    github = FakeGitHub(sample_register_files(tmp_path))

    assert find_facts(github) == AvailableFacts(product_slug="ai-observability", base_sha=github.head)


def test_an_unreadable_product_file_does_not_hide_another_products_facts(tmp_path: Path) -> None:
    github = FakeGitHub(sample_register_files(tmp_path) | {"facts/products/surveys.yml": "- not a mapping"})

    assert find_facts(github) is not None


@pytest.mark.parametrize("unavailable", ["flag", "branch", "product", "register", "github", "prefix", "overlap"])
def test_a_run_without_available_facts_is_a_plain_run(tmp_path: Path, unavailable: str) -> None:
    files = sample_register_files(tmp_path)
    if unavailable == "register":
        files["facts/ai-observability/docsmap.json"] = json.dumps({"pages": [{"path": "observability.mdx"}]})
    if unavailable == "prefix":
        files["facts/ai-observability/codes.yml"] = json.dumps({"tool": "AIO"})
        files["facts/products/ai-observability.yml"] = files["facts/products/ai-observability.yml"].replace(
            "prefix: AIO", "code: AIO", 1
        )
    if unavailable == "overlap":
        files["facts/products/surveys.yml"] = files["facts/products/ai-observability.yml"].replace(
            "product: ai-observability", "product: surveys"
        )
    github = FakeGitHub(files)
    if unavailable == "product":
        github.changed_paths = ["products/surveys/backend/api.py"]
    github.branch_reads_fail = unavailable == "github"
    writer = replace(WRITER, facts_branch=None) if unavailable == "branch" else WRITER

    assert find_facts(github, is_flag_on=unavailable != "flag", writer=writer) is None


CODES_FILE = "facts/ai-observability/codes.yml"
OBSERVABILITY_PAGE = "contents/docs/ai-engineering/observability.mdx"
LIMITS_FILE = "rust/capture/src/ai_limits.rs"
NEW_QUOTE = "pub const AI_MAX_BYTES: usize = 12_000_000;"
TASK_ID = UUID("019384a0-0000-7000-8000-000000000010")


def staged_pin(quote: str = NEW_QUOTE) -> dict[str, object]:
    return {
        "repo": "posthog",
        "path": LIMITS_FILE,
        "symbol": "AI_MAX_BYTES",
        "commit": "HEAD",
        "md5": "12345678",
        "quote": quote,
    }


def staged_change(github: FakeGitHub, **staged: Any) -> bytes:
    facts = register_rows(github)
    updating = {
        "code": "AIO-API-F-0042",
        "prevState": "fresh",
        "prevSummary": facts["AIO-API-F-0042"]["summary"],
        "prevPins": facts["AIO-API-F-0042"]["pins"],
        "summary": "Caps AI events at 12 MB.",
        "pins": [staged_pin()],
        "affectedClaims": ["CLM-ai-obs-003"],
    }
    return json.dumps(
        {
            "version": 1,
            "product": "ai-observability",
            "run_id": "run-1",
            "base_sha": github.head,
            "branch_outcome": "facts_and_docs",
            "staged": {"updating": [updating], "contradicted_claims": [], **staged},
            "files": [],
        }
    ).encode("utf-8")


def proposal(code: str) -> dict[str, object]:
    return {"code": code, "surface": "api", "summary": "Rejects larger events.", "flag": None, "pins": [staged_pin()]}


def register_rows(github: FakeGitHub) -> dict[str, dict[str, Any]]:
    files = github.files_by_commit[github.head]
    rows = [json.loads(line) for path, text in files.items() if path.endswith(".jsonl") for line in text.splitlines()]
    return {row["code"]: row for row in rows}


def claim_state(github: FakeGitHub, claim_id: str) -> str:
    docsmap = json.loads(github.files_by_commit[github.head]["facts/ai-observability/docsmap.json"])
    return next(
        piece["state"] for page in docsmap["pages"].values() for piece in page["pieces"] if piece["claimId"] == claim_id
    )


def push(
    github: FakeGitHub, raw_staged: bytes, changed_pages: frozenset[str] = frozenset({OBSERVABILITY_PAGE})
) -> None:
    push_staged_change(
        cast(GitHubIntegration, github),
        WRITER,
        "ai-observability",
        raw_staged,
        MERGED_CHANGE,
        pull_request_number=202,
        changed_pages=changed_pages,
    )


def pushable_github(tmp_path: Path) -> FakeGitHub:
    github = FakeGitHub(sample_register_files(tmp_path))
    github.source_files = {LIMITS_FILE: f"{NEW_QUOTE}\n"}
    return github


def test_a_fact_change_is_committed_on_the_facts_branch_head_with_pins_at_the_source_commit(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)
    first_head = github.head

    push(github, staged_change(github, proposed=[proposal("AIO-API-F-0500")]))

    rows = register_rows(github)
    assert github.parents[github.head] == first_head
    assert rows["AIO-API-F-0042"]["summary"] == "Caps AI events at 12 MB."
    assert {rows[code]["pins"][0]["commit"] for code in ("AIO-API-F-0042", "AIO-API-F-0109")} == {MERGED_SHA}
    assert not [path for path in github.files_by_commit[github.head] if "facts-runs" in path or "change" in path]

    pushed_head = github.head
    push(github, staged_change(github, proposed=[proposal("AIO-API-F-0500")]))
    assert github.head == pushed_head


def test_a_retired_fact_leaves_no_claim_bound_to_it(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)

    push(
        github,
        staged_change(
            github,
            updating=[],
            retired=[{"code": "AIO-PY-F-0009", "prevState": "gone", "reason": "code deleted"}],
        ),
    )

    assert "AIO-PY-F-0009" not in register_rows(github)
    assert claim_state(github, "CLM-ai-obs-022") == "unbound"


@pytest.mark.parametrize(
    "refused, reason",
    [
        ("quote", "quote_not_in_pinned_file"),
        ("other repository", "pin_commit_unknown"),
        ("surface path", "invalid_surface"),
        ("moved fact", "updated_fact_moved"),
        ("moved pin", "updated_fact_moved"),
        ("moved claim", "bound_claim_moved"),
        ("unknown version", "unknown_staged_change_version"),
        ("unreadable version", "staged_change_unreadable"),
        ("renamed product", "register_unreadable"),
        ("duplicate key", "invalid_facts_schema"),
        ("unknown binding", "dangling_fact_reference"),
        ("lossy register", "register_not_lossless"),
    ],
)
def test_a_fact_change_that_fails_a_check_is_never_pushed(tmp_path: Path, refused: str, reason: str) -> None:
    github = pushable_github(tmp_path)
    raw_staged = staged_change(github)
    binding = {
        "claimId": "CLM-ai-obs-003",
        "page": OBSERVABILITY_PAGE,
        "line": 9,
        "prevCodes": ["AIO-API-F-0042"],
        "codes": ["AIO-API-F-0042"],
        "existedBeforeRun": True,
    }
    if refused == "quote":
        github.source_files = {LIMITS_FILE: "pub const AI_MAX_BYTES: usize = 5_000_000;"}
    if refused == "other repository":
        private_fact = {**proposal("AIO-API-F-0500"), "pins": [{**staged_pin(), "repo": "PostHog/private"}]}
        raw_staged = staged_change(github, proposed=[private_fact])
    if refused == "surface path":
        outside = str(tmp_path / "outside")
        raw_staged = staged_change(github, proposed=[{**proposal("AIO-API-F-0500"), "surface": outside}])
    if refused == "moved pin":
        raw_staged = raw_staged.replace(b'"commit": "base0001"', b'"commit": "base0000"')
    if refused == "moved claim":
        raw_staged = staged_change(github, bindings=[{**binding, "prevCodes": ["AIO-API-F-0018"], "codes": []}])
    if refused == "unknown version":
        raw_staged = raw_staged.replace(b'"version": 1', b'"version": 2')
    if refused == "unreadable version":
        raw_staged = raw_staged.replace(b'"version": 1', b'"version": "x"')
    if refused == "renamed product":
        files = github.files_by_commit[github.head]
        for path in [path for path in files if path.startswith("facts/ai-observability/")]:
            files[path.replace("ai-observability", "llm-observability")] = files.pop(path)
    if refused == "duplicate key":
        github.files_by_commit[github.head][CODES_FILE] += "retiredLeaves: {}\n"
    if refused == "moved fact":
        raw_staged = raw_staged.replace(b'"prevSummary": "', b'"prevSummary": "Older: ')
    if refused == "unknown binding":
        raw_staged = staged_change(github, bindings=[{**binding, "codes": ["AIO-API-F-9999"]}])
    if refused == "lossy register":
        github.files_by_commit[github.head]["facts/repos.yml"] += "owners:\n  - docs\n"
    head = github.head

    with pytest.raises(FactsPushRefused) as refusal:
        push(github, raw_staged)

    assert refusal.value.reason == reason
    assert github.head == head


def test_two_runs_that_minted_the_same_code_and_claim_id_both_keep_their_changes(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)

    def run_change(line: int) -> bytes:
        fact = {**proposal("AIO-API-F-0109"), "summary": f"Rejects events, rule {line}."}
        binding = {"claimId": "CLM-ai-obs-032", "page": OBSERVABILITY_PAGE, "line": line, "codes": ["AIO-API-F-0109"]}
        return staged_change(github, updating=[], proposed=[fact], bindings=[{**binding, "text": f"Rule {line}."}])

    for line in (20, 21):
        push(github, run_change(line))

    docsmap = json.loads(github.files_by_commit[github.head]["facts/ai-observability/docsmap.json"])
    bound = {piece["line"]: piece["facts"] for piece in docsmap["pages"][OBSERVABILITY_PAGE]["pieces"]}
    assert (bound[20], bound[21]) == (["AIO-API-F-0109"], ["AIO-API-F-0110"])


def test_a_binding_does_not_refresh_a_contradicted_claim_on_an_unchanged_page(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)
    files = github.files_by_commit[github.head]
    docsmap = json.loads(files["facts/ai-observability/docsmap.json"])
    piece = next(piece for piece in docsmap["pages"][OBSERVABILITY_PAGE]["pieces"] if piece["line"] == 9)
    piece["state"] = "contradicted"
    files["facts/ai-observability/docsmap.json"] = json.dumps(docsmap)
    binding = {
        "claimId": piece["claimId"],
        "page": OBSERVABILITY_PAGE,
        "line": 9,
        "prevCodes": piece["facts"],
        "codes": [*piece["facts"], "AIO-API-F-0018"],
        "existedBeforeRun": True,
    }

    push(github, staged_change(github, bindings=[binding]), changed_pages=frozenset())

    assert claim_state(github, piece["claimId"]) == "contradicted"


def test_a_branch_that_moves_during_the_push_is_retried(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)
    github.branch_moves_during_push = True

    with pytest.raises(DocsCommitFailed):
        push(github, staged_change(github))


@pytest.mark.parametrize("merged", [True, False])
def test_only_a_merged_docs_pull_request_applies_its_fact_change(tmp_path: Path, merged: bool) -> None:
    github = pushable_github(tmp_path)
    first_head = github.head
    raw_staged = staged_change(github)
    state: dict[str, Any] = {
        PRODUCT_SLUG_STATE_KEY: "ai-observability",
        SOURCE_CHANGE_STATE_KEY: source_change_json.dump_python(MERGED_CHANGE, mode="json"),
        STAGED_FACTS_CHANGE_STATE_KEY: {
            "task_run_id": "run-1",
            "storage_path": "s3://facts-change",
            "pull_request_number": 202,
            "changed_pages": [OBSERVABILITY_PAGE],
        },
    }

    def update_state(_task_id: UUID, _team_id: int, key: str, updater: Callable[[object], tuple[object, None]]) -> None:
        state[key] = updater(state.get(key))[0]

    facade = "products.tasks.backend.facade.api"
    with (
        patch("products.knowledge_writer.backend.settings.configured_writer", return_value=WRITER),
        patch("products.knowledge_writer.backend.logic.pull_requests.docs_github", return_value=github),
        patch(
            f"{facade}.owner_origin_task_ids_with_state_entry",
            side_effect=lambda **lookup: {TASK_ID} if state.get(lookup["key"]) else set(),
        ),
        patch(f"{facade}.read_task_state_entry", side_effect=lambda _task, _team, key: state.get(key)),
        patch(f"{facade}.update_task_state_entry", side_effect=update_state),
        patch(f"{facade}.read_task_run_artifact", return_value=(raw_staged, {}, None)),
    ):
        settle_staged_facts_change(2, WRITER.docs_repository, 999, merged=True)
        assert github.head == first_head
        settle_staged_facts_change(2, WRITER.docs_repository, 202, merged=merged)

    assert state[STAGED_FACTS_CHANGE_STATE_KEY] is None
    assert (github.head != first_head) is merged
