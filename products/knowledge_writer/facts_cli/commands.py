"""Command handlers implementing the 11 `facts` CLI subcommands."""

from __future__ import annotations

import re
import base64
import tempfile
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .models import (
    FactsRegister,
    detect_code_comment_conflict,
    dump_staged_change,
    format_leaf_key,
    load_register,
    load_staged_change,
    mint_claim_id,
    mint_fact_code,
    normalize_repo_key,
    resolve_claim_id,
    resolve_facts_root,
    retire_fact_code,
    save_register,
)
from .tools import (
    FactsSearchIndex,
    classify_pin,
    compute_impact,
    inspect_feature_flag_gate,
    is_excluded_source_path,
    is_internal_execution_path,
    reconcile_human_mdx,
    slice_symbol,
    split_mdx,
)
from .types import (
    BindBatchOutput,
    BindDraftInput,
    BindInput,
    BindOutput,
    CheckAction,
    CheckClaimsDelta,
    CheckFactRef,
    CheckFactsDelta,
    CheckInput,
    CheckOutput,
    Claim,
    ClaimState,
    EditBatchOutput,
    EditDraftInput,
    EditInput,
    EditOutput,
    ExportInput,
    ExportOutput,
    Fact,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    GroomBatchOutput,
    GroomInput,
    GroomOutput,
    ImpactInput,
    ImpactOutput,
    JudgeInput,
    JudgeOutput,
    Pin,
    PinDeltaKind,
    PinSpec,
    ProposeBatchOutput,
    ProposeDraftInput,
    ProposeInput,
    ProposeOutput,
    QueryInput,
    QueryMatch,
    QueryOutput,
    RetiredTombstone,
    RetireInput,
    RetireOutput,
    SettleClaimTransition,
    SettledRunRecord,
    SettleFactTransition,
    SettleInput,
    SettleOutcome,
    SettleOutput,
    StagedClaimBinding,
    StagedClaimSnapshot,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
    StagedFilePatch,
    VerdictKind,
    VerifiedQuoteEntry,
)

DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
_UTC = timezone.utc  # noqa: UP017 - standalone zipapp supports macOS /usr/bin/python3 (3.9)

_JUDGE_ALLOWED_STATES: frozenset[ClaimState] = frozenset(
    {
        ClaimState.STALE,
        ClaimState.FRESH,
        ClaimState.CONTRADICTED,
        ClaimState.PROSE_BACKED,
    }
)
_GROOM_ALLOWED_STATES: frozenset[ClaimState] = frozenset({ClaimState.UNVERIFIED_HUMAN})
_EDIT_ALLOWED_STATES: frozenset[FactState] = frozenset(
    {
        FactState.RECHECK,
        FactState.STALE,
        FactState.UPDATING,
    }
)


def _today_utc_iso() -> str:
    return datetime.now(_UTC).date().isoformat()


def _source_dir_for_repo(workspace: FactsWorkspace, repo: str) -> Path | None:
    if repo in workspace.source_dirs:
        return workspace.source_dirs[repo]
    short = repo.rsplit("/", 1)[-1]
    if short in workspace.source_dirs:
        return workspace.source_dirs[short]
    norm = normalize_repo_key(repo)
    if norm in workspace.source_dirs:
        return workspace.source_dirs[norm]
    return None


def _is_docs_repo(repo: str) -> bool:
    norm = repo.lower().strip()
    return norm in ("docs", "posthog.com", "posthog-com") or norm.endswith(("/docs", "/posthog.com"))


def _primary_source_repo_key(register: FactsRegister) -> str | None:
    if "posthog" in register.repos:
        return "posthog"
    return next((k for k in register.repos if not _is_docs_repo(k)), None)


def _is_path_in_scope(repo: str, path: str, register: FactsRegister) -> bool:
    if register.scope is None or not register.scope.repo_prefixes:
        return True
    short_repo = repo.rsplit("/", 1)[-1]
    norm_repo = normalize_repo_key(repo)
    prefixes = (
        register.scope.repo_prefixes.get(repo)
        or register.scope.repo_prefixes.get(short_repo)
        or register.scope.repo_prefixes.get(norm_repo)
    )
    if not prefixes:
        return True
    norm = path.lstrip("/")
    return any(norm == pref or norm.startswith(pref) for pref in prefixes)


def _parse_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    for line in diff_text.splitlines():
        match = DIFF_HEADER_RE.match(line.strip())
        if match is not None:
            for grp in (match.group(1), match.group(2)):
                if grp != "/dev/null" and grp not in paths:
                    paths.append(grp)
    return paths


def _collect_repo_files(source_dir: Path | None) -> dict[str, str]:
    if source_dir is None or not source_dir.is_dir():
        return {}
    collected: dict[str, str] = {}
    for file_path in source_dir.rglob("*"):
        if not file_path.is_file() or ".git" in file_path.parts:
            continue
        rel = file_path.relative_to(source_dir).as_posix()
        try:
            collected[rel] = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return collected


def _check_docs_repository(
    workspace: FactsWorkspace,
    register: FactsRegister,
    repo: str,
    commit: str,
) -> CheckOutput:
    by_page: dict[str, list[Claim]] = {}
    for claim in register.claims.values():
        by_page.setdefault(claim.page, []).append(claim)

    unverified_human: list[str] = []
    for page, page_claims in sorted(by_page.items()):
        mdx_path = workspace.docs_dir / page
        next_pieces = split_mdx(page, mdx_path.read_text(encoding="utf-8")) if mdx_path.is_file() else ()
        rec = reconcile_human_mdx(page_claims, next_pieces, docs_commit=commit)
        for retired_id in rec.retired_claim_ids:
            register.claims.pop(retired_id, None)
        for updated_claim in rec.reconciled_claims:
            register.claims[updated_claim.claim_id] = updated_claim
            if updated_claim.state == ClaimState.UNVERIFIED_HUMAN:
                unverified_human.append(updated_claim.claim_id)

    repo_key = normalize_repo_key(repo, register.repos)
    register.repos[repo_key] = commit
    save_register(workspace.facts_dir, register)
    action = CheckAction.TRIAGE if unverified_human else CheckAction.NOOP
    return CheckOutput(
        action=action,
        tip_bumped=0,
        facts=CheckFactsDelta(),
        claims=CheckClaimsDelta(stale=(), unverified_human=tuple(unverified_human)),
        unmapped_files=(),
    )


def _mark_claims_stale_for_fact(register: FactsRegister, fact_code: str, stale_ids: list[str]) -> None:
    for cid, claim in list(register.claims.items()):
        if fact_code not in claim.codes:
            continue
        if claim.state == ClaimState.FRESH:
            register.claims[cid] = replace(claim, state=ClaimState.STALE, prev_state=ClaimState.FRESH)
        if register.claims[cid].state == ClaimState.STALE and cid not in stale_ids:
            stale_ids.append(cid)


