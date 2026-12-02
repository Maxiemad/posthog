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

import yaml

from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.knowledge_writer.backend.logic.facts_store import (
    AvailableFacts,
    FactsPushRefused,
    available_facts,
    push_staged_change,
    register_checkout,
)
from products.knowledge_writer.backend.logic.pull_requests import settle_staged_facts_change
from products.knowledge_writer.backend.logic.records import (
    FACTS_BASE_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    SourceChange,
    source_change_json,
)
from products.knowledge_writer.backend.logic.server_commit import DocsCommitFailed
from products.knowledge_writer.backend.settings import DEFAULT_FACTS_BRANCH, WriterSettings
from products.knowledge_writer.facts_cli.models import FactsRegister, load_register, pin_to_dict
from products.knowledge_writer.facts_cli.tests.conftest import given_workspace

FACTS_REPOSITORY = "acme/register"
FACTS_BRANCH = "feat/facts"
PRODUCT = "sample-product"
CODES_FILE = "facts/data/sample-product.codes.yml"
DOCSMAP_FILE = "facts/data/sample-product.docsmap.json"
REACH_FILE = "facts/data/sample-product.reach.json"
TOOL_FILE = "facts/outline/sample-product/tool.yml"
OVERVIEW_PAGE = "contents/docs/sample-product/overview.mdx"
LIMITS_FILE = "src/ingest/limits.rs"
SOURCE_REPOSITORY = "PostHog/posthog"
MERGED_SHA = "a" * 40
WRITER = WriterSettings(
    team_id=2,
    user_id=1,
    docs_repository="acme/docs",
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
        self.changed_paths: list[str] = ["src/ingest/validator.rs"]
        self.trees: dict[str, dict[str, str]] = {}
        self.parents: dict[str, str] = {}
        self.branch_moves_during_push = False
        self.branch_reads_fail = False

    def get_branch_info(self, repository: str, branch_name: str) -> dict[str, Any]:
        if self.branch_reads_fail:
            raise RuntimeError("GitHub is down")
        assert (repository, branch_name) == ("register", FACTS_BRANCH)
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
    facts_dir = given_workspace(tmp_path).facts_dir
    return {
        path.relative_to(facts_dir.parent).as_posix(): path.read_text(encoding="utf-8")
        .replace("acme/app", SOURCE_REPOSITORY)
        .replace('"app"', '"posthog"')
        .replace("app:", "posthog:")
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


def test_a_merge_launches_on_the_product_that_covers_most_of_its_paths(tmp_path: Path) -> None:
    files = sample_register_files(tmp_path)
    tool = yaml.safe_load(files[TOOL_FILE])
    del tool["repo_prefixes"]
    files[TOOL_FILE] = yaml.safe_dump(tool)
    files["facts/outline/surveys/tool.yml"] = files[TOOL_FILE]
    product_paths = ["src/ingest/validator.rs", "services/mcp/tools.ts"]
    files[REACH_FILE] = json.dumps({"files": [{"repo": "posthog", "path": path} for path in product_paths]})
    files["facts/data/surveys.reach.json"] = json.dumps({"files": [{"repo": "posthog", "path": product_paths[1]}]})
    github = FakeGitHub(files)
    github.changed_paths = product_paths

    assert find_facts(github) == AvailableFacts(product_slug=PRODUCT, base_sha=github.head)


def test_an_unreadable_product_file_does_not_hide_another_products_facts(tmp_path: Path) -> None:
    github = FakeGitHub(sample_register_files(tmp_path) | {"facts/outline/surveys/tool.yml": "- not a mapping"})

    assert find_facts(github) is not None


@pytest.mark.parametrize(
    "unavailable", ["flag", "branch", "product", "register", "github", "prefix", "overlap", "renamed", "minority"]
)
def test_a_run_without_available_facts_is_a_plain_run(tmp_path: Path, unavailable: str) -> None:
    files = sample_register_files(tmp_path)
    if unavailable == "register":
        files[DOCSMAP_FILE] = json.dumps({"pages": []})
    if unavailable == "prefix":
        files[CODES_FILE] = files[CODES_FILE].replace("tool: PROD", "tool: OTHER", 1)
    if unavailable == "overlap":
        files["facts/outline/surveys/tool.yml"] = files[TOOL_FILE]
    if unavailable == "renamed":
        files = {path.replace(PRODUCT, "renamed-product"): text for path, text in files.items()}
    github = FakeGitHub(files)
    if unavailable == "minority":
        github.changed_paths = ["src/ingest/validator.rs", "products/surveys/backend/api.py"]
    if unavailable == "product":
        github.changed_paths = ["products/surveys/backend/api.py"]
    github.branch_reads_fail = unavailable == "github"
    writer = replace(WRITER, facts_branch=DEFAULT_FACTS_BRANCH) if unavailable == "branch" else WRITER

    assert find_facts(github, is_flag_on=unavailable != "flag", writer=writer) is None


NEW_QUOTE = "pub const MAX_BATCH_BYTES: usize = 12_000_000;"
TASK_ID = UUID("019384a0-0000-7000-8000-000000000010")


def staged_pin(quote: str = NEW_QUOTE) -> dict[str, object]:
    return {
        "repo": "posthog",
        "path": LIMITS_FILE,
        "symbol": "MAX_BATCH_BYTES",
        "commit": "HEAD",
        "md5": "12345678",
        "quote": quote,
    }


def staged_change(github: FakeGitHub, **staged: Any) -> bytes:
    limit_fact = loaded_register(github).facts["PROD-API-F-0002"]
    updating = {
        "code": limit_fact.code,
        "prevState": "fresh",
        "prevSummary": limit_fact.summary,
        "prevPins": [pin_to_dict(pin) for pin in limit_fact.pins],
        "summary": "Caps batch payload size at 12 MB.",
        "pins": [staged_pin()],
        "affectedClaims": ["CLM-002"],
    }
    return json.dumps(
        {
            "version": 1,
            "product": PRODUCT,
            "run_id": "run-1",
            "base_sha": github.head,
            "branch_outcome": "facts_and_docs",
            "staged": {"updating": [updating], "contradicted_claims": [], **staged},
            "files": [],
        }
    ).encode("utf-8")


def proposal(code: str) -> dict[str, object]:
    return {"code": code, "surface": "api", "summary": "Rejects larger events.", "flag": None, "pins": [staged_pin()]}


def loaded_register(github: FakeGitHub) -> FactsRegister:
    with register_checkout(github.files_by_commit[github.head]) as facts_dir:
        return load_register(facts_dir, PRODUCT)


def claim_state(github: FakeGitHub, claim_id: str) -> str:
    return loaded_register(github).claims[claim_id].state.value


def push(
    github: FakeGitHub,
    raw_staged: bytes,
    changed_pages: frozenset[str] = frozenset({OVERVIEW_PAGE}),
    task_run_id: str = "task-run-1",
) -> None:
    push_staged_change(
        cast(GitHubIntegration, github),
        WRITER,
        PRODUCT,
        raw_staged,
        MERGED_CHANGE,
        task_run_id=task_run_id,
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
    files = github.files_by_commit[first_head]
    docsmap = json.loads(files[DOCSMAP_FILE])
    docsmap["pins"]["posthog"] = "base0000"
    files[DOCSMAP_FILE] = json.dumps(docsmap)
    raw_staged = staged_change(github, proposed=[proposal("PROD-API-F-0500")])

    push(github, raw_staged)

    facts = loaded_register(github).facts
    assert github.parents[github.head] == first_head
    assert facts["PROD-API-F-0002"].summary == "Caps batch payload size at 12 MB."
    assert {facts[code].pins[0].commit for code in ("PROD-API-F-0002", "PROD-API-F-0011")} == {MERGED_SHA}
    assert json.loads(github.files_by_commit[github.head][DOCSMAP_FILE])["pins"]["posthog"] == "base0000"
    assert not [path for path in github.files_by_commit[github.head] if "facts-runs" in path or "change" in path]

    pushed_head = github.head
    push(github, raw_staged)
    assert github.head == pushed_head


def test_a_retired_fact_leaves_no_claim_bound_to_it(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)
    binding = {
        "claimId": "CLM-002",
        "page": OVERVIEW_PAGE,
        "line": 9,
        "prevCodes": ["PROD-API-F-0002"],
        "codes": ["PROD-API-F-0002", "PROD-PY-F-0001"],
        "existedBeforeRun": True,
    }

    push(
        github,
        staged_change(
            github,
            updating=[],
            retired=[{"code": "PROD-PY-F-0001", "prevState": "gone", "reason": "code deleted"}],
            bindings=[binding],
        ),
    )

    assert "PROD-PY-F-0001" not in loaded_register(github).facts
    assert claim_state(github, "CLM-003") == "unbound"
    assert loaded_register(github).claims["CLM-002"].codes == ("PROD-API-F-0002",)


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
        ("lossy change", "register_not_lossless"),
    ],
)
def test_a_fact_change_that_fails_a_check_is_never_pushed(tmp_path: Path, refused: str, reason: str) -> None:
    github = pushable_github(tmp_path)
    raw_staged = staged_change(github)
    binding = {
        "claimId": "CLM-002",
        "page": OVERVIEW_PAGE,
        "line": 9,
        "prevCodes": ["PROD-API-F-0002"],
        "codes": ["PROD-API-F-0002"],
        "existedBeforeRun": True,
    }
    if refused == "quote":
        github.source_files = {LIMITS_FILE: "pub const AI_MAX_BYTES: usize = 5_000_000;"}
    if refused == "other repository":
        private_fact = {**proposal("PROD-API-F-0500"), "pins": [{**staged_pin(), "repo": "PostHog/private"}]}
        raw_staged = staged_change(github, proposed=[private_fact])
    if refused == "surface path":
        outside = str(tmp_path / "outside")
        raw_staged = staged_change(github, proposed=[{**proposal("PROD-API-F-0500"), "surface": outside}])
    if refused == "moved pin":
        raw_staged = raw_staged.replace(b'"commit": "base0001"', b'"commit": "base0000"')
    if refused == "moved claim":
        raw_staged = staged_change(github, bindings=[{**binding, "prevCodes": ["PROD-API-F-0001"], "codes": []}])
    if refused == "unknown version":
        raw_staged = raw_staged.replace(b'"version": 1', b'"version": 2')
    if refused == "unreadable version":
        raw_staged = raw_staged.replace(b'"version": 1', b'"version": "x"')
    if refused == "renamed product":
        files = github.files_by_commit[github.head]
        for path in [path for path in files if "sample-product" in path]:
            files[path.replace("sample-product", "other-product")] = files.pop(path)
    if refused == "duplicate key":
        github.files_by_commit[github.head][CODES_FILE] += "retiredLeaves: {}\n"
    if refused == "moved fact":
        raw_staged = raw_staged.replace(b'"prevSummary": "', b'"prevSummary": "Older: ')
    if refused == "unknown binding":
        raw_staged = staged_change(github, bindings=[{**binding, "codes": ["PROD-API-F-9999"]}])
    if refused == "lossy register":
        github.files_by_commit[github.head]["facts/repos.yml"] += "owners:\n  - docs\n"
    if refused == "lossy change":
        pins = [{**staged_pin(), "path": f"products/x/temporal/{name}.py"} for name in ("a", "b")]
        github.source_files = {LIMITS_FILE: NEW_QUOTE, **{str(pin["path"]): NEW_QUOTE for pin in pins}}
        raw_staged = staged_change(github, proposed=[{**proposal("PROD-API-F-0500"), "pins": pins}])
    head = github.head

    with pytest.raises(FactsPushRefused) as refusal:
        push(github, raw_staged)

    assert refusal.value.reason == reason
    assert github.head == head


def test_two_runs_that_minted_the_same_code_and_claim_id_both_keep_their_changes(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)

    def run_change(line: int) -> bytes:
        fact = {**proposal("PROD-API-F-0011"), "summary": f"Rejects events, rule {line}."}
        binding = {"claimId": "CLM-005", "page": OVERVIEW_PAGE, "line": line, "codes": ["PROD-API-F-0011"]}
        return staged_change(github, updating=[], proposed=[fact], bindings=[{**binding, "text": f"Rule {line}."}])

    for line in (20, 21):
        push(github, run_change(line), task_run_id=f"task-run-{line}")

    bound = {claim.line: claim.codes for claim in loaded_register(github).claims.values()}
    assert (bound[20], bound[21]) == (("PROD-API-F-0011",), ("PROD-API-F-0012",))


def test_a_binding_does_not_refresh_a_contradicted_claim_on_an_unchanged_page(tmp_path: Path) -> None:
    github = pushable_github(tmp_path)
    files = github.files_by_commit[github.head]
    docsmap = json.loads(files[DOCSMAP_FILE])
    piece = next(piece for piece in docsmap["pages"][0]["pieces"] if piece["claimCodes"] == ["CLM-002"])
    piece["state"] = "contradicted"
    files[DOCSMAP_FILE] = json.dumps(docsmap)
    binding = {
        "claimId": "CLM-002",
        "page": OVERVIEW_PAGE,
        "line": 9,
        "prevCodes": piece["facts"],
        "codes": [*piece["facts"], "PROD-API-F-0001"],
        "existedBeforeRun": True,
    }

    push(github, staged_change(github, bindings=[binding]), changed_pages=frozenset())

    assert claim_state(github, "CLM-002") == "contradicted"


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
        PRODUCT_SLUG_STATE_KEY: PRODUCT,
        FACTS_BASE_BRANCH_STATE_KEY: FACTS_BRANCH,
        SOURCE_CHANGE_STATE_KEY: source_change_json.dump_python(MERGED_CHANGE, mode="json"),
        STAGED_FACTS_CHANGE_STATE_KEY: {
            "task_run_id": "run-1",
            "storage_path": "s3://facts-change",
            "pull_request_number": 202,
            "changed_pages": [OVERVIEW_PAGE],
        },
    }

    def update_state(_task_id: UUID, _team_id: int, key: str, updater: Callable[[object], tuple[object, None]]) -> None:
        state[key] = updater(state.get(key))[0]

    facade = "products.tasks.backend.facade.api"
    with (
        patch(
            "products.knowledge_writer.backend.settings.configured_writer",
            return_value=replace(WRITER, facts_branch="other"),
        ),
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
