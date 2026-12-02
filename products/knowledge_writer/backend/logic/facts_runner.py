"""Temporal and sandbox wiring for independent Judge, Writer zipapp injection, and two-repo publishing."""

from __future__ import annotations

import re
import hashlib
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import yaml

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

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
from ..settings import WriterSettings
from .docs_pages import extra_pages
from .facts_guard import (
    FactsChangeManifest,
    FactsChangeRefused,
    facts_change_artifact,
    guard_facts_change,
    parse_facts_change,
)
from .records import (
    BASE_SHA_STATE_KEY,
    DOCS_CONTENT_ROOT_STATE_KEY,
    FACTS_BASE_BRANCH_STATE_KEY,
    FACTS_BASE_SHA_STATE_KEY,
    FACTS_HEAD_BRANCH_STATE_KEY,
    FACTS_PULL_REQUEST_STATE_KEY,
    FACTS_RELAUNCH_COUNT_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    PUBLISH_STAGE_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    DocsRequest,
    WriterPullRequest,
    pull_request_json,
    stored_request,
    stored_source_change,
)
from .server_commit import LARGE_BLOB_THRESHOLD_BYTES, DocsCommitFailed, build_commit, publish_ref
from .writer_change import (
    WriterChange,
    WriterChangeRefused,
    docs_folders_of,
    parse_writer_change,
    writer_change_artifact,
)

__all__ = [
    "COMPANION_PR_END",
    "COMPANION_PR_START",
    "DerivedLaunchArtifacts",
    "DerivedLaunchConfig",
    "DerivedMergeDecision",
    "FACTS_BASE_BRANCH_STATE_KEY",
    "FACTS_BASE_SHA_STATE_KEY",
    "FACTS_CLI_ATTACHMENT_NAME",
    "FACTS_HEAD_BRANCH_STATE_KEY",
    "FACTS_PULL_REQUEST_STATE_KEY",
    "FACTS_RELAUNCH_COUNT_STATE_KEY",
    "FACTS_SANDBOX_SCRIPT_PATH",
    "LARGE_BLOB_THRESHOLD_BYTES",
    "MAX_FACTS_BASE_RELAUNCHES",
    "PRODUCT_SLUG_STATE_KEY",
    "PUBLISH_STAGE_STATE_KEY",
    "RepositoryCloneSpec",
    "STAGED_FACTS_CHANGE_STATE_KEY",
    "TwoRepoPublishResult",
    "build_derived_launch_artifacts",
    "build_standalone_facts_bytes",
    "publish_two_repo_change",
    "run_independent_facts_judge",
    "settle_derived_pull_request_in_python",
]

FACTS_CLI_ATTACHMENT_NAME = "facts"
FACTS_SANDBOX_SCRIPT_PATH = "/opt/posthog/scripts/facts"

COMPANION_PR_START = "<!-- knowledge-writer-companion -->"
COMPANION_PR_END = "<!-- /knowledge-writer-companion -->"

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
    run_token = hashlib.sha256(config.dedupe_id.encode("utf-8")).hexdigest()[:12]
    facts_head_branch = f"knowledge-writer/facts-{config.product_slug}-{run_token}"
    docs_head_branch = f"knowledge-writer/docs-{run_token}"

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
        FACTS_HEAD_BRANCH_STATE_KEY: facts_head_branch,
        HEAD_BRANCH_STATE_KEY: docs_head_branch,
        BASE_SHA_STATE_KEY: config.docs_base_sha,
        PUBLISH_STAGE_STATE_KEY: "queued",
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


def _set_task_state(task_id: UUID, team_id: int, key: str, value: object) -> None:
    tasks_facade.update_task_state_entry(task_id, team_id, key, lambda _cur: (value, None))


def _companion_block(label: str, url: str) -> str:
    return f"{COMPANION_PR_START}\n- {label}: {url}\n{COMPANION_PR_END}"


def _read_manifest_artifacts(
    run: TaskRunDTO,
    team_id: int,
) -> tuple[FactsChangeManifest | None, WriterChange | None]:
    f_art = facts_change_artifact(run.artifacts)
    facts_manifest: FactsChangeManifest | None = None
    if f_art is not None:
        raw_facts, _, err = tasks_facade.read_task_run_artifact(
            run.id, run.task_id, team_id, storage_path=f_art["storage_path"]
        )
        if raw_facts is None:
            raise DocsCommitFailed(f"knowledge writer could not read facts-change.json: {err}")
        facts_manifest = parse_facts_change(raw_facts)

    w_art = writer_change_artifact(run.artifacts)
    writer_change: WriterChange | None = None
    if w_art is not None:
        raw_writer, _, err = tasks_facade.read_task_run_artifact(
            run.id, run.task_id, team_id, storage_path=w_art["storage_path"]
        )
        if raw_writer is None:
            raise DocsCommitFailed(f"knowledge writer could not read writer-change.json: {err}")
        writer_change = parse_writer_change(raw_writer)
    return facts_manifest, writer_change


