"""Temporal and sandbox wiring contracts for independent Judge, Writer zipapp injection, and Server settlement."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from posthog.dataclasses import frozen

from products.tasks.backend.facade.contracts import TaskRunDTO

from ...facts_cli.types import (
    CheckAction,
    CheckInput,
    CheckOutput,
    FactsWorkspace,
    GroomOutput,
    JudgeOutput,
    SettleOutput,
    VerdictKind,
)
from ..settings import WriterSettings
from .records import WriterPullRequest

FACTS_CLI_ATTACHMENT_NAME = "facts"
FACTS_SANDBOX_SCRIPT_PATH = "/opt/posthog/scripts/facts"

PRODUCT_SLUG_STATE_KEY = "knowledge_writer_product_slug"
FACTS_BASE_SHA_STATE_KEY = "knowledge_writer_facts_base_sha"
FACTS_BASE_BRANCH_STATE_KEY = "knowledge_writer_facts_base_branch"
FACTS_HEAD_BRANCH_STATE_KEY = "knowledge_writer_facts_head_branch"
PUBLISH_STAGE_STATE_KEY = "knowledge_writer_publish_stage"
FACTS_PULL_REQUEST_STATE_KEY = "knowledge_writer_facts_pull_request"
FACTS_RELAUNCH_COUNT_STATE_KEY = "knowledge_writer_facts_relaunch_count"
STAGED_FACTS_CHANGE_STATE_KEY = "knowledge_writer_staged_facts_change"

COMPANION_PR_START = "<!-- knowledge-writer-companion -->"
COMPANION_PR_END = "<!-- /knowledge-writer-companion -->"

LARGE_BLOB_THRESHOLD_BYTES = 1_048_576
MAX_FACTS_BASE_RELAUNCHES = 2


@frozen
class RepositoryCloneSpec:
    repository: str
    commit_sha: str | None = None
    branch: str | None = None
    shallow: bool = True
    blobless: bool = False


@frozen
class DerivedLaunchConfig:
    product_slug: str
    facts_repository: str
    facts_base_sha: str
    docs_repository: str
    docs_base_sha: str
    source_repository: str
    source_commit_sha: str
    dedupe_id: str
    run_id: str
    facts_branch: str = "main"


@frozen
class DerivedLaunchArtifacts:
    bundle_bytes: bytes
    internal_sandbox_env: Mapping[str, str]
    clone_specs: tuple[RepositoryCloneSpec, ...]
    extra_run_state: Mapping[str, object]
    state_entries: Mapping[str, object]
    prompt_section: str


@frozen
class DerivedMergeDecision:
    action: CheckAction
    needs_writer: bool
    needs_facts_publish: bool
    product_slug: str
    check_output: CheckOutput
    judge_outputs: tuple[JudgeOutput, ...] = ()
    groom_outputs: tuple[GroomOutput, ...] = ()
    llm_calls: int = 0


@frozen
class TwoRepoPublishResult:
    stage: str
    facts_pull_request: WriterPullRequest | None = None
    docs_pull_request: WriterPullRequest | None = None
    refusal: str | None = None
    relaunched: bool = False


def build_standalone_facts_bytes() -> bytes:
    raise NotImplementedError


def build_derived_launch_artifacts(config: DerivedLaunchConfig) -> DerivedLaunchArtifacts:
    raise NotImplementedError


def run_independent_facts_judge(
    *,
    workspace: FactsWorkspace,
    check_input: CheckInput,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
) -> DerivedMergeDecision:
    raise NotImplementedError


def settle_derived_pull_request_in_python(
    *,
    workspace: FactsWorkspace,
    product: str,
    run_id: str,
    pr_number: int,
    merged: bool,
    staged_path: Path,
) -> SettleOutput:
    raise NotImplementedError


def publish_two_repo_change(
    run: TaskRunDTO,
    *,
    team_id: int,
    writer: WriterSettings,
    facts_repository: str,
    is_final_attempt: bool = True,
) -> TwoRepoPublishResult:
    raise NotImplementedError
