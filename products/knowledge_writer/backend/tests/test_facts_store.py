from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from unittest.mock import patch

from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.knowledge_writer.backend.logic.facts_store import AvailableFacts, available_facts
from products.knowledge_writer.backend.logic.records import SourceChange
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
        self.blobs: dict[str, str] = {}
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
        raise AssertionError(f"unexpected {method} {path}")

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