def _prefix_from_facts_tree(tree_texts: Mapping[str, str | None], product_slug: str) -> str:
    raw_codes = tree_texts.get(f"facts/data/{product_slug}.codes.yml")
    if raw_codes:
        loaded = yaml.safe_load(raw_codes)
        if isinstance(loaded, dict) and isinstance(loaded.get("tool"), str):
            return str(loaded["tool"])
    raw_tool = tree_texts.get(f"facts/outline/{product_slug}/tool.yml")
    if raw_tool:
        loaded_tool = yaml.safe_load(raw_tool)
        if isinstance(loaded_tool, dict):
            tool_obj = loaded_tool.get("tool")
            if isinstance(tool_obj, dict) and isinstance(tool_obj.get("code"), str):
                return str(tool_obj["code"])
    return re.sub(r"[^A-Z0-9]+", "", product_slug.upper()) or "FACT"


def _open_or_adopt_repo_pr(
    github: GitHubIntegration,
    repository: str,
    *,
    title: str,
    body: str,
    head_branch: str,
    base_branch: str | None = None,
    draft: bool,
) -> WriterPullRequest | int | None:
    created = github.create_pull_request(
        repository.split("/", 1)[1],
        title=title[:255],
        body=body,
        head_branch=head_branch,
        base_branch=base_branch,
        draft=draft,
    )
    if created.get("success"):
        return WriterPullRequest(
            number=int(created["pr_number"]),
            url=str(created["pr_url"]),
            head_branch=head_branch,
        )
    if created.get("status_code") == 422:
        listed = github.get_open_pull_request_for_head(repository, head_branch)
        if isinstance(listed, dict) and isinstance(listed.get("url"), str):
            return WriterPullRequest(
                number=int(listed["number"]),
                url=str(listed["url"]),
                head_branch=head_branch,
            )
    status = created.get("status_code")
    return int(status) if isinstance(status, int) else 500


def _patch_companion_link_on_facts_pr(
    github: GitHubIntegration,
    facts_repository: str,
    facts_pr: WriterPullRequest,
    docs_pr_url: str,
) -> None:
    get_resp = github.api_request(
        "GET",
        f"/repos/{facts_repository}/pulls/{facts_pr.number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
    )
    existing_body = ""
    if get_resp.status_code == 200 and isinstance(get_resp.json(), dict):
        existing_body = str(get_resp.json().get("body") or "")
    companion = _companion_block("Companion docs PR", docs_pr_url)
    updated_body = f"{existing_body.rstrip()}\n\n{companion}" if existing_body else companion
    github.api_request(
        "PATCH",
        f"/repos/{facts_repository}/pulls/{facts_pr.number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        json_body={"body": updated_body},
    )


