"""Unit tests for Temporal launch wiring, server `facts_guard`, flag gating, and large-blob commits."""

from __future__ import annotations

import os
import json
import base64
import tempfile
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from unittest.mock import MagicMock, patch

import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.facade.contracts import DocsRequest
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.logic.facts_guard import (
    FACTS_CHANGE_ARTIFACT_NAME,
    FactsChangeRefused,
    guard_facts_change,
    parse_facts_change,
)
from products.knowledge_writer.backend.logic.facts_runner import (
    FACTS_BASE_BRANCH_STATE_KEY,
    DerivedLaunchConfig,
    build_derived_launch_artifacts,
    run_independent_facts_judge,
    settle_derived_pull_request_in_python,
)
from products.knowledge_writer.backend.logic.grounding import GroundingResult
from products.knowledge_writer.backend.logic.product_scope import (
    DERIVED_KNOWLEDGE_FLAG,
    facts_branch_from_env,
    is_derived_knowledge_enabled,
    match_registered_product,
    parse_registered_product,
)
from products.knowledge_writer.backend.logic.records import (
    BASE_SHA_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    SourceChange,
    request_json,
    source_change_json,
)
from products.knowledge_writer.backend.logic.server_commit import REGULAR_FILE_MODE, BaseEntry, BaseTree, tree_entries
from products.knowledge_writer.backend.logic.writer_change import WRITER_CHANGE_ARTIFACT_NAME, WriterChange
from products.knowledge_writer.backend.settings import WriterSettings
from products.knowledge_writer.backend.temporal.publish_workflow import (
    PublishInputs,
    PublishWorkflow,
    publish_docs_pull_request_activity,
    settle_publication_activity,
    start_held_requests_activity,
)
from products.knowledge_writer.backend.temporal.pull_request_workflow import PullRequestInputs
from products.knowledge_writer.facts_cli.tests.conftest import given_workspace, make_fact_row, make_piece
from products.knowledge_writer.facts_cli.types import (
    CallerRole,
    CheckAction,
    CheckInput,
    FactsWorkspace,
    SettleOutcome,
    VerdictKind,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

BASE_REPOS_YAML = yaml.safe_dump(
    {"app": {"repo": "acme/app", "commit": "b" * 40}, "docs": {"repo": "acme/docs", "commit": "d" * 40}},
    sort_keys=False,
)
BASE_CODES_YAML = yaml.safe_dump(
    {
        "version": 3,
        "tool": "PROD",
        "surfaces": ["API", "UI"],
        "live": {"PROD-0": "ch-01"},
        "titles": {"PROD-0": "Overview"},
        "slugs": {"PROD-0": "overview"},
        "leaves": {
            "PROD-API-F-0018": "f3:api:app:src/ingest/validator.rs#validate_batch:fact:111111111111",
            "PROD-API-F-0042": "f3:api:app:src/ingest/limits.rs#MAX_BATCH_BYTES:limit:222222222222",
        },
        "leafTitles": {
            "PROD-API-F-0018": "Validates batch items.",
            "PROD-API-F-0042": "Caps batch payload size at 5 MB.",
        },
        "retired": [],
        "retiredLeaves": [
            {
                "code": "PROD-API-F-0009",
                "key": "f3:api:app:src/ingest/legacy.rs#legacy_sync:endpoint:000000000000",
                "title": "Legacy endpoint.",
                "op": "retire",
                "to": [],
                "date": "2025-11-01",
                "reason": "Removed.",
                "surface": "api",
                "kind": "endpoint",
            }
        ],
    },
    sort_keys=False,
)
BASE_TOOL_YAML = yaml.safe_dump(
    {"tool": {"code": "PROD", "name": "Sample Product"}, "docs_path": "/docs/sample-product", "chapters": []},
    sort_keys=False,
)
BASE_DOCSMAP_JSON = (
    json.dumps(
        {
            "tool": "sample-product",
            "pins": {"app": "b" * 40, "docs": "d" * 40},
            "totals": {"fresh": 1},
            "pages": [
                {
                    "page": "/docs/sample-product/overview",
                    "source": "contents/docs/sample-product/overview.mdx",
                    "live": True,
                    "groups": [],
                    "pieces": [
                        make_piece(
                            piece_id="sample-product/overview#p1",
                            claim_codes=["CLM-002"],
                            line=9,
                            end_line=9,
                            text="Batch requests support payloads up to 5 MB by default.",
                            facts=["PROD-API-F-0042"],
                            cross_facts=["BIL-API-F-0001"],
                        )
                    ],
                }
            ],
            "findings": [],
        },
        indent=2,
    )
    + "\n"
)
BASE_REACH_JSON = json.dumps({"tool": "sample-product", "basis": "docsmap", "units": [], "files": []}, indent=2) + "\n"
BASE_API_JSONL = (
    json.dumps(
        make_fact_row(
            product="sample-product",
            fact_idx=0,
            fact_code="PROD-API-F-0018",
            path="src/ingest/validator.rs",
            symbol="validate_batch",
            claim="Validates batch items.",
            quote='let event_tag = "$batch_item";',
            commit="b" * 40,
            slice_text='let event_tag = "$batch_item";',
        )
    )
    + "\n"
    + json.dumps(
        make_fact_row(
            product="sample-product",
            fact_idx=1,
            fact_code="PROD-API-F-0042",
            path="src/ingest/limits.rs",
            symbol="MAX_BATCH_BYTES",
            claim="Caps batch payload size at 5 MB.",
            quote="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            commit="b" * 40,
            slice_text="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            fact_type="limit",
        )
    )
    + "\n"
)


def _git_unified_patch(base_text: str, head_text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        b_path, h_path = Path(tmp, "base"), Path(tmp, "head")
        b_path.write_text(base_text, encoding="utf-8")
        h_path.write_text(head_text, encoding="utf-8")
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--unified=3", str(b_path), str(h_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        lines = proc.stdout.splitlines(keepends=True)
        hunk_idx = next((idx for idx, line in enumerate(lines) if line.startswith("@@ ")), len(lines))
        return "".join(lines[hunk_idx:])


def _base_facts_tree() -> BaseTree:
    texts = {
        "facts/repos.yml": BASE_REPOS_YAML,
        "facts/data/sample-product.codes.yml": BASE_CODES_YAML,
        "facts/outline/sample-product/tool.yml": BASE_TOOL_YAML,
        "facts/data/sample-product.docsmap.json": BASE_DOCSMAP_JSON,
        "facts/data/sample-product.reach.json": BASE_REACH_JSON,
        "facts/facts/sample-product/api.jsonl": BASE_API_JSONL,
    }
    entries: dict[str, BaseEntry | None] = {
        path: BaseEntry(mode=REGULAR_FILE_MODE, oid=f"oid-{idx}") for idx, path in enumerate(texts)
    }
    for directory in (
        "facts",
        "facts/data",
        "facts/outline",
        "facts/outline/sample-product",
        "facts/facts",
        "facts/facts/sample-product",
    ):
        entries[directory] = BaseEntry(mode=0o040000, oid=f"dir-{directory}")
    return BaseTree(entries=entries, texts=texts)


def _make_manifest_bytes(*, branch_outcome: str = "facts_and_docs", files: list[dict]) -> bytes:
    return json.dumps(
        {
            "version": 1,
            "product": "sample-product",
            "base_sha": "f" * 40,
            "source_repository": "acme/app",
            "source_commit_sha": "3" * 40,
            "branch_outcome": branch_outcome,
            "summary": {
                "bumped_pins": 0,
                "updated_facts": ["PROD-API-F-0042"],
                "retired_facts": [],
                "minted_facts": [],
            },
            "verified_quotes": [],
            "files": files,
        }
    ).encode("utf-8")


def _append_codes_edit(files: list[dict], new_codes_obj: dict) -> None:
    head = yaml.safe_dump(new_codes_obj, sort_keys=False)
    files.append(
        {
            "path": "facts/data/sample-product.codes.yml",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode()).decode("ascii"),
            "patch": _git_unified_patch(BASE_CODES_YAML, head),
        }
    )


def _append_valid_api_update(files: list[dict]) -> None:
    head = BASE_API_JSONL.replace("5 MB", "12 MB")
    files.append(
        {
            "path": "facts/facts/sample-product/api.jsonl",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode()).decode("ascii"),
            "patch": _git_unified_patch(BASE_API_JSONL, head),
        }
    )