def _evaluate_fact_pins(
    register: FactsRegister,
    fact: Fact,
    *,
    short_repo: str,
    commit: str,
    touched_set: set[str],
    has_diff: bool,
    source_dir: Path | None,
    repo_files: dict[str, str],
) -> tuple[int, tuple[PinDeltaKind, CheckFactRef] | None]:
    bumped = 0
    new_pins: list[Pin] = []
    worst_kind: PinDeltaKind | None = None
    worst_ref: CheckFactRef | None = None

    for pin in fact.pins:
        pin_short = normalize_repo_key(pin.repo, register.repos)
        if pin_short != short_repo or (has_diff and pin.path not in touched_set):
            new_pins.append(pin)
            continue
        file_path = source_dir / pin.path if source_dir is not None else None
        file_text = file_path.read_text(encoding="utf-8") if file_path and file_path.is_file() else None
        cls = classify_pin(pin, head_commit=commit, file_text=file_text, repo_files=repo_files)
        ref = CheckFactRef(code=fact.code, repo=pin.repo, path=pin.path, symbol=pin.symbol)
        if cls.kind == PinDeltaKind.SAME and cls.updated_pin is not None:
            if pin.commit != commit:
                bumped += 1
            new_pins.append(cls.updated_pin)
        elif cls.kind == PinDeltaKind.RELOCATED and cls.updated_pin is not None:
            new_pins.append(cls.updated_pin)
            worst_kind = worst_kind or PinDeltaKind.RELOCATED
            worst_ref = worst_ref or CheckFactRef(
                code=fact.code,
                repo=pin.repo,
                path=cls.updated_pin.path,
                symbol=pin.symbol,
            )
        else:
            new_pins.append(pin)
            worst_kind = cls.kind
            worst_ref = ref

    next_state = fact.state
    if worst_kind == PinDeltaKind.RECHECK:
        next_state = FactState.RECHECK
    elif worst_kind == PinDeltaKind.STALE:
        next_state = FactState.STALE
    elif worst_kind == PinDeltaKind.GONE:
        next_state = FactState.GONE
    elif worst_kind == PinDeltaKind.RELOCATED:
        next_state = FactState.FRESH

    register.facts[fact.code] = replace(
        fact,
        state=next_state,
        pins=tuple(new_pins),
        prev_state=fact.state if next_state != fact.state else fact.prev_state,
    )
    delta_pair = (worst_kind, worst_ref) if worst_kind is not None and worst_ref is not None else None
    return bumped, delta_pair


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    register = load_register(workspace.facts_dir, payload.product)
    repo = payload.repo or _primary_source_repo_key(register) or "posthog"
    repo_key = normalize_repo_key(repo, register.repos)
    commit = payload.commit or register.repos.get(repo_key, "HEAD")

    if _is_docs_repo(repo):
        return _check_docs_repository(workspace, register, repo, commit)

    diff_text = payload.diff_path.read_text(encoding="utf-8") if payload.diff_path is not None else ""
    diff_paths = _parse_diff_paths(diff_text)
    excl_patterns = register.scope.excluded_patterns if register.scope else ()

    if diff_paths:
        scoped_paths = [p for p in diff_paths if _is_path_in_scope(repo, p, register)]
        active_paths = [p for p in scoped_paths if not is_excluded_source_path(repo, p, excl_patterns)]
        if not active_paths or inspect_feature_flag_gate(payload.title, diff_text).is_deferred_unreleased:
            return CheckOutput(
                action=CheckAction.NOOP,
                tip_bumped=0,
                facts=CheckFactsDelta(),
                claims=CheckClaimsDelta(),
            )
    else:
        active_paths = []

    source_dir = _source_dir_for_repo(workspace, repo)
    repo_files = _collect_repo_files(source_dir)
    touched_set = set(active_paths)

    recheck_refs: list[CheckFactRef] = []
    stale_refs: list[CheckFactRef] = []
    gone_refs: list[CheckFactRef] = []
    relocated_refs: list[CheckFactRef] = []
    stale_claims: list[str] = []
    tip_bumped = 0

    for code in sorted(register.facts):
        fact = register.facts[code]
        if fact.state in (FactState.RETIRED, FactState.PROPOSED):
            continue
        bumped, delta_pair = _evaluate_fact_pins(
            register,
            fact,
            short_repo=repo_key,
            commit=commit,
            touched_set=touched_set,
            has_diff=bool(diff_paths),
            source_dir=source_dir,
            repo_files=repo_files,
        )
        tip_bumped += bumped
        if delta_pair is None:
            continue
        kind, ref = delta_pair
        if kind == PinDeltaKind.RECHECK:
            recheck_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.STALE:
            stale_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.GONE:
            gone_refs.append(ref)
            _mark_claims_stale_for_fact(register, code, stale_claims)
        elif kind == PinDeltaKind.RELOCATED:
            relocated_refs.append(ref)

    pinned_paths = {
        pin.path
        for f in register.facts.values()
        for pin in f.pins
        if normalize_repo_key(pin.repo, register.repos) == repo_key
    }
    unmapped = tuple(
        p for p in active_paths if p not in pinned_paths and source_dir is not None and (source_dir / p).is_file()
    )

    if recheck_refs or stale_refs or gone_refs or stale_claims or unmapped:
        action = CheckAction.TRIAGE
    elif tip_bumped > 0 or relocated_refs:
        action = CheckAction.TIP_BUMP_ONLY
    else:
        action = CheckAction.NOOP

    register.repos[repo_key] = commit
    save_register(workspace.facts_dir, register)
    return CheckOutput(
        action=action,
        tip_bumped=tip_bumped,
        facts=CheckFactsDelta(
            recheck=tuple(recheck_refs),
            stale=tuple(stale_refs),
            gone=tuple(gone_refs),
            relocated=tuple(relocated_refs),
        ),
        claims=CheckClaimsDelta(stale=tuple(stale_claims), unverified_human=()),
        unmapped_files=unmapped,
    )


def cmd_query(workspace: FactsWorkspace, payload: QueryInput) -> QueryOutput:
    register = load_register(workspace.facts_dir, payload.product)
    index = FactsSearchIndex.from_register(register)
    try:
        hits = index.search(
            payload.text,
            surfaces=payload.surfaces,
            states=payload.states,
            limit=payload.limit,
        )
    finally:
        index.close()
    matches = tuple(
        QueryMatch(
            code=f.code,
            state=f.state,
            surface=f.surface,
            summary=f.summary,
            flag=f.flag,
            pins=f.pins,
        )
        for f in hits
    )
    return QueryOutput(matches=matches)


def cmd_impact(workspace: FactsWorkspace, payload: ImpactInput) -> ImpactOutput:
    register = load_register(workspace.facts_dir, payload.product)
    return compute_impact(register, payload.codes)


