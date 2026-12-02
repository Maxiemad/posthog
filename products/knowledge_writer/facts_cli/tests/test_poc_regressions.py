"""Parser, model, atomic save order, and search unit tests for `facts_cli`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from unittest.mock import patch

from products.knowledge_writer.facts_cli.models import (
    detect_code_comment_conflict,
    load_register,
    mint_fact_code,
    retire_fact_code,
    save_register,
    validate_register_completeness,
)
from products.knowledge_writer.facts_cli.tools import (
    FactsSearchIndex,
    classify_pin,
    compute_impact,
    extract_query_tokens,
    inspect_feature_flag_gate,
    is_excluded_source_path,
    is_internal_execution_path,
    reconcile_human_mdx,
    slice_symbol,
    split_mdx,
)
from products.knowledge_writer.facts_cli.types import Claim, ClaimState, FactState, PinDeltaKind

from .conftest import given_workspace


def test_mdx_steps_wrapper_preserves_fenced_code_blocks() -> None:
    mdx = (
        '---\ntitle: Install client\n---\n\n<Steps>\n<Step title="Install">\n\n'
        "Install the package before initializing the client wrapper.\n\n"
        "```bash\npip install acme-sdk\n```\n\n"
        "Configure the client with your project token:\n\n"
        "```python\nfrom acme import Client\nclient = Client()\n```\n\n"
        "</Step>\n</Steps>\n"
    )
    pieces = split_mdx("contents/docs/sample-product/install.mdx", mdx)
    assert [p.kind for p in pieces].count("code") == 2
    assert [p.kind for p in pieces].count("paragraph") == 2
    wrappers = [p for p in pieces if p.kind == "jsx"]
    assert len(wrappers) == 4
    assert all(p.pre_state == ClaimState.STRUCTURAL and not p.mappable for p in wrappers)


def test_cross_facts_seam_impact_resolves_adjacent_products(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product")
    impact = compute_impact(register, ["PROD-API-F-0002", "PROD-PY-F-0001"])
    assert [p.page for p in impact.pages] == ["contents/docs/sample-product/overview.mdx"]
    assert {(s.product, s.code) for s in impact.seams} == {
        ("billing", "BIL-API-F-0001"),
        ("alerts", "ALT-UI-F-0001"),
    }


def test_feature_flag_gate_defers_unreleased_flag_only() -> None:
    added_diff = (
        "+++ b/products/sample_product/frontend/View.tsx\n"
        "+    if (!featureFlags[FEATURE_FLAGS.SAMPLE_PRODUCT_V2]) return null;\n"
    )
    assert inspect_feature_flag_gate("feat: dashboard behind a feature flag", added_diff).is_deferred_unreleased is True

    unflag_diff = (
        "--- a/products/sample_product/frontend/View.tsx\n"
        "-    if (!featureFlags[FEATURE_FLAGS.SAMPLE_PRODUCT_V2]) return null;\n"
    )
    assert inspect_feature_flag_gate("feat: ship dashboard to everyone", unflag_diff).is_deferred_unreleased is False

    ctx_diff = " const on = featureFlags[FEATURE_FLAGS.SAMPLE_PRODUCT_V2];\n-const CAP = 10;\n+const CAP = 50;\n"
    assert inspect_feature_flag_gate("fix: raise cap to 50", ctx_diff).is_deferred_unreleased is False


def test_excluded_globs_vs_internal_execution_paths() -> None:
    for excluded in (
        "products/sample_product/backend/tests/test_sync.py",
        "products/sample_product/frontend/__tests__/View.test.tsx",
        "products/sample_product/backend/migrations/0002_idx.py",
        "products/sample_product/backend/admin/sync_admin.py",
        "products/sample_product/backend/models/raw_sync_sql.py",
    ):
        assert is_excluded_source_path("app", excluded) is True

    for internal in (
        "products/sample_product/backend/services/calculator.py",
        "products/sample_product/backend/temporal/worker_io.py",
        "products/sample_product/backend/facade/summary.py",
    ):
        assert is_excluded_source_path("app", internal) is False
        assert is_internal_execution_path("app", internal) is True

    for public in (
        "products/sample_product/backend/presentation/views/sync.py",
        "products/sample_product/frontend/SyncHeader.tsx",
    ):
        assert is_internal_execution_path("app", public) is False


def test_executable_control_flow_overrides_stale_comment_claims() -> None:
    slice_text = (
        "export const handler = {\n"
        "  run: `if (response.status >= 400) { throw Error('Request failed') }`,\n"
        "  description: 'Duplicate runs are skipped gracefully while active.',\n"
        "}\n"
    )
    conflict = detect_code_comment_conflict(
        "Duplicate runs are skipped gracefully instead of failing.",
        "description: 'Duplicate runs are skipped gracefully while active.',",
        slice_text,
    )
    assert conflict is not None and "code-comment-conflict" in conflict
    assert detect_code_comment_conflict("Throws Error when status >= 400.", "status >= 400", slice_text) is None


def test_two_pass_human_mdx_reanchoring() -> None:
    page = "contents/docs/sample-product/overview.mdx"
    p1 = "The service validates `$batch_item` properties before ingestion."
    p2_old = "Batch requests support `$batch_payload` sizes up to 5 MB by default."
    p2_new = "Batch requests support `$batch_payload` sizes up to 8 MB on the ingestion endpoint."
    p3 = "Groups batch items by `$session_key` during query execution."
    prev = (
        Claim(
            claim_id="CLM-001",
            page=page,
            line=5,
            end_line=5,
            state=ClaimState.FRESH,
            text=p1,
            codes=("PROD-API-F-0001",),
        ),
        Claim(
            claim_id="CLM-002",
            page=page,
            line=7,
            end_line=7,
            state=ClaimState.FRESH,
            text=p2_old,
            codes=("PROD-API-F-0002",),
        ),
        Claim(
            claim_id="CLM-003",
            page=page,
            line=9,
            end_line=9,
            state=ClaimState.FRESH,
            text=p3,
            codes=("PROD-API-F-0003",),
        ),
    )
    edited = f"---\ntitle: Sample\n---\n\n{p1}\n\n## Sizing\n\n{p2_new}\n\n{p3}\n"
    rec = reconcile_human_mdx(prev, split_mdx(page, edited), docs_commit="docs0002")
    by_id = {c.claim_id: c for c in rec.reconciled_claims}
    assert rec.exact_same_page == 2 and rec.human_edited == 1
    assert by_id["CLM-001"].state == ClaimState.FRESH
    assert by_id["CLM-002"].state == ClaimState.UNVERIFIED_HUMAN and "8 MB" in by_id["CLM-002"].text
    assert by_id["CLM-003"].line == 11


def test_monotonic_minting_and_completeness_after_retirement(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product")
    assert mint_fact_code(register, "api") == "PROD-API-F-0011"
    assert validate_register_completeness(register, docs_dir=ws.docs_dir).ok is True

    tomb, unbound = retire_fact_code(register, "PROD-PY-F-0001", reason="Removed syncs", retired_at="2028-02-01")
    assert tomb.code == "PROD-PY-F-0001" and unbound == ("CLM-003",)
    assert validate_register_completeness(register, docs_dir=ws.docs_dir).ok is True


def test_pin_classification_same_recheck_stale_and_relocated(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, "sample-product")
    pin = reg.facts["PROD-API-F-0001"].pins[0]
    orig = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")

    assert classify_pin(pin, head_commit="c2", file_text="// header\n" + orig).kind == PinDeltaKind.SAME
    recheck_src = orig.replace("!payload.is_empty()", "payload.len() >= 2")
    assert classify_pin(pin, head_commit="c3", file_text=recheck_src).kind == PinDeltaKind.RECHECK
    stale_src = orig.replace('"$batch_item"', '"$other_item"')
    assert classify_pin(pin, head_commit="c4", file_text=stale_src).kind == PinDeltaKind.STALE
    reloc = classify_pin(pin, head_commit="c5", file_text=None, repo_files={"src/ingest/v2.rs": orig})
    assert reloc.kind == PinDeltaKind.RELOCATED and reloc.updated_pin is not None
    assert reloc.updated_pin.path == "src/ingest/v2.rs"


def test_fts5_search_and_query_tokens_with_zero_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, "sample-product")
    sliced = slice_symbol(
        "app",
        "src/queries/session_runner.py",
        (ws.source_dir / "src/queries/session_runner.py").read_text(encoding="utf-8"),
        "SessionQueryRunner",
    )
    assert sliced is not None and "$session_key" in sliced.text

    exact_ids, _ = extract_query_tokens("See [docs](/docs/sample-product/overview) for `12,000,000` on `/v1/batch`.")
    assert "12000000" in exact_ids and "/v1/batch" in exact_ids
    assert not any("/docs/" in tok for tok in exact_ids)

    idx = FactsSearchIndex.from_register(reg)
    try:
        hits = idx.search("`$session_key` SessionQueryRunner", surfaces=("api",), states=(FactState.FRESH,), limit=5)
        assert hits[0].code == "PROD-API-F-0003"
    finally:
        idx.close()
    assert capsys.readouterr().err == ""


def test_save_register_writes_repos_yml_last_atomically(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product")
    register.code_referenced_hash = "settled999"

    replaced_targets: list[tuple[str, str]] = []
    real_replace = os.replace

    def record_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replaced_targets.append((Path(src).name, Path(dst).name))
        real_replace(src, dst)

    with patch("os.replace", side_effect=record_replace):
        save_register(ws.facts_dir, register)

    dst_names = [dst for _, dst in replaced_targets]
    assert all(src.startswith(".") and src.endswith(".tmp") for src, _ in replaced_targets)
    assert "sample-product.codes.yml" in dst_names
    assert "api.jsonl" in dst_names
    assert "sample-product.docsmap.json" in dst_names
    assert dst_names[-1] == "repos.yml"