def test_flag_none_fails_closed() -> None:
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    with patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=None) as mock_flag:
        assert is_derived_knowledge_enabled(fake_team, facts_repository="acme/register") is False
        mock_flag.assert_called_once_with(DERIVED_KNOWLEDGE_FLAG, fake_team)


def test_product_scope_matches_configured_repo_prefixes_and_facts_branch() -> None:
    raw_yaml = yaml.safe_dump(
        {
            "product": "sample-product",
            "prefix": "PROD",
            "docs_roots": ["contents/docs/sample-product"],
            "repo_prefixes": {"acme/app": ["products/sample_product/", "src/ingest/"]},
        }
    )
    prod = parse_registered_product("sample-product", raw_yaml)
    assert match_registered_product("acme/app", ["src/ingest/limits.rs"], [prod]) == prod
    assert match_registered_product("acme/app", ["products/other/api.py"], [prod]) is None

    with patch.dict(os.environ, {"KNOWLEDGE_WRITER_FACTS_BRANCH": "feat/seed-branch"}, clear=False):
        assert facts_branch_from_env() == "feat/seed-branch"


def test_launch_injects_writer_role_run_id_clone_shas_and_facts_branch() -> None:
    cfg = DerivedLaunchConfig(
        product_slug="sample-product",
        facts_repository="acme/register",
        facts_base_sha="f" * 40,
        docs_repository="acme/docs",
        docs_base_sha="b" * 40,
        source_repository="acme/app",
        source_commit_sha="3" * 40,
        dedupe_id="knowledge_writer:repo_merge:acme.app#100",
        run_id="run-019384a1",
        facts_branch="feat/register-seed",
    )
    artifacts = build_derived_launch_artifacts(cfg)
    assert artifacts.internal_sandbox_env["FACTS_ROLE"] == "writer"
    assert artifacts.internal_sandbox_env["FACTS_RUN_ID"] == "run-019384a1"
    assert [s.commit_sha for s in artifacts.clone_specs] == ["b" * 40, "f" * 40, "3" * 40]
    assert artifacts.clone_specs[1].branch == "feat/register-seed"
    assert artifacts.state_entries[FACTS_BASE_BRANCH_STATE_KEY] == "feat/register-seed"


