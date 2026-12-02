"""Server-side validation and monotonic code guard for untrusted `facts-change.json` artifacts."""

from __future__ import annotations

from collections.abc import Mapping

from posthog.dataclasses import frozen

from .server_commit import BaseTree

FACTS_CHANGE_ARTIFACT_NAME = "facts-change.json"
MAX_FACTS_CHANGE_BYTES = 25 * 1024 * 1024
MAX_FACTS_FILE_BYTES = 8 * 1024 * 1024
MAX_FACTS_CHANGED_FILES = 32

PROTECTED_FACTS_ROOT_FILES = frozenset({"repos.yml", "public-tools.yml"})
VALID_BRANCH_OUTCOMES = frozenset({"pin_bump", "facts_only", "facts_and_docs"})


def protected_facts_paths(product: str) -> frozenset[str]:
    raise NotImplementedError


class FactsChangeRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@frozen
class FactsVerifiedQuote:
    code: str
    repo: str
    path: str
    quote: str


@frozen
class FactsChangeSummary:
    bumped_pins: int = 0
    updated_facts: tuple[str, ...] = ()
    retired_facts: tuple[str, ...] = ()
    minted_facts: tuple[str, ...] = ()


@frozen
class FactsChangeManifest:
    version: int
    product: str
    base_sha: str
    source_repository: str | None
    source_commit_sha: str | None
    branch_outcome: str
    summary: FactsChangeSummary
    verified_quotes: tuple[FactsVerifiedQuote, ...]
    written: Mapping[str, bytes]
    deleted: frozenset[str]
    patches: Mapping[str, str]
    run_id: str | None = None
    raw_staged_json: bytes | None = None

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(self.written) | self.deleted


def facts_change_artifact(artifacts: list) -> dict | None:
    raise NotImplementedError


def parse_facts_change(raw: bytes) -> FactsChangeManifest:
    raise NotImplementedError


def guard_facts_change(
    manifest: FactsChangeManifest,
    *,
    expected_product: str,
    product_prefix: str,
    tree: BaseTree,
    seam_codes: frozenset[str] = frozenset(),
    has_writer_change: bool = False,
) -> list[dict]:
    raise NotImplementedError
