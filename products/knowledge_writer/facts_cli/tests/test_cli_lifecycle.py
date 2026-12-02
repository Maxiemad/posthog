"""Lifecycle, role-separation, batch `--stdin`, and negative validation tests for `facts`."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from unittest.mock import patch

import yaml

from products.knowledge_writer.facts_cli.models import load_register, validate_register_completeness
from products.knowledge_writer.facts_cli.types import ClaimState, FactState

from .conftest import SampleWorkspace, given_workspace, make_piece


def _drift_limit_to_12mb(ws: SampleWorkspace, tmp_path: Path) -> Path:
    (ws.source_dir / "src/ingest/limits.rs").write_text("pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")
    patch_file = tmp_path / "limits.patch"
    patch_file.write_text(
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "-pub const MAX_BATCH_BYTES: usize = 5_000_000;\n"
        "+pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
    )
    return patch_file


def test_query_filters_by_surface_state_and_limit(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    out = ws.run_json("query 'session_key runner' --surface api --limit 3")
    top = out["matches"][0]
    assert top["code"] == "PROD-API-F-0003"
    assert top["state"] == "fresh" and top["surface"] == "api" and top["flag"] is None
    assert top["pins"][0]["symbol"] == "SessionQueryRunner"

    human = ws.run("query 'session_key runner' --state fresh")
    assert human.exit_code == 0 and "PROD-API-F-0003" in human.stdout


def test_impact_returns_pages_claims_and_seams(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    data = ws.run_json("impact PROD-API-F-0002")
    assert data["pages"][0]["page"] == "contents/docs/sample-product/overview.mdx"
    assert [c["claimId"] for c in data["pages"][0]["claims"]] == ["CLM-002"]
    assert data["seams"] == [
        {"product": "billing", "code": "BIL-API-F-0001", "summary": "Meters ingested batch units for billing."}
    ]


def test_recheck_promotes_only_after_last_stale_claim_clears(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    docsmap_path = ws.facts_dir / "data" / "sample-product.docsmap.json"
    docsmap = json.loads(docsmap_path.read_text())
    docsmap["pages"][0]["pieces"].append(
        make_piece(
            piece_id="sample-product/overview#p6",
            claim_codes=["CLM-005"],
            line=8,
            end_line=8,
            text="Every `$batch_item` payload must be non-empty.",
            facts=["PROD-API-F-0001"],
        )
    )
    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n")

    orig = (ws.source_dir / "src/ingest/validator.rs").read_text()
    (ws.source_dir / "src/ingest/validator.rs").write_text(orig.replace("!payload.is_empty()", "payload.len() >= 1"))
    chk = ws.run_json("check --repo app --commit 4317d9ad", role="judge")
    assert [f["code"] for f in chk["facts"]["recheck"]] == ["PROD-API-F-0001"]
    assert set(chk["claims"]["stale"]) == {"CLM-001", "CLM-005"}

    j1 = ws.run_json("judge CLM-001 --clear --reason 'First claim holds.'", role="judge")
    assert j1["refreshedFacts"] == []
    j2 = ws.run_json("judge CLM-005 --clear --reason 'Last claim holds.'", role="judge")
    assert j2["refreshedFacts"] == ["PROD-API-F-0001"]


def test_stale_fact_never_auto_refreshes_on_judge_clear(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    chk = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    assert [f["code"] for f in chk["facts"]["stale"]] == ["PROD-API-F-0002"]

    judged = ws.run_json("judge CLM-002 --clear --reason 'Testing stale non-promotion.'", role="judge")
    assert judged["refreshedFacts"] == []
    matches = ws.run_json("query MAX_BATCH_BYTES --state stale", role="judge")["matches"]
    assert [m["code"] for m in matches] == ["PROD-API-F-0002"]


def test_writer_propose_edit_bind_export_and_settle_merged(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    link_py = ws.source_dir / "products/sample_product/backend/links.py"
    link_py.write_text('def resolve_trace_link(span_id: str) -> str:\n    return f"/traces/{span_id}"\n')
    ws.run_json(["check", "--repo", "app", "--commit", "332cb4ac", "--diff", str(patch_file)], role="judge")
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")

    edited = ws.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-1",
    )
    assert edited["state"] == "updating" and edited["affectedClaims"] == ["CLM-002"]

    prop = ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Resolves span IDs to trace links.",
            "--pin",
            "app:products/sample_product/backend/links.py#resolve_trace_link",
            "--quote",
            "def resolve_trace_link(span_id: str) -> str:",
        ],
        role="writer",
        run_id="run-1",
    )
    assert prop["code"] == "PROD-API-F-0011"

    mdx = ws.docs_dir / "contents/docs/sample-product/overview.mdx"
    mdx.write_text(mdx.read_text() + "\nOpen trace links directly from batch spans.\n")
    bound = ws.run_json(
        "bind contents/docs/sample-product/overview.mdx --line 15 --codes PROD-API-F-0011",
        role="writer",
        run_id="run-1",
    )
    out_file = tmp_path / "register-repo" / ".git" / "facts-change.json"
    ws.run_json(["export", "--out", str(out_file)], role="writer", run_id="run-1")

    settled = ws.run_json(["settle", "run-1", "--pr", "42", "--merged", "--staged", str(out_file)], role="server")
    assert settled["codeReferencedHash"] == "332cb4ac"
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled["facts"]
    assert {"claimId": bound["claimId"], "from": "unbound", "to": "fresh"} in settled["claims"]


def test_settle_closed_burns_proposed_and_reverts_updating_to_stale(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "332cb4ac", "--diff", str(patch_file)], role="judge")
    ws.run_json("judge CLM-002 --contradicted --reason 'Raised to 12 MB.'", role="judge")
    ws.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-close",
    )
    ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Validates non-empty batch bytes.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="run-close",
    )
    out_file = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(out_file)], role="writer", run_id="run-close")

    closed = ws.run_json(["settle", "run-close", "--pr", "99", "--closed", "--staged", str(out_file)], role="server")
    assert closed["codeReferencedHash"] is None
    assert {"code": "PROD-API-F-0002", "from": "updating", "to": "stale"} in closed["facts"]
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "retired"} in closed["facts"]
    assert {"claimId": "CLM-002", "from": "contradicted", "to": "stale"} in closed["claims"]

    next_prop = ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Next run mints strictly above burned code.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="run-next",
    )
    assert next_prop["code"] == "PROD-API-F-0012"


@pytest.mark.parametrize(
    "role, cmd",
    [
        ("writer", "judge CLM-001 --clear --reason self"),
        ("writer", "groom CLM-004 --clear --reason self"),
        ("writer", "check --repo app"),
        ("writer", "settle run-1 --pr 1 --merged --staged x.json"),
        ("judge", "propose --run r1 --surface api --summary x --pin app:a.py#f --quote x"),
        ("judge", "edit PROD-API-F-0001 --run r1 --summary x"),
        ("judge", "retire PROD-PY-F-0001 --force --reason x"),
        ("judge", "export --run r1 --out out.json"),
        ("judge", "settle run-1 --pr 1 --merged --staged x.json"),
        ("server", "propose --run r1 --surface api --summary x --pin app:a.py#f --quote x"),
        ("server", "judge CLM-001 --clear --reason self"),
    ],
)
def test_role_separation_blocks_forbidden_commands(tmp_path: Path, role: str, cmd: str) -> None:
    ws = given_workspace(tmp_path)
    res = ws.run_as(role, cmd)
    assert res.exit_code == 1 and res.stderr != ""


def test_stdin_batch_groom(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    mdx = ws.docs_dir / "contents/docs/sample-product/overview.mdx"
    mdx.write_text(
        mdx.read_text().replace(
            "Groups batch items by `$session_key` during query execution.",
            "Groups batch items together by `$session_key` session property.",
        )
    )
    chk = ws.run_json("check --repo docs --commit 7bc901e2", role="judge")
    assert chk["claims"]["unverifiedHuman"] == ["CLM-004"]

    out = ws.run_json(
        "groom --stdin",
        role="judge",
        stdin_text=json.dumps({"verdicts": [{"claimId": "CLM-004", "verdict": "clear", "reason": "Matches code."}]}),
    )
    assert out["verdicts"][0]["state"] == "fresh"


def test_stdin_batch_propose_edit_and_bind(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")

    prop = ws.run_json(
        "propose --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "facts": [
                    {
                        "surface": "api",
                        "summary": "Validates non-empty batch bytes.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "src/ingest/validator.rs",
                                "symbol": "validate_batch",
                                "quote": "!payload.is_empty()",
                            }
                        ],
                    }
                ]
            }
        ),
    )
    minted = prop["facts"][0]["code"]

    edited = ws.run_json(
        "edit --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "edits": [
                    {
                        "code": "PROD-API-F-0002",
                        "summary": "Caps batch payload at 12 MB.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "src/ingest/limits.rs",
                                "symbol": "MAX_BATCH_BYTES",
                                "quote": "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
                            }
                        ],
                    }
                ]
            }
        ),
    )
    assert edited["edits"][0]["state"] == "updating"

    bound = ws.run_json(
        "bind contents/docs/sample-product/overview.mdx --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "bindings": [
                    {"line": 15, "prose": "spec#retention"},
                    {"claimId": "CLM-001", "codes": ["PROD-API-F-0001", minted]},
                ]
            }
        ),
    )
    assert bound["bindings"][0]["state"] == "prose-backed"
    assert bound["bindings"][1]["pendingRunId"] == "r-batch"


def test_export_excludes_unrelated_contradicted_claims(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    ws.run_json("judge CLM-002 --contradicted --reason 'Touched by run-a.'", role="judge")
    ws.run_json("judge CLM-004 --contradicted --reason 'Unrelated run contradiction.'", role="judge")

    ws.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-a",
    )
    staged_path = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_path)], role="writer", run_id="run-a")

    staged_json = json.loads(staged_path.read_text())
    assert staged_json["staged"]["contradicted_claims"] == ["CLM-002"]

    ws.run_json(["settle", "run-a", "--pr", "10", "--merged", "--staged", str(staged_path)], role="server")
    reg = load_register(ws.facts_dir, "sample-product")
    assert reg.claims["CLM-002"].state == ClaimState.FRESH
    assert reg.claims["CLM-004"].state == ClaimState.CONTRADICTED


def test_settle_merged_unbinds_retired_claims_and_passes_completeness(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit deadbeef", role="judge")

    server_copy = tmp_path / "server-checkout"
    shutil.copytree(tmp_path / "register-repo", server_copy / "register-repo")
    shutil.copytree(ws.docs_dir, server_copy / "docs")
    shutil.copytree(ws.source_dir, server_copy / "app")

    ws.run_json("retire PROD-PY-F-0001 --reason 'Removed sync module.'", role="writer", run_id="run-ret")
    staged_path = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_path)], role="writer", run_id="run-ret")

    server_ws = SampleWorkspace(
        root=server_copy,
        facts_dir=server_copy / "register-repo" / "facts",
        docs_dir=server_copy / "docs",
        source_dir=server_copy / "app",
        env={
            "FACTS_PRODUCT": "sample-product",
            "FACTS_REPO_DIR": str(server_copy / "register-repo"),
            "DOCS_REPO_DIR": str(server_copy / "docs"),
            "SOURCE_REPO_DIR": str(server_copy / "app"),
        },
    )
    settled = server_ws.run_json(
        ["settle", "run-ret", "--pr", "12", "--merged", "--staged", str(staged_path)], role="server"
    )
    assert {"claimId": "CLM-003", "from": "stale", "to": "unbound"} in settled["claims"]

    reg = load_register(server_ws.facts_dir, "sample-product")
    assert reg.claims["CLM-003"].state == ClaimState.UNBOUND
    assert reg.claims["CLM-003"].codes == ()
    assert validate_register_completeness(reg, docs_dir=server_ws.docs_dir).ok is True


def test_edit_rejects_fresh_gone_proposed_and_retired_facts(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert ws.run_as("writer", "edit PROD-API-F-0001 --summary 'Reject fresh.'", run_id="r1").exit_code == 1
    assert ws.run_as("writer", "edit PROD-API-F-0010 --summary 'Reject retired.'", run_id="r1").exit_code == 1

    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit c2", role="judge")
    assert ws.run_as("writer", "edit PROD-PY-F-0001 --summary 'Reject gone.'", run_id="r1").exit_code == 1

    prop = ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "New fact.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="r1",
    )
    assert ws.run_as("writer", f"edit {prop['code']} --summary 'Reject proposed.'", run_id="r1").exit_code == 1


def test_groom_and_judge_enforce_allowed_claim_states(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert ws.run_as("judge", "groom CLM-001 --clear --reason 'Fresh not allowed'").exit_code == 1

    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    assert ws.run_as("judge", "groom CLM-002 --clear --reason 'Stale not allowed'").exit_code == 1

    ws.run_json("judge CLM-002 --contradicted --reason 'Contradicted'", role="judge")
    assert ws.run_as("judge", "groom CLM-002 --clear --reason 'Contradicted not allowed'").exit_code == 1

    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Deleted'")
    assert ws.run_as("judge", "groom CLM-003 --clear --reason 'Unbound not allowed'").exit_code == 1
    assert ws.run_as("judge", "judge CLM-003 --clear --reason 'Unbound not allowed'").exit_code == 1

    mdx = ws.docs_dir / "contents/docs/sample-product/overview.mdx"
    mdx.write_text(
        mdx.read_text().replace(
            "Groups batch items by `$session_key` during query execution.",
            "Groups batch items together via `$session_key` session key.",
        )
    )
    ws.run_json("check --repo docs --commit d2", role="judge")
    assert ws.run_as("judge", "judge CLM-004 --clear --reason 'Must use groom for human edit'").exit_code == 1


def test_retire_and_settle_use_real_utc_date(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit c2", role="judge")
    fake_now = datetime(2028, 5, 19, 14, 30, tzinfo=timezone.utc)  # noqa: UP017

    with patch("products.knowledge_writer.facts_cli.commands.datetime", create=True) as mock_dt:
        mock_dt.now.return_value = fake_now
        ws.run_json("retire PROD-PY-F-0001 --reason 'Removed sync'", role="writer", run_id="r-date")
        ws.run_json(
            [
                "propose",
                "--surface",
                "api",
                "--summary",
                "Burned proposal.",
                "--pin",
                "app:src/ingest/validator.rs#validate_batch",
                "--quote",
                "!payload.is_empty()",
            ],
            role="writer",
            run_id="r-date",
        )
        staged = tmp_path / "staged.json"
        ws.run_json(["export", "--out", str(staged)], role="writer", run_id="r-date")
        ws.run_json(["settle", "r-date", "--pr", "77", "--closed", "--staged", str(staged)], role="server")

    codes_yml = yaml.safe_load((ws.facts_dir / "data" / "sample-product.codes.yml").read_text())
    dates = {item["code"]: item["date"] for item in codes_yml["retiredLeaves"]}
    assert dates["PROD-PY-F-0001"] == "2028-05-19"
    assert dates["PROD-API-F-0011"] == "2028-05-19"


def test_settle_blocks_replay_and_missing_facts(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "New fact.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="run-once",
    )
    staged = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged)], role="writer", run_id="run-once")

    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--merged", "--staged", str(staged)]).exit_code == 0
    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--closed", "--staged", str(staged)]).exit_code == 1
    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--merged", "--staged", str(staged)]).exit_code == 1

    bad_staged = tmp_path / "missing-fact.json"
    bad_staged.write_text(
        json.dumps(
            {
                "version": 1,
                "product": "sample-product",
                "run_id": "run-ghost",
                "branch_outcome": "facts_only",
                "staged": {
                    "proposed": [],
                    "updating": [
                        {
                            "code": "PROD-API-F-9999",
                            "prevState": "stale",
                            "prevSummary": "x",
                            "prevPins": [],
                            "summary": "y",
                            "pins": [],
                            "affectedClaims": [],
                        }
                    ],
                    "retired": [],
                    "bindings": [],
                    "contradicted_claims": [],
                },
                "files": [],
            }
        )
    )
    assert (
        ws.run_as("server", ["settle", "run-ghost", "--pr", "56", "--merged", "--staged", str(bad_staged)]).exit_code
        == 1
    )


def test_retire_fails_closed_when_repo_unmapped_or_source_dir_missing(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Symbol still live'", run_id="r1").exit_code == 1

    missing_env = {"SOURCE_REPO_DIR": str(tmp_path / "nonexistent-source")}
    assert (
        ws.run(
            "retire PROD-PY-F-0001 --reason 'Missing source dir'", role="writer", run_id="r1", extra_env=missing_env
        ).exit_code
        == 1
    )

    py_shard = ws.facts_dir / "facts" / "sample-product" / "py.jsonl"
    row = json.loads(py_shard.read_text())
    row["repo"] = "unmapped-sdk"
    py_shard.write_text(json.dumps(row) + "\n")
    assert ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Unmapped repo'", run_id="r1").exit_code == 1


def test_settle_closed_keeps_gone_retirement_and_reverts_forced_live_retirement(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit c2", role="judge")

    prop = ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Replacement sync helper.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="r-close",
    )
    ws.run_json(
        ["retire", "PROD-PY-F-0001", "--replaced-by", prop["code"], "--reason", "Deleted in source."],
        role="writer",
        run_id="r-close",
    )
    ws.run_json(
        ["retire", "PROD-API-F-0001", "--force", "--reason", "Tentatively superseded in docs PR."],
        role="writer",
        run_id="r-close",
    )
    staged = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged)], role="writer", run_id="r-close")

    closed = ws.run_json(["settle", "r-close", "--pr", "88", "--closed", "--staged", str(staged)], role="server")
    assert {"code": "PROD-PY-F-0001", "from": "gone", "to": "retired"} in closed["facts"]
    assert {"code": "PROD-API-F-0001", "from": "retired", "to": "fresh"} in closed["facts"]

    reg = load_register(ws.facts_dir, "sample-product")
    assert "PROD-PY-F-0001" in reg.retired and reg.retired["PROD-PY-F-0001"].replaced_by is None
    assert reg.claims["CLM-003"].state == ClaimState.UNBOUND
    assert "PROD-API-F-0001" in reg.facts and "PROD-API-F-0001" not in reg.retired
    assert reg.facts["PROD-API-F-0001"].state == FactState.FRESH
    assert reg.claims["CLM-001"].state == ClaimState.FRESH and reg.claims["CLM-001"].codes == ("PROD-API-F-0001",)
    assert validate_register_completeness(reg, docs_dir=ws.docs_dir).ok is True


@pytest.mark.parametrize(
    "bad_argv, bad_stdin, expected_exit",
    [
        (["unknown-cmd"], None, 2),
        (["propose", "--bogus-flag"], None, 2),
        (["query", "test", "--state", "not-a-state"], None, 2),
        (["judge", "CLM-001", "--clear", "--contradicted", "--reason", "x"], None, 2),
        (["propose", "--run", "r1", "--stdin"], "{invalid-json", 2),
        (
            [
                "propose",
                "--run",
                "r1",
                "--surface",
                "api",
                "--summary",
                "Missing quote",
                "--pin",
                "app:src/ingest/validator.rs#validate_batch",
                "--quote",
                "MISSING_VERBATIM_QUOTE",
            ],
            None,
            1,
        ),
    ],
)
def test_usage_errors_exit_2_and_validation_errors_exit_1(
    tmp_path: Path, bad_argv: list[str], bad_stdin: str | None, expected_exit: int
) -> None:
    ws = given_workspace(tmp_path)
    res = ws.run(bad_argv, stdin_text=bad_stdin)
    assert res.exit_code == expected_exit and res.stderr != ""