def test_independent_judge_clears_recheck_and_grooms_human_edits(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    orig = (ws.source_dir / "src/ingest/validator.rs").read_text()
    (ws.source_dir / "src/ingest/validator.rs").write_text(orig.replace("!payload.is_empty()", "payload.len() >= 1"))
    facts_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"app": ws.source_dir, "docs": ws.docs_dir},
        role=CallerRole.JUDGE,
    )
    clear_dec = run_independent_facts_judge(
        workspace=facts_ws,
        check_input=CheckInput(product="sample-product", repo="app", commit="4317d9ad"),
        claim_evaluator=lambda _cid, _text: (VerdictKind.CLEAR, "Refactor only."),
    )
    assert clear_dec.action == CheckAction.TRIAGE and clear_dec.needs_writer is False
    assert clear_dec.judge_outputs[0].refreshed_facts == ("PROD-API-F-0001",)


def test_writer_pull_request_settlement_runs_in_python(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    staged_path = tmp_path / "facts-change.json"
    staged_path.write_text(
        json.dumps(
            {
                "version": 1,
                "product": "sample-product",
                "run_id": "run-py",
                "source_repository": "acme/app",
                "source_commit_sha": "332cb4ac",
                "branch_outcome": "facts_and_docs",
                "staged": {
                    "proposed": [
                        {
                            "code": "PROD-API-F-0011",
                            "surface": "api",
                            "summary": "New endpoint.",
                            "flag": None,
                            "pins": [],
                        }
                    ],
                    "updating": [],
                    "retired": [],
                    "bindings": [],
                    "contradicted_claims": [],
                },
                "files": [],
            }
        )
    )
    server_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"app": ws.source_dir},
        role=CallerRole.SERVER,
    )
    out = settle_derived_pull_request_in_python(
        workspace=server_ws,
        product="sample-product",
        run_id="run-py",
        pr_number=200,
        merged=False,
        staged_path=staged_path,
    )
    assert out.outcome == SettleOutcome.CLOSED and out.facts[0].to_state.value == "retired"


