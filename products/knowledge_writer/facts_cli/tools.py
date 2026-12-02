"""Symbol slicing, MDX splitting, human drift reconciliation, FTS5 search, and impact contracts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import FactsRegister
from .types import Claim, ClaimState, Fact, FactState, ImpactOutput, Pin, PinDeltaKind


@dataclass(frozen=True)
class SymbolSlice:
    repo: str
    path: str
    symbol: str
    kind: str
    start_line: int
    end_line: int
    text: str
    md5: str
    internal_execution: bool = False


@dataclass(frozen=True)
class PinClassification:
    kind: PinDeltaKind
    pin: Pin
    updated_pin: Pin | None = None
    relocated_from: str | None = None


@dataclass(frozen=True)
class FeatureFlagDelta:
    added_flags: tuple[str, ...]
    removed_flags: tuple[str, ...]
    is_deferred_unreleased: bool


@dataclass(frozen=True)
class MdxPiece:
    piece_id: str
    page: str
    kind: str
    heading_path: str
    start_line: int
    end_line: int
    text: str
    plain_text: str
    mappable: bool
    pre_state: ClaimState | None = None


@dataclass(frozen=True)
class HumanDriftReconciliation:
    reconciled_claims: tuple[Claim, ...]
    retired_claim_ids: tuple[str, ...]
    unmapped_pieces: tuple[MdxPiece, ...]
    exact_same_page: int
    moved_cross_page: int
    human_edited: int


def compute_slice_md5(slice_text: str) -> str:
    raise NotImplementedError


def index_source_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    raise NotImplementedError


def slice_symbol(repo: str, path: str, text: str, symbol: str) -> SymbolSlice | None:
    raise NotImplementedError


def classify_pin(
    pin: Pin,
    *,
    head_commit: str,
    file_text: str | None,
    repo_files: Mapping[str, str] | None = None,
) -> PinClassification:
    raise NotImplementedError


def is_excluded_source_path(
    repo: str,
    path: str,
    excluded_patterns: tuple[str, ...] = (),
) -> bool:
    raise NotImplementedError


def is_internal_execution_path(repo: str, path: str) -> bool:
    raise NotImplementedError


def inspect_feature_flag_gate(title: str, diff_text: str) -> FeatureFlagDelta:
    raise NotImplementedError


def split_mdx(page: str, raw_text: str) -> tuple[MdxPiece, ...]:
    raise NotImplementedError


def reconcile_human_mdx(
    prev_claims: Sequence[Claim],
    next_pieces: Sequence[MdxPiece],
    *,
    docs_commit: str | None = None,
) -> HumanDriftReconciliation:
    raise NotImplementedError


def split_compound_words(raw: str) -> tuple[str, ...]:
    raise NotImplementedError


def extract_query_tokens(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    raise NotImplementedError


class FactsSearchIndex:
    """Ephemeral SQLite FTS5 lexical and exact-identifier search over product and seam facts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        raise NotImplementedError

    @classmethod
    def from_register(
        cls,
        register: FactsRegister,
        db_path: str | Path = ":memory:",
    ) -> FactsSearchIndex:
        raise NotImplementedError

    def search(
        self,
        query_text: str,
        *,
        surfaces: tuple[str, ...] = (),
        states: tuple[FactState, ...] = (),
        limit: int = 20,
    ) -> tuple[Fact, ...]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def compute_impact(
    register: FactsRegister,
    codes: Sequence[str],
    *,
    search_index: FactsSearchIndex | None = None,
) -> ImpactOutput:
    raise NotImplementedError