def _try_promote_recheck_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    code: str,
) -> bool:
    fact = register.facts.get(code)
    if fact is None or fact.state != FactState.RECHECK:
        return False
    still_dirty = any(
        code in c.codes and c.state in (ClaimState.STALE, ClaimState.CONTRADICTED) for c in register.claims.values()
    )
    if still_dirty:
        return False

    refreshed_pins: list[Pin] = []
    for pin in fact.pins:
        s_dir = _source_dir_for_repo(workspace, pin.repo)
        f_path = s_dir / pin.path if s_dir is not None else None
        if f_path is None or not f_path.is_file():
            return False
        sliced = slice_symbol(pin.repo, pin.path, f_path.read_text(encoding="utf-8"), pin.symbol)
        if sliced is None or pin.quote not in sliced.text:
            return False
        rk = normalize_repo_key(pin.repo, register.repos)
        head_sha = register.repos.get(rk, pin.commit)
        refreshed_pins.append(
            Pin(
                repo=pin.repo,
                path=pin.path,
                symbol=pin.symbol,
                commit=head_sha,
                md5=sliced.md5,
                quote=pin.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
        )
    register.facts[code] = replace(
        fact,
        state=FactState.FRESH,
        pins=tuple(refreshed_pins),
        run_id=None,
        prev_state=None,
        prev_summary=None,
        prev_pins=(),
        replaced_by=None,
        retire_reason=None,
    )
    return True


def _apply_claim_verdict(
    register: FactsRegister,
    raw_claim_id: str,
    verdict: VerdictKind,
    reason: str,
    *,
    allowed_states: frozenset[ClaimState],
    command_name: str,
) -> tuple[Claim, ClaimState, ClaimState, str]:
    cid = resolve_claim_id(register, raw_claim_id)
    if cid is None:
        raise FactsValidationError(f"Unknown claim ID: {raw_claim_id}")
    claim = register.claims[cid]
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise FactsValidationError(f"`facts {command_name}` reason must be non-empty.")
    if claim.state not in allowed_states:
        raise FactsValidationError(f"Cannot `{command_name}` claim {claim.claim_id} in state {claim.state.value}.")
    prev_state = claim.state
    next_state = ClaimState.FRESH if verdict == VerdictKind.CLEAR else ClaimState.CONTRADICTED
    register.claims[cid] = replace(claim, state=next_state, prev_state=prev_state, reason=cleaned_reason)
    return claim, prev_state, next_state, cleaned_reason


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    register = load_register(workspace.facts_dir, payload.product)
    claim, prev_state, next_state, cleaned_reason = _apply_claim_verdict(
        register,
        payload.claim_id,
        payload.verdict,
        payload.reason,
        allowed_states=_JUDGE_ALLOWED_STATES,
        command_name="judge",
    )
    refreshed: list[str] = []
    if payload.verdict == VerdictKind.CLEAR:
        for code in claim.codes:
            if _try_promote_recheck_fact(workspace, register, code):
                refreshed.append(code)

    save_register(workspace.facts_dir, register)
    return JudgeOutput(
        claim_id=claim.claim_id,
        page=claim.page,
        prev_state=prev_state,
        state=next_state,
        refreshed_facts=tuple(refreshed),
        reason=cleaned_reason,
    )


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    register = load_register(workspace.facts_dir, payload.product)
    if not payload.verdicts:
        raise FactsValidationError("At least one groom verdict is required.")

    outputs: list[GroomOutput] = []
    for item in payload.verdicts:
        claim, prev_state, next_state, cleaned_reason = _apply_claim_verdict(
            register,
            item.claim_id,
            item.verdict,
            item.reason,
            allowed_states=_GROOM_ALLOWED_STATES,
            command_name="groom",
        )
        outputs.append(
            GroomOutput(
                claim_id=claim.claim_id,
                page=claim.page,
                prev_state=prev_state,
                state=next_state,
                reason=cleaned_reason,
            )
        )

    save_register(workspace.facts_dir, register)
    if payload.batch:
        return GroomBatchOutput(verdicts=tuple(outputs))
    return outputs[0]


def _ensure_staged_run(register: FactsRegister, run_id: str) -> StagedFactsChange:
    existing = register.staged_runs.get(run_id)
    if existing is not None:
        return existing
    primary_key = _primary_source_repo_key(register)
    src_slug = register.repo_slugs.get(primary_key) if primary_key else None
    src_sha = register.repos.get(primary_key) if primary_key else None
    created = StagedFactsChange(
        version=1,
        product=register.product,
        run_id=run_id,
        source_repository=src_slug,
        source_commit_sha=src_sha,
    )
    register.staged_runs[run_id] = created
    return created


def _verify_pin_specs(
    workspace: FactsWorkspace,
    register: FactsRegister,
    summary: str,
    specs: tuple[PinSpec, ...],
) -> tuple[Pin, ...]:
    if not specs:
        raise FactsValidationError("At least one --pin and --quote is required.")
    verified: list[Pin] = []
    for spec in specs:
        if not spec.quote.strip():
            raise FactsValidationError(f"Empty --quote for pin {spec.repo}:{spec.path}#{spec.symbol}")
        s_dir = _source_dir_for_repo(workspace, spec.repo)
        f_path = s_dir / spec.path if s_dir is not None else None
        if f_path is None or not f_path.is_file():
            raise FactsValidationError(f"Pinned source file not found at HEAD: {spec.path}")
        raw_text = f_path.read_text(encoding="utf-8")
        sliced = slice_symbol(spec.repo, spec.path, raw_text, spec.symbol)
        if sliced is None:
            raise FactsValidationError(f"Pinned symbol {spec.symbol!r} not found in {spec.path}")
        if spec.quote not in sliced.text:
            raise FactsValidationError(f"Quote {spec.quote!r} not found verbatim inside {spec.path}#{spec.symbol}")
        conflict = detect_code_comment_conflict(summary, spec.quote, sliced.text)
        if conflict is not None:
            raise FactsValidationError(conflict)
        rk = normalize_repo_key(spec.repo, register.repos)
        commit = register.repos.get(rk, "HEAD")
        verified.append(
            Pin(
                repo=spec.repo,
                path=spec.path,
                symbol=spec.symbol,
                commit=commit,
                md5=sliced.md5,
                quote=spec.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
        )
    return tuple(verified)


def _propose_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: ProposeDraftInput,
) -> ProposeOutput:
    verified_pins = _verify_pin_specs(workspace, register, draft.summary, draft.pins)
    code = mint_fact_code(register, draft.surface)
    first_pin = verified_pins[0]
    surf_low = draft.surface.lower()
    fact = Fact(
        code=code,
        state=FactState.PROPOSED,
        surface=surf_low,
        summary=draft.summary.strip(),
        pins=verified_pins,
        flag=draft.flag,
        kind="fact",
        run_id=run_id,
        internal_execution=is_internal_execution_path(first_pin.repo, first_pin.path),
        leaf_key=format_leaf_key(surf_low, first_pin, "fact"),
    )
    register.facts[code] = fact

    cur = _ensure_staged_run(register, run_id)
    proposal = StagedFactProposal(
        code=code,
        surface=fact.surface,
        summary=fact.summary,
        pins=verified_pins,
        flag=draft.flag,
    )
    register.staged_runs[run_id] = replace(
        cur,
        proposed=(*[p for p in cur.proposed if p.code != code], proposal),
    )
    return ProposeOutput(code=code, state=FactState.PROPOSED, run_id=run_id, pins=verified_pins)


def cmd_propose(workspace: FactsWorkspace, payload: ProposeInput) -> ProposeOutput | ProposeBatchOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `propose`.")
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(_propose_single_fact(workspace, register, payload.run_id.strip(), draft) for draft in payload.facts)
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return ProposeBatchOutput(facts=outputs)
    return outputs[0]


def _edit_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: EditDraftInput,
) -> EditOutput:
    fact = register.facts.get(draft.code)
    if fact is None:
        raise FactsValidationError(f"Fact {draft.code} not found in live register.")
    if fact.state not in _EDIT_ALLOWED_STATES:
        raise FactsValidationError(
            f"Cannot `edit` fact {draft.code} in state {fact.state.value}; expected recheck, stale, or updating."
        )
    if fact.state == FactState.UPDATING and fact.run_id and fact.run_id != run_id:
        raise FactsValidationError(f"Fact {draft.code} is already updating under run {fact.run_id!r}.")

    new_summary = draft.summary.strip() if draft.summary else fact.summary
    if draft.pins:
        verified_pins = _verify_pin_specs(workspace, register, new_summary, draft.pins)
    else:
        specs = tuple(PinSpec(p.repo, p.path, p.symbol, p.quote) for p in fact.pins)
        verified_pins = _verify_pin_specs(workspace, register, new_summary, specs)

    affected = tuple(sorted(c.claim_id for c in register.claims.values() if draft.code in c.codes))
    orig_state = fact.prev_state if fact.state == FactState.UPDATING and fact.prev_state else fact.state
    orig_summary = (
        fact.prev_summary if fact.state == FactState.UPDATING and fact.prev_summary is not None else fact.summary
    )
    orig_pins = fact.prev_pins if fact.state == FactState.UPDATING and fact.prev_pins else fact.pins

    register.facts[draft.code] = replace(
        fact,
        state=FactState.UPDATING,
        summary=new_summary,
        pins=verified_pins,
        run_id=run_id,
        prev_state=orig_state,
        prev_summary=orig_summary,
        prev_pins=orig_pins,
        replaced_by=None,
        retire_reason=None,
    )

    cur = _ensure_staged_run(register, run_id)
    contradicted = set(cur.contradicted_claims)
    for cid in affected:
        if register.claims[cid].state == ClaimState.CONTRADICTED:
            contradicted.add(cid)
    staged_edit = StagedFactEdit(
        code=draft.code,
        prev_state=orig_state,
        prev_summary=orig_summary,
        prev_pins=orig_pins,
        summary=new_summary,
        pins=verified_pins,
        affected_claims=affected,
    )
    register.staged_runs[run_id] = replace(
        cur,
        updating=(*[e for e in cur.updating if e.code != draft.code], staged_edit),
        contradicted_claims=tuple(sorted(contradicted)),
    )
    return EditOutput(
        code=draft.code,
        prev_state=orig_state,
        state=FactState.UPDATING,
        run_id=run_id,
        pins=verified_pins,
        affected_claims=affected,
    )