@pytest.mark.parametrize(
    "attack_name, mutator, has_writer_change, expected_refusal",
    [
        (
            "outside_facts_root",
            lambda f: f.append(
                {
                    "path": "scripts/cli.mjs",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"x").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "dotdot_escape",
            lambda f: f.append(
                {
                    "path": "facts/outline/sample-product/../../../package.json",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "other_product_write",
            lambda f: f.append(
                {
                    "path": "facts/data/alerts.codes.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "protected_codes_deleted",
            lambda f: f.append({"path": "facts/data/sample-product.codes.yml", "status": "deleted"}),
            True,
            "protected_facts_root_deleted",
        ),
        (
            "duplicate_yaml_key",
            lambda f: f.append(
                {
                    "path": "facts/outline/sample-product/tool.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"docs_path: a\ndocs_path: b\n").decode(),
                    "patch": _git_unified_patch(BASE_TOOL_YAML, "docs_path: a\ndocs_path: b\n"),
                }
            ),
            True,
            "invalid_facts_schema",
        ),
        (
            "resurrected_retired_code",
            lambda f: _append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0009": "k0", "PROD-API-F-0018": "k1", "PROD-API-F-0042": "k2"},
                    "retired": [],
                    "retiredLeaves": [],
                },
            ),
            True,
            "code_resurrected",
        ),
        (
            "silent_code_drop",
            lambda f: _append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0018": "k1"},
                    "retired": [],
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "silent_code_drop",
        ),
        (
            "non_monotonic_mint",
            lambda f: _append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0018": "k1", "PROD-API-F-0020": "k3", "PROD-API-F-0042": "k2"},
                    "retired": [],
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "non_monotonic_code_mint",
        ),
    ],
)
def test_facts_guard_refuses_attack_vectors(
    attack_name: str,
    mutator: Callable[[list[dict]], None],
    has_writer_change: bool,
    expected_refusal: str,
) -> None:
    files: list[dict] = []
    mutator(files)
    raw = _make_manifest_bytes(files=files)
    with pytest.raises(FactsChangeRefused) as exc_info:
        guard_facts_change(
            parse_facts_change(raw),
            expected_product="sample-product",
            product_prefix="PROD",
            tree=_base_facts_tree(),
            seam_codes=frozenset({"BIL-API-F-0001"}),
            has_writer_change=has_writer_change,
        )
    assert exc_info.value.reason == expected_refusal, attack_name


def test_facts_guard_accepts_valid_monotonic_mint() -> None:
    files: list[dict] = []
    _append_valid_api_update(files)
    new_codes = yaml.safe_load(BASE_CODES_YAML)
    new_codes["leaves"]["PROD-API-F-0043"] = "f3:api:app:src/ingest/validator.rs#minted:fact:999999999999"
    _append_codes_edit(files, new_codes)

    manifest = parse_facts_change(_make_manifest_bytes(branch_outcome="facts_only", files=files))
    changed = guard_facts_change(
        manifest,
        expected_product="sample-product",
        product_prefix="PROD",
        tree=_base_facts_tree(),
        seam_codes=frozenset({"BIL-API-F-0001"}),
        has_writer_change=False,
    )
    assert len(changed) == 2


def test_tree_entries_uploads_blobs_over_1_mib_before_tree_creation() -> None:
    assert is_derived_knowledge_enabled(None, facts_repository="acme/register") is False
    change = WriterChange(
        written={
            "facts/data/sample-product.docsmap.json": b"x" * 1_100_000,
            "facts/outline/sample-product/tool.yml": b"prefix: PROD\n",
        },
        deleted=frozenset(),
        patches={},
    )
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.return_value = MagicMock(status_code=201, json=MagicMock(return_value={"sha": "blob123"}))

    entries = {e["path"]: e for e in tree_entries(change, github, "acme/register")}
    github.api_request.assert_called_once()
    assert github.api_request.call_args.args[:2] == ("POST", "/repos/acme/register/git/blobs")
    assert entries["facts/data/sample-product.docsmap.json"]["sha"] == "blob123"
    assert "content" not in entries["facts/data/sample-product.docsmap.json"]
    assert entries["facts/outline/sample-product/tool.yml"]["content"] == "prefix: PROD\n"


async def test_publish_opens_one_docs_pull_request_and_stages_the_facts_change() -> None:
    task_id = UUID("019384a0-0000-7000-8000-000000000010")
    run_id = UUID("019384a1-0000-7000-8000-000000000011")
    team_id = 2

    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        dedupe_id="knowledge_writer:repo_merge:PostHog.posthog#144820",
        source_url="https://github.com/PostHog/posthog/pull/144820",
        change_kind=DocsChangeKind.UPDATE,
        evidence="Raised batch limit to 12 MB.",
        suggested_page_urls=("https://posthog.com/docs/sample-product/overview",),
        trigger_instructions="",
        source_repository="PostHog/posthog",
        source_commit_sha="3" * 40,
        source_author_login="octocat",
    )

    files: list[dict] = []
    _append_valid_api_update(files)
    manifest = json.loads(_make_manifest_bytes(branch_outcome="facts_and_docs", files=files))
    manifest["staged"] = {
        "updating": [{"code": "PROD-API-F-0042", "summary": "Caps batch payload size at 12 MB.", "pins": []}],
    }
    facts_raw = json.dumps(manifest).encode("utf-8")

    new_doc_text = "Batch requests support payloads up to 12 MB by default.\n"
    old_doc_text = "Batch requests support payloads up to 5 MB by default.\n"
    writer_raw = json.dumps(
        {
            "written": {"contents/docs/sample-product/overview.mdx": base64.b64encode(new_doc_text.encode()).decode()},
            "deleted": [],
            "patches": {"contents/docs/sample-product/overview.mdx": _git_unified_patch(old_doc_text, new_doc_text)},
            "enforcers": [],
        }
    ).encode("utf-8")

    task_state: dict[str, object] = {
        REQUEST_STATE_KEY: request_json.dump_python(
            req,
            mode="json",
            exclude={"docs_content_root", "source_repository", "source_commit_sha", "source_author_login"},
        ),
        SOURCE_CHANGE_STATE_KEY: source_change_json.dump_python(
            SourceChange(repository="PostHog/posthog", commit_sha="3" * 40, author_login="octocat"),
            mode="json",
        ),
        BASE_SHA_STATE_KEY: "d" * 40,
        HEAD_BRANCH_STATE_KEY: "knowledge-writer/docs-abcdef012345",
        "knowledge_writer_product_slug": "sample-product",
        "knowledge_writer_facts_base_sha": "f" * 40,
        PULL_REQUEST_STATE_KEY: None,
        PULL_REQUEST_FAILURE_STATE_KEY: None,
    }

    run_dto = MagicMock(spec=TaskRunDTO)
    run_dto.id = run_id
    run_dto.task_id = task_id
    run_dto.task_origin_product = tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER
    run_dto.artifacts = [
        {
            "name": FACTS_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://facts-change",
            "uploaded_at": "2026-12-02T12:00:00Z",
        },
        {
            "name": WRITER_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://writer-change",
            "uploaded_at": "2026-12-02T12:00:01Z",
        },
    ]

    writer_cfg = WriterSettings(
        team_id=team_id,
        user_id=1,
        docs_repository="PostHog/posthog.com",
        source_repositories=("PostHog/posthog",),
        docs_paths=("contents/docs",),
    )

    opened_bodies: list[str] = []

    def fake_create_pr(repo_short: str, *, title: str, body: str, head_branch: str, draft: bool) -> dict:
        assert repo_short == "posthog.com"
        opened_bodies.append(body)
        return {
            "success": True,
            "pr_number": 202,
            "pr_url": "https://github.com/PostHog/posthog.com/pull/202",
        }

    def fake_api_request(method: str, path: str, **kwargs: object) -> MagicMock:
        assert path.startswith("/repos/PostHog/posthog.com/")
        if method == "GET" and "/git/commits/" in path:
            return MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "t" * 40}}))
        if method == "POST" and "/git/" in path:
            return MagicMock(status_code=201, json=MagicMock(return_value={"sha": "created"}))
        raise AssertionError(f"unexpected {method} {path}")

    fake_github = MagicMock(spec=GitHubIntegration)
    fake_github.create_pull_request.side_effect = fake_create_pr
    fake_github.api_request.side_effect = fake_api_request
    fake_github.request_pull_request_reviews.return_value = {"success": True, "requested_reviewers": ["octocat"]}

    docs_base_tree = BaseTree(
        entries={
            "contents": BaseEntry(mode=0o040000, oid="d1"),
            "contents/docs": BaseEntry(mode=0o040000, oid="d2"),
            "contents/docs/sample-product": BaseEntry(mode=0o040000, oid="d3"),
            "contents/docs/sample-product/overview.mdx": BaseEntry(mode=REGULAR_FILE_MODE, oid="f1"),
        },
        texts={"contents/docs/sample-product/overview.mdx": old_doc_text},
    )

    def fake_read_artifact(
        _run_id: object, _task_id: object, _team_id: int, *, storage_path: str
    ) -> tuple[bytes, dict, None]:
        if storage_path == "s3://facts-change":
            return facts_raw, {}, None
        return writer_raw, {}, None

    def fake_update_state(
        _tid: object, _team_id: int, key: str, updater: Callable[[object], tuple[object, None]]
    ) -> None:
        new_val, _ = updater(task_state.get(key))
        task_state[key] = new_val

    with (
        patch("products.knowledge_writer.backend.logic.pull_requests.docs_github", return_value=fake_github),
        patch("products.knowledge_writer.backend.logic.pull_requests.base_tree", return_value=docs_base_tree),
        patch("products.knowledge_writer.backend.logic.pull_requests.open_pull_requests_flag_state", return_value=True),
        patch("products.knowledge_writer.backend.logic.pull_requests.author_opt_in_state", return_value=True),
        patch(
            "products.knowledge_writer.backend.logic.pull_requests.github_app_login", return_value="posthog-app[bot]"
        ),
        patch("products.knowledge_writer.backend.logic.pull_requests.ground_draft") as mock_ground,
        patch(
            "products.knowledge_writer.backend.logic.pull_requests.Team.objects.get", return_value=SimpleNamespace(id=2)
        ),
        patch("products.tasks.backend.facade.api.get_task_run", return_value=run_dto),
        patch(
            "products.tasks.backend.facade.api.read_task_state_entry", side_effect=lambda _t, _tm, k: task_state.get(k)
        ),
        patch("products.tasks.backend.facade.api.update_task_state_entry", side_effect=fake_update_state),
        patch("products.tasks.backend.facade.api.read_task_run_artifact", side_effect=fake_read_artifact),
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=writer_cfg),
        patch.dict(os.environ, {"KNOWLEDGE_WRITER_FACTS_REPOSITORY": "acme/register"}, clear=False),
    ):
        mock_ground.return_value = GroundingResult(ran=True, unsupported_lines=())

        watched_prs: list[tuple[str, int]] = []

        async def fake_start_pr_wf(_client: object, pr_inputs: PullRequestInputs) -> None:
            watched_prs.append((pr_inputs.repository, pr_inputs.pull_request_number))

        with (
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.relaunch_run_without_base",
                return_value=False,
            ),
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.drain_legacy_held_requests",
                return_value=None,
            ),
            patch(
                "products.knowledge_writer.backend.temporal.publish_workflow.start_pull_request_workflow",
                side_effect=fake_start_pr_wf,
            ),
        ):
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue="test-kw-publish",
                    workflows=[PublishWorkflow],
                    activities=[
                        publish_docs_pull_request_activity,
                        settle_publication_activity,
                        start_held_requests_activity,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    await env.client.execute_workflow(
                        PublishWorkflow.run,
                        PublishInputs(task_run_id=str(run_id), team_id=team_id),
                        id="test-publish-stages-facts",
                        task_queue="test-kw-publish",
                    )

    assert watched_prs == [("PostHog/posthog.com", 202)]
    assert len(opened_bodies) == 1
    assert "PROD-API-F-0042: Caps batch payload size at 12 MB." in opened_bodies[0]
    assert task_state[STAGED_FACTS_CHANGE_STATE_KEY] == {
        "task_run_id": str(run_id),
        "storage_path": "s3://facts-change",
        "pull_request_number": 202,
        "changed_pages": ["contents/docs/sample-product/overview.mdx"],
    }
