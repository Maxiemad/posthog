"""Temporal and sandbox wiring for independent Judge, Writer zipapp injection, and register settlement."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

import yaml

from posthog.dataclasses import frozen

from ...facts_cli import build_facts_cli
from ...facts_cli.cli import check_caller_role
from ...facts_cli.commands import cmd_check, cmd_groom, cmd_judge, cmd_settle
from ...facts_cli.models import load_register
from ...facts_cli.types import (
    CallerRole,
    CheckAction,
    CheckInput,
    CheckOutput,
    ClaimState,
    FactState,
    FactsWorkspace,
    GroomInput,
    GroomOutput,
    GroomVerdictInput,
    JudgeInput,
    JudgeOutput,
    SettleInput,
    SettleOutcome,
    SettleOutput,
    VerdictKind,
)
from .records import BASE_SHA_STATE_KEY, FACTS_BASE_BRANCH_STATE_KEY, FACTS_BASE_SHA_STATE_KEY, PRODUCT_SLUG_STATE_KEY

__all__ = [
    "DerivedLaunchArtifacts",
    "DerivedLaunchConfig",
    "DerivedMergeDecision",
    "FACTS_BASE_BRANCH_STATE_KEY",
    "FACTS_BASE_SHA_STATE_KEY",
    "FACTS_CLI_ATTACHMENT_NAME",
    "FACTS_SANDBOX_SCRIPT_PATH",
    "PRODUCT_SLUG_STATE_KEY",
    "RepositoryCloneSpec",
    "build_derived_launch_artifacts",
    "build_standalone_facts_bytes",
    "run_independent_facts_judge",
    "settle_derived_pull_request_in_python",
]

FACTS_CLI_ATTACHMENT_NAME = "facts"
FACTS_SANDBOX_SCRIPT_PATH = "/opt/posthog/scripts/facts"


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


def _sandbox_checkout_dir(repository: str) -> str:
    return f"/tmp/workspace/repos/{repository.strip('/').lower()}"


def build_standalone_facts_bytes() -> bytes:
    source_dir = Path(build_facts_cli.__file__).resolve().parent
    yaml_dir = Path(yaml.__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp, "facts")
        build_facts_cli.build_bundle(source_dir=source_dir, yaml_source=yaml_dir, output=out_path)
        return out_path.read_bytes()


def build_derived_launch_artifacts(config: DerivedLaunchConfig) -> DerivedLaunchArtifacts:
    bundle_bytes = build_standalone_facts_bytes()
    docs_dir = _sandbox_checkout_dir(config.docs_repository)
    facts_dir = _sandbox_checkout_dir(config.facts_repository)
    source_dir = _sandbox_checkout_dir(config.source_repository)

    internal_env = {
        "FACTS_ROLE": CallerRole.WRITER.value,
        "FACTS_RUN_ID": config.run_id,
        "FACTS_PRODUCT": config.product_slug,
        "FACTS_BRANCH": config.facts_branch,
        "KW_PRODUCT_SLUG": config.product_slug,
        "DOCS_REPO_DIR": docs_dir,
        "FACTS_REPO_DIR": facts_dir,
        "SOURCE_REPO_DIR": source_dir,
    }
    clone_specs = (
        RepositoryCloneSpec(
            repository=config.docs_repository,
            commit_sha=config.docs_base_sha,
            shallow=True,
            blobless=False,
        ),
        RepositoryCloneSpec(
            repository=config.facts_repository,
            commit_sha=config.facts_base_sha,
            branch=config.facts_branch,
            shallow=True,
            blobless=False,
        ),
        RepositoryCloneSpec(
            repository=config.source_repository,
            commit_sha=config.source_commit_sha,
            shallow=True,
            blobless=True,
        ),
    )
    extra_run_state: dict[str, object] = {
        "overlap_clone_boot_enabled": False,
        "fail_on_any_clone_failure": True,
        "internal_sandbox_env": internal_env,
        "repository_clone_specs": [
            {
                "repository": spec.repository,
                "commit_sha": spec.commit_sha,
                "branch": spec.branch,
                "shallow": spec.shallow,
                "blobless": spec.blobless,
            }
            for spec in clone_specs
        ],
    }
    state_entries: dict[str, object] = {
        PRODUCT_SLUG_STATE_KEY: config.product_slug,
        FACTS_BASE_SHA_STATE_KEY: config.facts_base_sha,
        FACTS_BASE_BRANCH_STATE_KEY: config.facts_branch,
        BASE_SHA_STATE_KEY: config.docs_base_sha,
    }
    prompt_section = (
        f"Use the attached `{FACTS_CLI_ATTACHMENT_NAME}` CLI (also on PATH at `{FACTS_SANDBOX_SCRIPT_PATH}`) "
        f"for product `{config.product_slug}` with `FACTS_RUN_ID={config.run_id}`. "
        "Run `facts export --out .git/facts-change.json` and upload `facts-change.json` when finished."
    )
    return DerivedLaunchArtifacts(
        bundle_bytes=bundle_bytes,
        internal_sandbox_env=internal_env,
        clone_specs=clone_specs,
        extra_run_state=extra_run_state,
        state_entries=state_entries,
        prompt_section=prompt_section,
    )


def run_independent_facts_judge(
    *,
    workspace: FactsWorkspace,
    check_input: CheckInput,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
) -> DerivedMergeDecision:
    role = workspace.role or CallerRole.JUDGE
    check_caller_role(role, "check")
    check_out = cmd_check(workspace, check_input)

    if check_out.action == CheckAction.NOOP:
        return DerivedMergeDecision(
            action=CheckAction.NOOP,
            needs_writer=False,
            needs_facts_publish=False,
            product_slug=check_input.product,
            check_output=check_out,
            llm_calls=0,
        )
    if check_out.action == CheckAction.TIP_BUMP_ONLY:
        return DerivedMergeDecision(
            action=CheckAction.TIP_BUMP_ONLY,
            needs_writer=False,
            needs_facts_publish=True,
            product_slug=check_input.product,
            check_output=check_out,
            llm_calls=0,
        )

    judge_outputs: list[JudgeOutput] = []
    groom_outputs: list[GroomOutput] = []
    llm_calls = 0

    if check_out.claims.stale and claim_evaluator is not None:
        check_caller_role(role, "judge")
        reg = load_register(workspace.facts_dir, check_input.product)
        for cid in check_out.claims.stale:
            claim = reg.claims.get(cid)
            verdict, reason = claim_evaluator(cid, claim.text if claim else "")
            llm_calls += 1
            judge_outputs.append(
                cmd_judge(
                    workspace,
                    JudgeInput(
                        product=check_input.product,
                        claim_id=cid,
                        verdict=verdict,
                        reason=reason,
                    ),
                )
            )

    if check_out.claims.unverified_human and groom_evaluator is not None:
        check_caller_role(role, "groom")
        reg = load_register(workspace.facts_dir, check_input.product)
        for cid in check_out.claims.unverified_human:
            claim = reg.claims.get(cid)
            verdict, reason = groom_evaluator(cid, claim.text if claim else "")
            llm_calls += 1
            out = cmd_groom(
                workspace,
                GroomInput(
                    product=check_input.product,
                    verdicts=(GroomVerdictInput(claim_id=cid, verdict=verdict, reason=reason),),
                    batch=False,
                ),
            )
            if isinstance(out, GroomOutput):
                groom_outputs.append(out)

    final_reg = load_register(workspace.facts_dir, check_input.product)
    has_contradicted = any(c.state == ClaimState.CONTRADICTED for c in final_reg.claims.values())
    has_dirty_facts = any(f.state in (FactState.STALE, FactState.GONE) for f in final_reg.facts.values())
    needs_writer = bool(has_contradicted or has_dirty_facts or check_out.unmapped_files)
    needs_facts_publish = bool(
        needs_writer or check_out.tip_bumped > 0 or any(j.refreshed_facts for j in judge_outputs) or groom_outputs
    )
    return DerivedMergeDecision(
        action=check_out.action,
        needs_writer=needs_writer,
        needs_facts_publish=needs_facts_publish,
        product_slug=check_input.product,
        check_output=check_out,
        judge_outputs=tuple(judge_outputs),
        groom_outputs=tuple(groom_outputs),
        llm_calls=llm_calls,
    )


def settle_derived_pull_request_in_python(
    *,
    workspace: FactsWorkspace,
    product: str,
    run_id: str,
    pr_number: int,
    merged: bool,
    staged_path: Path,
) -> SettleOutput:
    role = workspace.role or CallerRole.SERVER
    check_caller_role(role, "settle")
    outcome = SettleOutcome.MERGED if merged else SettleOutcome.CLOSED
    return cmd_settle(
        workspace,
        SettleInput(
            product=product,
            run_id=run_id,
            pr_number=pr_number,
            outcome=outcome,
            staged_path=staged_path,
        ),
    )