def publish_two_repo_change(
    run: TaskRunDTO,
    *,
    team_id: int,
    writer: WriterSettings,
    facts_repository: str,
    is_final_attempt: bool = True,
) -> TwoRepoPublishResult:
    from . import pull_requests as pr_logic  # noqa: PLC0415 - shared helpers without circular import at module load

    task_id = run.task_id
    request: DocsRequest = stored_request(tasks_facade.read_task_state_entry(task_id, team_id, REQUEST_STATE_KEY))
    source_change = stored_source_change(tasks_facade.read_task_state_entry(task_id, team_id, SOURCE_CHANGE_STATE_KEY))

    product_slug = str(tasks_facade.read_task_state_entry(task_id, team_id, PRODUCT_SLUG_STATE_KEY) or "")
    facts_base_sha = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_BASE_SHA_STATE_KEY)
    stored_facts_branch = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_BASE_BRANCH_STATE_KEY)
    facts_base_branch = (
        str(stored_facts_branch)
        if isinstance(stored_facts_branch, str) and stored_facts_branch
        else writer.facts_branch
    )
    facts_head_branch = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_HEAD_BRANCH_STATE_KEY)
    docs_base_sha = tasks_facade.read_task_state_entry(task_id, team_id, BASE_SHA_STATE_KEY)
    docs_head_branch = tasks_facade.read_task_state_entry(task_id, team_id, HEAD_BRANCH_STATE_KEY)

    if not product_slug or not isinstance(facts_base_sha, str) or not isinstance(facts_head_branch, str):
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "base_not_recorded")
        return TwoRepoPublishResult(stage="refused", refusal="base_not_recorded")

    facts_github = pr_logic.docs_github(team_id, facts_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    docs_gh = pr_logic.docs_github(team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if facts_github is None or docs_gh is None:
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "failed")
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "no_github_integration")
        return TwoRepoPublishResult(stage="failed", refusal="no_github_integration")

    _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "queued")
    try:
        facts_manifest, writer_change = _read_manifest_artifacts(run, team_id)
    except (FactsChangeRefused, WriterChangeRefused) as refused:
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, refused.reason)
        return TwoRepoPublishResult(stage="refused", refusal=refused.reason)

    if facts_manifest is None:
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "no_facts_change")
        return TwoRepoPublishResult(stage="refused", refusal="no_facts_change")

    lookup_paths = set(facts_manifest.paths) | {
        f"facts/data/{product_slug}.codes.yml",
        f"facts/data/{product_slug}.docsmap.json",
        f"facts/outline/{product_slug}/tool.yml",
    }
    facts_tree = pr_logic.base_tree(facts_github, facts_repository, facts_base_sha, frozenset(lookup_paths))
    raw_tool_yml = facts_tree.texts.get(f"facts/outline/{product_slug}/tool.yml")
    if raw_tool_yml:
        parsed_tool = yaml.safe_load(raw_tool_yml)
        chapters = parsed_tool.get("chapters") if isinstance(parsed_tool, dict) else None
        if isinstance(chapters, list) and chapters:
            chapter_paths = {f"facts/outline/{product_slug}/{ch}.yml" for ch in chapters if isinstance(ch, str)}
            if not chapter_paths <= lookup_paths:
                facts_tree = pr_logic.base_tree(
                    facts_github,
                    facts_repository,
                    facts_base_sha,
                    frozenset(lookup_paths | chapter_paths),
                )
    prefix = _prefix_from_facts_tree(facts_tree.texts, product_slug)
    try:
        guard_facts_change(
            facts_manifest,
            expected_product=product_slug,
            product_prefix=prefix,
            tree=facts_tree,
            has_writer_change=writer_change is not None,
        )
    except FactsChangeRefused as refused:
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, refused.reason)
        return TwoRepoPublishResult(stage="refused", refusal=refused.reason)

    docs_flags: pr_logic.DraftFlags | None = None
    if writer_change is not None:
        if not isinstance(docs_base_sha, str) or not isinstance(docs_head_branch, str):
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
            _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "base_not_recorded")
            return TwoRepoPublishResult(stage="refused", refusal="base_not_recorded")
        d_tree = pr_logic.base_tree(docs_gh, writer.docs_repository, docs_base_sha, writer_change.paths)
        try:
            changed_docs = pr_logic.changed_files_for(writer_change, d_tree)
        except WriterChangeRefused as refused:
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
            _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, refused.reason)
            return TwoRepoPublishResult(stage="refused", refusal=refused.reason)
        if changed_docs is None:
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
            _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "unsafe_base_entry")
            return TwoRepoPublishResult(stage="refused", refusal="unsafe_base_entry")
        d_folders = docs_folders_of(
            writer, tasks_facade.read_task_state_entry(task_id, team_id, DOCS_CONTENT_ROOT_STATE_KEY)
        )
        pub_check = pr_logic.publication_check(
            changed_docs,
            d_folders,
            writer.docs_repository,
            d_tree.texts,
            pr_logic.head_texts(writer_change),
        )
        if pub_check.refusal is not None:
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
            _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, pub_check.refusal)
            return TwoRepoPublishResult(stage="refused", refusal=pub_check.refusal)
        grounding = pr_logic.ground_draft(
            pr_logic.source_github(team_id, source_change, writer.docs_repository),
            source_change,
            changed_docs,
        )
        docs_flags = pr_logic.DraftFlags(
            grounding=grounding,
            extra_pages=extra_pages(changed_docs, d_folders, pr_logic.routed_page_keys(task_id, team_id)),
            companion_flags=pub_check.flags,
            rules_flags=pub_check.rules_flags,
            unrun_enforcers=writer_change.unrun_enforcers,
        )

    team_obj = pr_logic.Team.objects.get(id=team_id)
    if pr_logic.open_pull_requests_flag_state(team_obj) is not True:
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, pr_logic.OPEN_PULL_REQUESTS_OFF)
        return TwoRepoPublishResult(stage="refused", refusal=pr_logic.OPEN_PULL_REQUESTS_OFF)
    if pr_logic.author_opt_in_state(source_change.author_login) is not True:
        _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, pr_logic.AUTHOR_NOT_OPTED_IN)
        return TwoRepoPublishResult(stage="refused", refusal=pr_logic.AUTHOR_NOT_OPTED_IN)

    stored_facts_pr = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_PULL_REQUEST_STATE_KEY)
    if isinstance(stored_facts_pr, dict):
        facts_pr = pull_request_json.validate_python(stored_facts_pr)
    else:
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "publishing_facts")
        facts_writer_change = WriterChange(
            written=facts_manifest.written,
            deleted=facts_manifest.deleted,
            patches=facts_manifest.patches,
        )
        f_commit = build_commit(
            facts_github,
            facts_repository,
            facts_writer_change,
            facts_base_sha,
            message=f"facts({product_slug}): update for {request.source_url}"[:255],
        )
        if not publish_ref(facts_github, facts_repository, facts_head_branch, f_commit):
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "refused")
            _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, "branch_moved")
            return TwoRepoPublishResult(stage="refused", refusal="branch_moved")
        f_body = (
            f"Derived-knowledge update for {request.source_url}.\n\n{pr_logic.link_back_block([request.source_url])}"
        )
        opened_facts = _open_or_adopt_repo_pr(
            facts_github,
            facts_repository,
            title=f"facts({product_slug}): update for {request.source_url}",
            body=f_body,
            head_branch=facts_head_branch,
            base_branch=facts_base_branch,
            draft=False,
        )
        if not isinstance(opened_facts, WriterPullRequest):
            if not is_final_attempt:
                raise pr_logic.WriterPullRequestFailed(f"context-mill PR failed: {opened_facts}")
            _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "failed")
            return TwoRepoPublishResult(stage="failed")
        facts_pr = opened_facts
        _set_task_state(
            task_id,
            team_id,
            FACTS_PULL_REQUEST_STATE_KEY,
            pull_request_json.dump_python(facts_pr, mode="json"),
        )

    if writer_change is None or docs_flags is None:
        pr_logic.request_author_review(facts_github, facts_repository, facts_pr.number, source_change.author_login)
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "published")
        return TwoRepoPublishResult(stage="published", facts_pull_request=facts_pr)

    assert isinstance(docs_base_sha, str) and isinstance(docs_head_branch, str)
    _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "publishing_docs")
    d_commit = build_commit(
        docs_gh,
        writer.docs_repository,
        writer_change,
        docs_base_sha,
        message=f"docs: update for {request.source_url}"[:255],
    )
    if not publish_ref(docs_gh, writer.docs_repository, docs_head_branch, d_commit):
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "partial_failed")
        return TwoRepoPublishResult(stage="partial_failed", facts_pull_request=facts_pr)

    base_docs_body = pr_logic.pull_request_body(request, docs_flags)
    companion_facts_block = _companion_block("Companion derived-knowledge PR", facts_pr.url)
    docs_body = f"{base_docs_body}\n\n{companion_facts_block}"
    opened_docs = _open_or_adopt_repo_pr(
        docs_gh,
        writer.docs_repository,
        title=f"docs: update for {request.source_url}",
        body=docs_body,
        head_branch=docs_head_branch,
        draft=not docs_flags.is_ready_for_review,
    )
    if not isinstance(opened_docs, WriterPullRequest):
        if not is_final_attempt:
            raise pr_logic.WriterPullRequestFailed(f"posthog.com PR failed: {opened_docs}")
        _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "partial_failed")
        return TwoRepoPublishResult(stage="partial_failed", facts_pull_request=facts_pr)

    docs_pr = replace(opened_docs, is_review_pending=False)
    _set_task_state(
        task_id,
        team_id,
        PULL_REQUEST_STATE_KEY,
        pull_request_json.dump_python(docs_pr, mode="json"),
    )
    _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "cross_linking")
    _patch_companion_link_on_facts_pr(facts_github, facts_repository, facts_pr, docs_pr.url)
    pr_logic.request_author_review(facts_github, facts_repository, facts_pr.number, source_change.author_login)
    pr_logic.request_author_review(docs_gh, writer.docs_repository, docs_pr.number, source_change.author_login)
    _set_task_state(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, None)
    _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, "published")
    return TwoRepoPublishResult(
        stage="published",
        facts_pull_request=facts_pr,
        docs_pull_request=docs_pr,
    )