def cmd_edit(workspace: FactsWorkspace, payload: EditInput) -> EditOutput | EditBatchOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `edit`.")
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(_edit_single_fact(workspace, register, payload.run_id.strip(), draft) for draft in payload.edits)
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return EditBatchOutput(edits=outputs)
    return outputs[0]


def _verify_symbol_absent_at_head(workspace: FactsWorkspace, fact: Fact) -> None:
    if not fact.pins:
        raise FactsValidationError(f"Fact {fact.code} has no pins to verify at HEAD; pass --force.")
    for pin in fact.pins:
        s_dir = _source_dir_for_repo(workspace, pin.repo)
        if s_dir is None or not s_dir.is_dir():
            raise FactsValidationError(
                f"Source directory for repo {pin.repo!r} is unmapped or missing; cannot verify symbol deletion."
            )
        f_path = s_dir / pin.path
        if f_path.is_file():
            sliced = slice_symbol(pin.repo, pin.path, f_path.read_text(encoding="utf-8"), pin.symbol)
            if sliced is not None:
                raise FactsValidationError(
                    f"Pinned symbol {pin.symbol!r} still exists in {pin.path} at HEAD; pass --force or --replaced-by."
                )


def cmd_retire(workspace: FactsWorkspace, payload: RetireInput) -> RetireOutput:
    register = load_register(workspace.facts_dir, payload.product)
    fact = register.facts.get(payload.code)
    if fact is None:
        raise FactsValidationError(f"Fact {payload.code} not found in live register.")

    if not payload.force and payload.replaced_by is None:
        _verify_symbol_absent_at_head(workspace, fact)

    prev_state = fact.prev_state if fact.state == FactState.UPDATING and fact.prev_state else fact.state
    prev_summary = (
        fact.prev_summary if fact.state == FactState.UPDATING and fact.prev_summary is not None else fact.summary
    )
    prev_pins = fact.prev_pins if fact.state == FactState.UPDATING and fact.prev_pins else fact.pins
    prev_claims = tuple(
        StagedClaimSnapshot(claim_id=c.claim_id, prev_state=c.state, prev_codes=c.codes)
        for c in sorted(register.claims.values(), key=lambda x: x.claim_id)
        if payload.code in c.codes
    )

    _, unbound = retire_fact_code(
        register,
        payload.code,
        reason=payload.reason,
        retired_at=_today_utc_iso(),
        replaced_by=payload.replaced_by,
        run_id=payload.run_id,
    )

    if payload.run_id:
        cur = _ensure_staged_run(register, payload.run_id)
        contradicted = set(cur.contradicted_claims)
        for snap in prev_claims:
            post_cl = register.claims.get(snap.claim_id)
            if post_cl is not None and post_cl.state == ClaimState.CONTRADICTED:
                contradicted.add(snap.claim_id)
        ret_entry = StagedFactRetirement(
            code=payload.code,
            prev_state=prev_state,
            reason=payload.reason.strip(),
            replaced_by=payload.replaced_by,
            unbound_claims=unbound,
            prev_surface=fact.surface,
            prev_kind=fact.kind,
            prev_summary=prev_summary,
            prev_pins=prev_pins,
            prev_flag=fact.flag,
            prev_leaf_key=fact.leaf_key or fact.code,
            prev_section_key=fact.section_key,
            prev_internal_execution=fact.internal_execution,
            prev_claims=prev_claims,
        )
        register.staged_runs[payload.run_id] = replace(
            cur,
            retired=(*[r for r in cur.retired if r.code != payload.code], ret_entry),
            contradicted_claims=tuple(sorted(contradicted)),
        )

    save_register(workspace.facts_dir, register)
    return RetireOutput(
        code=payload.code,
        prev_state=prev_state,
        state=FactState.RETIRED,
        replaced_by=payload.replaced_by,
        unbound_claims=unbound,
    )


