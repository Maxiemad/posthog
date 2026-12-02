"""Pure-stdlib types, enums, and command payload schemas for the `facts` CLI."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

EXIT_OK = 0
EXIT_VALIDATION_ERROR = 1
EXIT_USAGE_ERROR = 2

FACTS_PRODUCT_ENV = "FACTS_PRODUCT"
FACTS_ROLE_ENV = "FACTS_ROLE"
FACTS_RUN_ID_ENV = "FACTS_RUN_ID"
FACTS_REPO_DIR_ENV = "FACTS_REPO_DIR"
DOCS_REPO_DIR_ENV = "DOCS_REPO_DIR"
SOURCE_REPO_DIR_ENV = "SOURCE_REPO_DIR"

DEFAULT_STAGED_CHANGE_RELPATH = ".git/facts-change.json"


class FactState(str, Enum):
    PROPOSED = "proposed"
    FRESH = "fresh"
    RECHECK = "recheck"
    STALE = "stale"
    GONE = "gone"
    UPDATING = "updating"
    RETIRED = "retired"

    def __str__(self) -> str:
        return self.value


class ClaimState(str, Enum):
    STRUCTURAL = "structural"
    UNVERIFIED = "unverified"
    UNBOUND = "unbound"
    PROSE_BACKED = "prose-backed"
    FRESH = "fresh"
    STALE = "stale"
    CONTRADICTED = "contradicted"
    UNVERIFIED_HUMAN = "unverified_human"

    def __str__(self) -> str:
        return self.value


class CallerRole(str, Enum):
    JUDGE = "judge"
    WRITER = "writer"
    SERVER = "server"

    def __str__(self) -> str:
        return self.value


class CheckAction(str, Enum):
    NOOP = "noop"
    TIP_BUMP_ONLY = "tip_bump_only"
    TRIAGE = "triage"

    def __str__(self) -> str:
        return self.value


class SettleOutcome(str, Enum):
    MERGED = "merged"
    CLOSED = "closed"

    def __str__(self) -> str:
        return self.value


class PinDeltaKind(str, Enum):
    SAME = "same"
    RECHECK = "recheck"
    STALE = "stale"
    GONE = "gone"
    RELOCATED = "relocated"

    def __str__(self) -> str:
        return self.value


class VerdictKind(str, Enum):
    CLEAR = "clear"
    CONTRADICTED = "contradicted"

    def __str__(self) -> str:
        return self.value


ROLE_ALLOWED_COMMANDS: Mapping[CallerRole, frozenset[str]] = {
    CallerRole.JUDGE: frozenset({"check", "query", "impact", "judge", "groom"}),
    CallerRole.WRITER: frozenset({"query", "impact", "propose", "edit", "retire", "bind", "export"}),
    CallerRole.SERVER: frozenset({"settle"}),
}

ALL_COMMANDS: tuple[str, ...] = (
    "check",
    "query",
    "impact",
    "judge",
    "groom",
    "propose",
    "edit",
    "retire",
    "bind",
    "export",
    "settle",
)


class FactsError(Exception):
    """Base error mapped to a deterministic CLI exit code."""

    exit_code: int = EXIT_VALIDATION_ERROR


class FactsValidationError(FactsError):
    """Invariant, quote, symbol, state-transition, or role violation (exit 1)."""

    exit_code: int = EXIT_VALIDATION_ERROR


class FactsUsageError(FactsError):
    """Invalid CLI flags, malformed stdin JSON, or missing required options (exit 2)."""

    exit_code: int = EXIT_USAGE_ERROR


@dataclass(frozen=True)
class PinSpec:
    repo: str
    path: str
    symbol: str
    quote: str


@dataclass(frozen=True)
class Pin:
    repo: str
    path: str
    symbol: str
    commit: str
    md5: str
    quote: str
    start_line: int | None = None
    end_line: int | None = None


@dataclass(frozen=True)
class Fact:
    code: str
    state: FactState
    surface: str
    summary: str
    pins: tuple[Pin, ...]
    flag: str | None = None
    kind: str = "fact"
    run_id: str | None = None
    prev_state: FactState | None = None
    prev_summary: str | None = None
    prev_pins: tuple[Pin, ...] = ()
    replaced_by: str | None = None
    retire_reason: str | None = None
    internal_execution: bool = False
    leaf_key: str = ""
    section_key: str = ""
    raw_rows: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True)
class RetiredTombstone:
    code: str
    surface: str
    kind: str
    summary: str
    reason: str
    retired_at: str
    replaced_by: str | None = None
    run_id: str | None = None
    leaf_key: str = ""
    op: str = "retire"


@dataclass(frozen=True)
class Claim:
    claim_id: str
    page: str
    line: int
    state: ClaimState
    text: str
    end_line: int | None = None
    codes: tuple[str, ...] = ()
    cross_codes: tuple[str, ...] = ()
    prose_ref: str | None = None
    pending_run_id: str | None = None
    prev_state: ClaimState | None = None
    heading_path: str = ""
    reason: str | None = None
    page_url: str = ""
    piece_id: str = ""


@dataclass(frozen=True)
class SeamFact:
    product: str
    code: str
    summary: str
    surface: str = "api"
    repo: str = ""
    path: str = ""
    symbol: str = ""


@dataclass(frozen=True)
class ProductScopeConfig:
    product: str
    prefix: str
    claim_prefix: str = ""
    docs_roots: tuple[str, ...] = ("contents/docs",)
    repo_prefixes: Mapping[str, tuple[str, ...]] | None = None
    required_seams: tuple[str, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class StagedFactProposal:
    code: str
    surface: str
    summary: str
    pins: tuple[Pin, ...]
    flag: str | None = None


@dataclass(frozen=True)
class StagedFactEdit:
    code: str
    prev_state: FactState
    prev_summary: str
    prev_pins: tuple[Pin, ...]
    summary: str
    pins: tuple[Pin, ...]
    affected_claims: tuple[str, ...] = ()


@dataclass(frozen=True)
class StagedClaimSnapshot:
    claim_id: str
    prev_state: ClaimState
    prev_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StagedFactRetirement:
    code: str
    prev_state: FactState
    reason: str
    replaced_by: str | None = None
    unbound_claims: tuple[str, ...] = ()
    prev_surface: str = ""
    prev_kind: str = "fact"
    prev_summary: str = ""
    prev_pins: tuple[Pin, ...] = ()
    prev_flag: str | None = None
    prev_leaf_key: str = ""
    prev_section_key: str = ""
    prev_internal_execution: bool = False
    prev_claims: tuple[StagedClaimSnapshot, ...] = ()


@dataclass(frozen=True)
class StagedClaimBinding:
    claim_id: str
    page: str
    line: int
    prev_state: ClaimState
    prev_codes: tuple[str, ...]
    codes: tuple[str, ...] = ()
    prose_ref: str | None = None
    text: str = ""
    existed_before_run: bool = False


@dataclass(frozen=True)
class VerifiedQuoteEntry:
    code: str
    repo: str
    path: str
    quote: str


@dataclass(frozen=True)
class StagedFilePatch:
    path: str
    status: str
    content_b64: str = ""
    patch: str = ""


@dataclass(frozen=True)
class StagedFactsChange:
    version: int
    product: str
    run_id: str
    base_sha: str = ""
    source_repository: str | None = None
    source_commit_sha: str | None = None
    branch_outcome: str = "facts_and_docs"
    proposed: tuple[StagedFactProposal, ...] = ()
    updating: tuple[StagedFactEdit, ...] = ()
    retired: tuple[StagedFactRetirement, ...] = ()
    bindings: tuple[StagedClaimBinding, ...] = ()
    contradicted_claims: tuple[str, ...] = ()
    bumped_pins: int = 0
    verified_quotes: tuple[VerifiedQuoteEntry, ...] = ()
    files: tuple[StagedFilePatch, ...] = ()


@dataclass(frozen=True)
class FactsWorkspace:
    facts_dir: Path
    docs_dir: Path
    source_dirs: Mapping[str, Path]
    role: CallerRole | None = None
    run_id: str | None = None


# --- Command 1: `facts check` ---


@dataclass(frozen=True)
class CheckInput:
    product: str
    repo: str | None = None
    commit: str | None = None
    diff_path: Path | None = None
    title: str = ""


@dataclass(frozen=True)
class CheckFactRef:
    code: str
    repo: str
    path: str
    symbol: str


@dataclass(frozen=True)
class CheckFactsDelta:
    recheck: tuple[CheckFactRef, ...] = ()
    stale: tuple[CheckFactRef, ...] = ()
    gone: tuple[CheckFactRef, ...] = ()
    relocated: tuple[CheckFactRef, ...] = ()


@dataclass(frozen=True)
class CheckClaimsDelta:
    stale: tuple[str, ...] = ()
    unverified_human: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckOutput:
    action: CheckAction
    tip_bumped: int
    facts: CheckFactsDelta
    claims: CheckClaimsDelta
    unmapped_files: tuple[str, ...] = ()


# --- Command 2: `facts query` ---


@dataclass(frozen=True)
class QueryInput:
    product: str
    text: str
    surfaces: tuple[str, ...] = ()
    states: tuple[FactState, ...] = ()
    limit: int = 20


@dataclass(frozen=True)
class QueryMatch:
    code: str
    state: FactState
    surface: str
    summary: str
    flag: str | None
    pins: tuple[Pin, ...]


@dataclass(frozen=True)
class QueryOutput:
    matches: tuple[QueryMatch, ...]


# --- Command 3: `facts impact` ---


@dataclass(frozen=True)
class ImpactInput:
    product: str
    codes: tuple[str, ...]


@dataclass(frozen=True)
class ImpactClaimHit:
    claim_id: str
    line: int
    state: ClaimState
    text: str
    codes: tuple[str, ...]
    cross_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImpactPage:
    page: str
    claims: tuple[ImpactClaimHit, ...]


@dataclass(frozen=True)
class ImpactSeamHit:
    product: str
    code: str
    summary: str


@dataclass(frozen=True)
class ImpactOutput:
    pages: tuple[ImpactPage, ...]
    seams: tuple[ImpactSeamHit, ...] = ()


# --- Command 4: `facts judge` ---


@dataclass(frozen=True)
class JudgeInput:
    product: str
    claim_id: str
    verdict: VerdictKind
    reason: str


@dataclass(frozen=True)
class JudgeOutput:
    claim_id: str
    page: str
    prev_state: ClaimState
    state: ClaimState
    refreshed_facts: tuple[str, ...]
    reason: str


# --- Command 5: `facts groom` ---


@dataclass(frozen=True)
class GroomVerdictInput:
    claim_id: str
    verdict: VerdictKind
    reason: str


@dataclass(frozen=True)
class GroomInput:
    product: str
    verdicts: tuple[GroomVerdictInput, ...]
    batch: bool = False


@dataclass(frozen=True)
class GroomOutput:
    claim_id: str
    page: str
    prev_state: ClaimState
    state: ClaimState
    reason: str


@dataclass(frozen=True)
class GroomBatchOutput:
    verdicts: tuple[GroomOutput, ...]


# --- Command 6: `facts propose` ---


@dataclass(frozen=True)
class ProposeDraftInput:
    surface: str
    summary: str
    pins: tuple[PinSpec, ...]
    flag: str | None = None


@dataclass(frozen=True)
class ProposeInput:
    product: str
    run_id: str
    facts: tuple[ProposeDraftInput, ...]
    batch: bool = False


@dataclass(frozen=True)
class ProposeOutput:
    code: str
    state: FactState
    run_id: str
    pins: tuple[Pin, ...]


@dataclass(frozen=True)
class ProposeBatchOutput:
    facts: tuple[ProposeOutput, ...]


# --- Command 7: `facts edit` ---


@dataclass(frozen=True)
class EditDraftInput:
    code: str
    summary: str | None = None
    pins: tuple[PinSpec, ...] = ()


@dataclass(frozen=True)
class EditInput:
    product: str
    run_id: str
    edits: tuple[EditDraftInput, ...]
    batch: bool = False


@dataclass(frozen=True)
class EditOutput:
    code: str
    prev_state: FactState
    state: FactState
    run_id: str
    pins: tuple[Pin, ...]
    affected_claims: tuple[str, ...]


@dataclass(frozen=True)
class EditBatchOutput:
    edits: tuple[EditOutput, ...]


# --- Command 8: `facts retire` ---


@dataclass(frozen=True)
class RetireInput:
    product: str
    code: str
    reason: str
    replaced_by: str | None = None
    run_id: str | None = None
    force: bool = False


@dataclass(frozen=True)
class RetireOutput:
    code: str
    prev_state: FactState
    state: FactState
    replaced_by: str | None
    unbound_claims: tuple[str, ...]


# --- Command 9: `facts bind` ---


@dataclass(frozen=True)
class BindDraftInput:
    line: int | None = None
    claim_id: str | None = None
    codes: tuple[str, ...] = ()
    prose: str | None = None


@dataclass(frozen=True)
class BindInput:
    product: str
    page: str
    bindings: tuple[BindDraftInput, ...]
    run_id: str | None = None
    batch: bool = False


@dataclass(frozen=True)
class BindOutput:
    claim_id: str
    page: str
    line: int
    state: ClaimState
    pending_run_id: str | None
    codes: tuple[str, ...]
    prose: str | None = None


@dataclass(frozen=True)
class BindBatchOutput:
    bindings: tuple[BindOutput, ...]


# --- Command 10: `facts export` ---


@dataclass(frozen=True)
class ExportInput:
    product: str
    run_id: str
    out_path: Path


@dataclass(frozen=True)
class ExportOutput:
    run_id: str
    out: str
    proposed: tuple[str, ...]
    updating: tuple[str, ...]
    retired: tuple[str, ...]
    bindings: tuple[str, ...]


# --- Command 11: `facts settle` ---


@dataclass(frozen=True)
class SettledRunRecord:
    run_id: str
    pr: int
    outcome: SettleOutcome
    settled_at: str = ""


@dataclass(frozen=True)
class SettleInput:
    product: str
    run_id: str
    pr_number: int
    outcome: SettleOutcome
    staged_path: Path


@dataclass(frozen=True)
class SettleFactTransition:
    code: str
    from_state: FactState
    to_state: FactState


@dataclass(frozen=True)
class SettleClaimTransition:
    claim_id: str
    from_state: ClaimState
    to_state: ClaimState


@dataclass(frozen=True)
class SettleOutput:
    run_id: str
    pr: int
    outcome: SettleOutcome
    facts: tuple[SettleFactTransition, ...]
    claims: tuple[SettleClaimTransition, ...]
    code_referenced_hash: str | None


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str
