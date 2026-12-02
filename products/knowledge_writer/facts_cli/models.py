"""Register storage, monotonic code allocation, retirement, and completeness contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .types import Claim, Fact, Pin, ProductScopeConfig, RetiredTombstone, SeamFact, SettledRunRecord, StagedFactsChange


@dataclass
class FactsRegister:
    product: str
    prefix: str
    claim_prefix: str = ""
    code_width: int = 6
    repos: dict[str, str] = field(default_factory=dict)
    repo_slugs: dict[str, str] = field(default_factory=dict)
    code_referenced_hash: str | None = None
    structural_codes: list[str] = field(default_factory=list)
    facts: dict[str, Fact] = field(default_factory=dict)
    fact_rows: tuple[dict[str, object], ...] = ()
    retired: dict[str, RetiredTombstone] = field(default_factory=dict)
    claims: dict[str, Claim] = field(default_factory=dict)
    claim_aliases: dict[str, str] = field(default_factory=dict)
    seams: dict[str, tuple[SeamFact, ...]] = field(default_factory=dict)
    staged_runs: dict[str, StagedFactsChange] = field(default_factory=dict)
    settled_runs: dict[str, SettledRunRecord] = field(default_factory=dict)
    scope: ProductScopeConfig | None = None
    codes_meta: dict[str, object] = field(default_factory=dict)
    docsmap_meta: dict[str, object] = field(default_factory=dict)
    outline_refs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CompletenessReport:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def resolve_facts_root(facts_dir: Path) -> Path:
    raise NotImplementedError


def normalize_repo_key(repo: str, existing_repos: Mapping[str, str] | None = None) -> str:
    raise NotImplementedError


def short_sha256(text: str, length: int = 12) -> str:
    raise NotImplementedError


def format_leaf_key(surface: str, pin: Pin, kind: str = "fact") -> str:
    raise NotImplementedError


def pin_to_dict(pin: Pin) -> dict[str, object]:
    raise NotImplementedError


def fact_to_rows(product: str, fact: Fact, *, start_idx: int = 0) -> list[dict[str, object]]:
    raise NotImplementedError


def resolve_claim_id(register: FactsRegister, claim_id_or_piece_id: str) -> str | None:
    raise NotImplementedError


def load_register(facts_dir: Path, product: str) -> FactsRegister:
    raise NotImplementedError


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def parse_fact_code(code: str) -> tuple[str, str, str, int]:
    raise NotImplementedError


def mint_fact_code(
    register: FactsRegister,
    surface: str,
    *,
    kind: str = "F",
    width: int | None = None,
) -> str:
    raise NotImplementedError


def mint_claim_id(register: FactsRegister) -> str:
    raise NotImplementedError


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    raise NotImplementedError


def validate_register_completeness(
    register: FactsRegister,
    *,
    docs_dir: Path | None = None,
) -> CompletenessReport:
    raise NotImplementedError


def detect_code_comment_conflict(
    summary: str,
    quote: str,
    slice_text: str,
) -> str | None:
    raise NotImplementedError


def load_staged_change(path: Path) -> StagedFactsChange:
    raise NotImplementedError


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    raise NotImplementedError