def _normalize_bind_page(register: FactsRegister, raw_page: str) -> tuple[str, str]:
    cleaned = raw_page.strip()
    for cl in register.claims.values():
        if cleaned in (cl.page, cl.page_url):
            return cl.page, cl.page_url
    if cleaned.startswith("/docs/"):
        return f"contents/{cleaned.lstrip('/')}.mdx", cleaned
    rel = cleaned.removeprefix("contents/").removesuffix(".mdx").removesuffix(".md")
    if rel.endswith("/index"):
        rel = rel[: -len("/index")]
    return cleaned, "/" + rel.lstrip("/")


def _line_text_from_page(workspace: FactsWorkspace, page: str, line_num: int) -> str:
    page_file = workspace.docs_dir / page
    if not page_file.is_file():
        return ""
    lines = page_file.read_text(encoding="utf-8").splitlines()
    if 1 <= line_num <= len(lines):
        return lines[line_num - 1].strip()
    return ""


def _bind_single_claim(
    workspace: FactsWorkspace,
    register: FactsRegister,
    page: str,
    run_id: str | None,
    draft: BindDraftInput,
) -> BindOutput:
    if (draft.line is None) == (draft.claim_id is None):
        raise FactsValidationError("Specify exactly one of --line or --claim.")
    if not draft.codes and not draft.prose:
        raise FactsValidationError("Specify --codes or --prose when binding a claim.")
    for code in draft.codes:
        if code in register.retired or code not in register.facts:
            raise FactsValidationError(f"Cannot bind to unknown or retired fact code {code}.")

    norm_page, norm_url = _normalize_bind_page(register, page)
    existing: Claim | None = None
    if draft.claim_id is not None:
        resolved = resolve_claim_id(register, draft.claim_id)
        if resolved is None:
            raise FactsValidationError(f"Unknown claim ID: {draft.claim_id}")
        existing = register.claims[resolved]
        norm_page = existing.page
        norm_url = existing.page_url or norm_url
    elif draft.line is not None:
        existing = next(
            (c for c in register.claims.values() if c.page in (norm_page, page) and c.line == draft.line),
            None,
        )

    existed_before = existing is not None
    cid = existing.claim_id if existing is not None else mint_claim_id(register)
    line_num = draft.line if draft.line is not None else (existing.line if existing is not None else 1)
    prev_state = existing.state if existing is not None else ClaimState.UNBOUND
    prev_codes = existing.codes if existing is not None else ()
    claim_text = (
        existing.text
        if existing is not None and existing.text
        else _line_text_from_page(workspace, norm_page, line_num)
    )

    if draft.prose and not draft.codes:
        next_state = ClaimState.PROSE_BACKED
        pending_run = None
    elif run_id is not None:
        next_state = existing.state if existing is not None else ClaimState.UNBOUND
        pending_run = run_id
    else:
        next_state = ClaimState.FRESH
        pending_run = None

    if existing is not None:
        updated = replace(
            existing,
            page=norm_page,
            line=line_num,
            state=next_state,
            text=claim_text,
            codes=draft.codes,
            prose_ref=draft.prose,
            pending_run_id=pending_run,
            prev_state=prev_state,
            reason=None,
            page_url=norm_url,
        )
    else:
        updated = Claim(
            claim_id=cid,
            page=norm_page,
            line=line_num,
            end_line=line_num,
            state=next_state,
            text=claim_text,
            codes=draft.codes,
            prose_ref=draft.prose,
            pending_run_id=pending_run,
            prev_state=prev_state,
            page_url=norm_url,
        )
    register.claims[cid] = updated
    register.claim_aliases[cid] = cid

    if run_id is not None and draft.codes:
        cur = _ensure_staged_run(register, run_id)
        contradicted = set(cur.contradicted_claims)
        if prev_state == ClaimState.CONTRADICTED:
            contradicted.add(cid)
        b_entry = StagedClaimBinding(
            claim_id=cid,
            page=norm_page,
            line=line_num,
            prev_state=prev_state,
            prev_codes=prev_codes,
            codes=draft.codes,
            prose_ref=draft.prose,
            text=claim_text,
            existed_before_run=existed_before,
        )
        register.staged_runs[run_id] = replace(
            cur,
            bindings=(*[b for b in cur.bindings if b.claim_id != cid], b_entry),
            contradicted_claims=tuple(sorted(contradicted)),
        )

    return BindOutput(
        claim_id=cid,
        page=norm_page,
        line=line_num,
        state=next_state,
        pending_run_id=pending_run,
        codes=draft.codes,
        prose=draft.prose,
    )


def cmd_bind(workspace: FactsWorkspace, payload: BindInput) -> BindOutput | BindBatchOutput:
    register = load_register(workspace.facts_dir, payload.product)
    outputs = tuple(
        _bind_single_claim(workspace, register, payload.page, payload.run_id, draft) for draft in payload.bindings
    )
    save_register(workspace.facts_dir, register)
    if payload.batch:
        return BindBatchOutput(bindings=outputs)
    return outputs[0]


def _extract_hunks_only(diff_stdout: str) -> str:
    lines = diff_stdout.splitlines(keepends=True)
    hunk_idx = next((idx for idx, line in enumerate(lines) if line.startswith("@@ ")), len(lines))
    return "".join(lines[hunk_idx:])


def _no_index_hunk_patch(base_text: str, head_text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        b_path = Path(tmp, "base")
        h_path = Path(tmp, "head")
        b_path.write_text(base_text, encoding="utf-8")
        h_path.write_text(head_text, encoding="utf-8")
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--unified=3", str(b_path), str(h_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        return _extract_hunks_only(proc.stdout)


def _collect_git_staged_files(repo_root: Path, product: str) -> tuple[str, tuple[StagedFilePatch, ...]]:
    if not (repo_root / ".git").exists():
        return "", ()
    rev = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if rev.returncode != 0:
        return "", ()
    head_sha = rev.stdout.strip()

    status_proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "-uall", "--", "facts/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if status_proc.returncode != 0:
        return head_sha, ()

    allowed_exact = {
        "facts/repos.yml",
        f"facts/data/{product}.codes.yml",
        f"facts/data/{product}.docsmap.json",
        f"facts/data/{product}.reach.json",
    }
    allowed_prefixes = (f"facts/outline/{product}/", f"facts/facts/{product}/")

    patches: list[StagedFilePatch] = []
    for raw_line in status_proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        rel_path = raw_line[3:].strip().strip('"')
        if rel_path not in allowed_exact and not rel_path.startswith(allowed_prefixes):
            continue
        full_path = repo_root / rel_path
        if "D" in xy or not full_path.exists():
            patches.append(StagedFilePatch(path=rel_path, status="deleted"))
            continue
        raw_bytes = full_path.read_bytes()
        head_text = raw_bytes.decode("utf-8")
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        if "?" in xy or "A" in xy:
            hunk = _no_index_hunk_patch("", head_text)
            patches.append(StagedFilePatch(path=rel_path, status="added", content_b64=b64, patch=hunk))
        else:
            diff_proc = subprocess.run(
                ["git", "-C", str(repo_root), "diff", "--unified=3", "HEAD", "--", rel_path],
                capture_output=True,
                text=True,
                check=False,
            )
            hunk = _extract_hunks_only(diff_proc.stdout)
            patches.append(StagedFilePatch(path=rel_path, status="modified", content_b64=b64, patch=hunk))
    return head_sha, tuple(patches)


def cmd_export(workspace: FactsWorkspace, payload: ExportInput) -> ExportOutput:
    if not payload.run_id.strip():
        raise FactsValidationError("--run <id> (or FACTS_RUN_ID) is required for `export`.")
    register = load_register(workspace.facts_dir, payload.product)
    run_id = payload.run_id.strip()
    cur = _ensure_staged_run(register, run_id)

    quotes: list[VerifiedQuoteEntry] = []
    for prop in cur.proposed:
        for pin in prop.pins:
            quotes.append(VerifiedQuoteEntry(code=prop.code, repo=pin.repo, path=pin.path, quote=pin.quote))
    for upd in cur.updating:
        for pin in upd.pins:
            quotes.append(VerifiedQuoteEntry(code=upd.code, repo=pin.repo, path=pin.path, quote=pin.quote))

    facts_root = resolve_facts_root(workspace.facts_dir)
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    git_base_sha, git_files = _collect_git_staged_files(repo_root, register.product) if not cur.files else ("", ())
    primary_key = _primary_source_repo_key(register)
    primary_slug = register.repo_slugs.get(primary_key) if primary_key else None
    primary_sha = register.repos.get(primary_key) if primary_key else None

    final_staged = replace(
        cur,
        product=register.product,
        run_id=run_id,
        base_sha=cur.base_sha or git_base_sha,
        source_repository=cur.source_repository or primary_slug,
        source_commit_sha=primary_sha or cur.source_commit_sha,
        contradicted_claims=tuple(sorted(set(cur.contradicted_claims))),
        verified_quotes=tuple(quotes),
        files=cur.files or git_files,
    )

    resolved_out = payload.out_path if payload.out_path.is_absolute() else (repo_root / payload.out_path)
    dump_staged_change(final_staged, resolved_out)

    return ExportOutput(
        run_id=run_id,
        out=str(payload.out_path),
        proposed=tuple(p.code for p in final_staged.proposed),
        updating=tuple(u.code for u in final_staged.updating),
        retired=tuple(r.code for r in final_staged.retired),
        bindings=tuple(b.claim_id for b in final_staged.bindings),
    )


def _validate_settle_preconditions(
    register: FactsRegister,
    staged: StagedFactsChange,
    payload: SettleInput,
) -> None:
    if payload.pr_number < 0:
        raise FactsValidationError(f"Invalid PR number {payload.pr_number}; expected zero or a positive integer.")
    if payload.run_id in register.settled_runs:
        prior = register.settled_runs[payload.run_id]
        raise FactsValidationError(
            f"Run {payload.run_id!r} was already settled as {prior.outcome.value} for PR #{prior.pr}."
        )

    for upd in staged.updating:
        existing = register.facts.get(upd.code)
        if existing is None or upd.code in register.retired:
            raise FactsValidationError(f"Staged updating fact {upd.code} is missing or retired in register.")
        if existing.state == FactState.PROPOSED or (
            existing.state == FactState.UPDATING and existing.run_id not in (None, payload.run_id)
        ):
            raise FactsValidationError(
                f"Staged updating fact {upd.code} conflicts with register state {existing.state.value}."
            )

    for prop in staged.proposed:
        if prop.code in register.retired:
            raise FactsValidationError(f"Staged proposed fact {prop.code} is already retired.")
        existing_prop = register.facts.get(prop.code)
        if existing_prop is not None and (
            existing_prop.state != FactState.PROPOSED or existing_prop.run_id not in (None, payload.run_id)
        ):
            raise FactsValidationError(
                f"Staged proposed fact {prop.code} conflicts with live fact in state {existing_prop.state.value}."
            )

    for ret in staged.retired:
        in_live = ret.code in register.facts
        tomb = register.retired.get(ret.code)
        if not in_live and tomb is None:
            raise FactsValidationError(f"Staged retired fact {ret.code} not found in register.")
        if tomb is not None and tomb.run_id is not None and tomb.run_id != payload.run_id:
            raise FactsValidationError(f"Fact {ret.code} was already retired by run {tomb.run_id!r}.")


def _resolve_retirement_metadata(
    ret: StagedFactRetirement,
    live_fact: Fact | None,
    existing_tomb: RetiredTombstone | None,
) -> tuple[str, str, str, str]:
    if live_fact is not None:
        return live_fact.surface, live_fact.kind, live_fact.summary, live_fact.leaf_key or ret.code
    if existing_tomb is not None:
        return existing_tomb.surface, existing_tomb.kind, existing_tomb.summary, existing_tomb.leaf_key or ret.code
    if ret.prev_surface:
        return ret.prev_surface, ret.prev_kind, ret.prev_summary, ret.prev_leaf_key or ret.code
    raise FactsValidationError(f"Missing fact metadata for retired code {ret.code}.")


def _unbind_claims_for_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    *,
    rebound_claim_ids: set[str],
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    expected_unbound = set(ret.unbound_claims)
    for cid, cl in list(register.claims.items()):
        if ret.code not in cl.codes and cid not in expected_unbound:
            continue
        remaining = tuple(c for c in cl.codes if c != ret.code)
        next_state = ClaimState.UNBOUND if (not remaining and cl.prose_ref is None) else cl.state
        if remaining == cl.codes and next_state == cl.state:
            continue
        from_state = cl.state
        register.claims[cid] = replace(
            cl,
            state=next_state,
            codes=remaining,
            pending_run_id=None,
            prev_state=None,
            reason=None,
        )
        if next_state != from_state and cid not in rebound_claim_ids and cid not in settled_claims:
            settled_claims.add(cid)
            claim_transitions.append(SettleClaimTransition(cid, from_state, next_state))


def _apply_settle_merged(
    register: FactsRegister,
    staged: StagedFactsChange,
    today: str,
) -> tuple[list[SettleFactTransition], list[SettleClaimTransition], str | None]:
    fact_transitions: list[SettleFactTransition] = []
    claim_transitions: list[SettleClaimTransition] = []
    settled_claims: set[str] = set()
    rebound_claim_ids = {b.claim_id for b in staged.bindings}

    for upd in staged.updating:
        existing = register.facts[upd.code]
        register.facts[upd.code] = replace(
            existing,
            state=FactState.FRESH,
            summary=upd.summary,
            pins=upd.pins,
            run_id=None,
            prev_state=None,
            prev_summary=None,
            prev_pins=(),
            replaced_by=None,
            retire_reason=None,
        )
        fact_transitions.append(SettleFactTransition(upd.code, FactState.UPDATING, FactState.FRESH))
        for cid in upd.affected_claims:
            cl = register.claims.get(cid)
            if cl is not None and cl.state in (ClaimState.CONTRADICTED, ClaimState.STALE) and cid not in settled_claims:
                settled_claims.add(cid)
                prev = cl.state
                register.claims[cid] = replace(
                    cl,
                    state=ClaimState.FRESH,
                    pending_run_id=None,
                    prev_state=None,
                    reason=None,
                )
                claim_transitions.append(SettleClaimTransition(cid, prev, ClaimState.FRESH))

    for prop in staged.proposed:
        existing_prop = register.facts.get(prop.code)
        first_pin = prop.pins[0] if prop.pins else None
        leaf_key = (
            existing_prop.leaf_key
            if existing_prop and existing_prop.leaf_key
            else (format_leaf_key(prop.surface, first_pin, "fact") if first_pin else prop.code)
        )
        register.facts[prop.code] = Fact(
            code=prop.code,
            state=FactState.FRESH,
            surface=prop.surface,
            summary=prop.summary,
            pins=prop.pins,
            flag=prop.flag,
            kind=existing_prop.kind if existing_prop else "fact",
            internal_execution=existing_prop.internal_execution
            if existing_prop
            else (is_internal_execution_path(first_pin.repo, first_pin.path) if first_pin else False),
            leaf_key=leaf_key,
            section_key=existing_prop.section_key if existing_prop else "",
        )
        fact_transitions.append(SettleFactTransition(prop.code, FactState.PROPOSED, FactState.FRESH))

    for ret in staged.retired:
        live_fact = register.facts.pop(ret.code, None)
        existing_tomb = register.retired.get(ret.code)
        surf, kind, summary, leaf_key = _resolve_retirement_metadata(ret, live_fact, existing_tomb)
        register.retired[ret.code] = RetiredTombstone(
            code=ret.code,
            surface=surf,
            kind=kind,
            summary=summary,
            reason=ret.reason,
            retired_at=existing_tomb.retired_at if existing_tomb and existing_tomb.retired_at else today,
            replaced_by=ret.replaced_by,
            run_id=staged.run_id,
            leaf_key=leaf_key,
            op=existing_tomb.op if existing_tomb else "retire",
        )
        _unbind_claims_for_retirement(
            register,
            ret,
            rebound_claim_ids=rebound_claim_ids,
            claim_transitions=claim_transitions,
            settled_claims=settled_claims,
        )
        fact_transitions.append(SettleFactTransition(ret.code, ret.prev_state, FactState.RETIRED))

    for bind in staged.bindings:
        existing_cl = register.claims.get(bind.claim_id)
        from_state = existing_cl.state if existing_cl is not None else bind.prev_state
        _, norm_url = _normalize_bind_page(register, bind.page)
        if existing_cl is not None:
            register.claims[bind.claim_id] = replace(
                existing_cl,
                page=bind.page,
                line=bind.line,
                state=ClaimState.FRESH,
                text=existing_cl.text or bind.text,
                codes=bind.codes,
                prose_ref=bind.prose_ref,
                pending_run_id=None,
                prev_state=None,
                reason=None,
                page_url=existing_cl.page_url or norm_url,
            )
        else:
            register.claims[bind.claim_id] = Claim(
                claim_id=bind.claim_id,
                page=bind.page,
                line=bind.line,
                end_line=bind.line,
                state=ClaimState.FRESH,
                text=bind.text,
                codes=bind.codes,
                prose_ref=bind.prose_ref,
                page_url=norm_url,
            )
        register.claim_aliases[bind.claim_id] = bind.claim_id
        if bind.claim_id not in settled_claims:
            settled_claims.add(bind.claim_id)
            claim_transitions.append(SettleClaimTransition(bind.claim_id, from_state, ClaimState.FRESH))

    for cid in staged.contradicted_claims:
        cl = register.claims.get(cid)
        if cl is not None and cl.state == ClaimState.CONTRADICTED and cid not in settled_claims:
            settled_claims.add(cid)
            register.claims[cid] = replace(
                cl,
                state=ClaimState.FRESH,
                pending_run_id=None,
                prev_state=None,
                reason=None,
            )
            claim_transitions.append(SettleClaimTransition(cid, ClaimState.CONTRADICTED, ClaimState.FRESH))

    primary_key = _primary_source_repo_key(register)
    ref_hash = staged.source_commit_sha or (register.repos.get(primary_key) if primary_key else None)
    register.code_referenced_hash = ref_hash
    return fact_transitions, claim_transitions, ref_hash


def _revert_live_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    *,
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    register.retired.pop(ret.code, None)
    existing_fact = register.facts.get(ret.code)
    if existing_fact is not None and not ret.prev_pins:
        register.facts[ret.code] = replace(
            existing_fact,
            state=ret.prev_state,
            run_id=None,
            prev_state=None,
            prev_summary=None,
            prev_pins=(),
            replaced_by=None,
            retire_reason=None,
        )
    else:
        if not ret.prev_surface:
            raise FactsValidationError(f"Cannot revert retirement of {ret.code}: missing pre-run fact snapshot.")
        register.facts[ret.code] = Fact(
            code=ret.code,
            state=ret.prev_state,
            surface=ret.prev_surface,
            summary=ret.prev_summary,
            pins=ret.prev_pins,
            flag=ret.prev_flag,
            kind=ret.prev_kind,
            internal_execution=ret.prev_internal_execution,
            leaf_key=ret.prev_leaf_key or ret.code,
            section_key=ret.prev_section_key,
        )

    if ret.prev_claims:
        for snap in ret.prev_claims:
            cl = register.claims.get(snap.claim_id)
            if cl is None:
                continue
            from_state = cl.state
            register.claims[snap.claim_id] = replace(
                cl,
                state=snap.prev_state,
                codes=snap.prev_codes,
                pending_run_id=None,
                prev_state=None,
                reason=None,
            )
            if from_state != snap.prev_state and snap.claim_id not in settled_claims:
                settled_claims.add(snap.claim_id)
                claim_transitions.append(SettleClaimTransition(snap.claim_id, from_state, snap.prev_state))
    else:
        for cid in ret.unbound_claims:
            cl = register.claims.get(cid)
            if cl is None:
                continue
            from_state = cl.state
            restored_state = cl.prev_state or ClaimState.FRESH
            restored_codes = cl.codes if ret.code in cl.codes else (*cl.codes, ret.code)
            register.claims[cid] = replace(
                cl,
                state=restored_state,
                codes=restored_codes,
                pending_run_id=None,
                prev_state=None,
                reason=None,
            )
            if from_state != restored_state and cid not in settled_claims:
                settled_claims.add(cid)
                claim_transitions.append(SettleClaimTransition(cid, from_state, restored_state))


def _apply_settle_closed(
    register: FactsRegister,
    staged: StagedFactsChange,
    pr_number: int,
    today: str,
) -> tuple[list[SettleFactTransition], list[SettleClaimTransition]]:
    fact_transitions: list[SettleFactTransition] = []
    claim_transitions: list[SettleClaimTransition] = []
    settled_claims: set[str] = set()
    burned_codes = {prop.code for prop in staged.proposed}

    for upd in staged.updating:
        existing = register.facts[upd.code]
        register.facts[upd.code] = replace(
            existing,
            state=FactState.STALE,
            summary=upd.prev_summary,
            pins=upd.prev_pins,
            run_id=None,
            prev_state=None,
            prev_summary=None,
            prev_pins=(),
            replaced_by=None,
            retire_reason=None,
        )
        fact_transitions.append(SettleFactTransition(upd.code, FactState.UPDATING, FactState.STALE))

    for prop in staged.proposed:
        existing_prop = register.facts.pop(prop.code, None)
        first_pin = prop.pins[0] if prop.pins else None
        leaf_key = (
            existing_prop.leaf_key
            if existing_prop and existing_prop.leaf_key
            else (format_leaf_key(prop.surface, first_pin, "fact") if first_pin else prop.code)
        )
        register.retired[prop.code] = RetiredTombstone(
            code=prop.code,
            surface=prop.surface,
            kind="fact",
            summary=prop.summary,
            reason=f"Burned when PR #{pr_number} closed without merging.",
            retired_at=today,
            run_id=staged.run_id,
            leaf_key=leaf_key,
            op="retire",
        )
        fact_transitions.append(SettleFactTransition(prop.code, FactState.PROPOSED, FactState.RETIRED))

    for ret in staged.retired:
        if ret.prev_state == FactState.GONE:
            live_fact = register.facts.pop(ret.code, None)
            existing_tomb = register.retired.get(ret.code)
            surf, kind, summary, leaf_key = _resolve_retirement_metadata(ret, live_fact, existing_tomb)
            candidate_repl = existing_tomb.replaced_by if existing_tomb else ret.replaced_by
            kept_replacement = (
                None
                if candidate_repl in burned_codes
                or (candidate_repl is not None and candidate_repl not in register.facts)
                else candidate_repl
            )
            register.retired[ret.code] = RetiredTombstone(
                code=ret.code,
                surface=surf,
                kind=kind,
                summary=summary,
                reason=ret.reason,
                retired_at=existing_tomb.retired_at if existing_tomb and existing_tomb.retired_at else today,
                replaced_by=kept_replacement,
                run_id=staged.run_id,
                leaf_key=leaf_key,
                op=existing_tomb.op if existing_tomb else "retire",
            )
            _unbind_claims_for_retirement(
                register,
                ret,
                rebound_claim_ids=set(),
                claim_transitions=claim_transitions,
                settled_claims=settled_claims,
            )
            fact_transitions.append(SettleFactTransition(ret.code, FactState.GONE, FactState.RETIRED))
        else:
            _revert_live_retirement(
                register,
                ret,
                claim_transitions=claim_transitions,
                settled_claims=settled_claims,
            )
            fact_transitions.append(SettleFactTransition(ret.code, FactState.RETIRED, ret.prev_state))

    for bind in staged.bindings:
        if not bind.existed_before_run:
            register.claims.pop(bind.claim_id, None)
        elif bind.claim_id in register.claims:
            cl = register.claims[bind.claim_id]
            register.claims[bind.claim_id] = replace(
                cl,
                state=bind.prev_state,
                codes=bind.prev_codes,
                pending_run_id=None,
                prev_state=None,
                reason=None,
            )

    for cid in staged.contradicted_claims:
        cl = register.claims.get(cid)
        if cl is not None and cl.state == ClaimState.CONTRADICTED and cid not in settled_claims:
            settled_claims.add(cid)
            register.claims[cid] = replace(
                cl,
                state=ClaimState.STALE,
                pending_run_id=None,
                prev_state=None,
                reason=None,
            )
            claim_transitions.append(SettleClaimTransition(cid, ClaimState.CONTRADICTED, ClaimState.STALE))

    return fact_transitions, claim_transitions


def cmd_settle(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    facts_root = resolve_facts_root(workspace.facts_dir)
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    staged_path = (
        payload.staged_path
        if payload.staged_path.is_absolute() or payload.staged_path.is_file()
        else (repo_root / payload.staged_path)
    )
    staged = load_staged_change(staged_path)
    if staged.run_id != payload.run_id:
        raise FactsValidationError(
            f"Run ID mismatch: settle asked for {payload.run_id!r}, staged file holds {staged.run_id!r}."
        )
    if staged.product and staged.product != payload.product:
        raise FactsValidationError(
            f"Product mismatch: settle asked for {payload.product!r}, staged file holds {staged.product!r}."
        )

    register = load_register(workspace.facts_dir, payload.product)
    _validate_settle_preconditions(register, staged, payload)

    today = _today_utc_iso()
    if payload.outcome == SettleOutcome.MERGED:
        f_trans, c_trans, ref_hash = _apply_settle_merged(register, staged, today)
    else:
        f_trans, c_trans = _apply_settle_closed(register, staged, payload.pr_number, today)
        ref_hash = None

    register.staged_runs.pop(payload.run_id, None)
    register.settled_runs[payload.run_id] = SettledRunRecord(
        run_id=payload.run_id,
        pr=payload.pr_number,
        outcome=payload.outcome,
        settled_at=today,
    )
    save_register(workspace.facts_dir, register)
    return SettleOutput(
        run_id=payload.run_id,
        pr=payload.pr_number,
        outcome=payload.outcome,
        facts=tuple(f_trans),
        claims=tuple(c_trans),
        code_referenced_hash=ref_hash,
    )
