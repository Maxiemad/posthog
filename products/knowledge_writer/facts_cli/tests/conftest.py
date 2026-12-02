"""Generic register and repository fixtures (`sample-product`, `PROD-API-F-0001`, `CLM-001`) for `facts_cli` tests."""

from __future__ import annotations

import json
import shlex
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from products.knowledge_writer.facts_cli.cli import run_cli
from products.knowledge_writer.facts_cli.types import CliResult


def code_md5(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def make_fact_row(
    *,
    product: str = "sample-product",
    fact_idx: int,
    fact_code: str,
    repo: str = "app",
    path: str,
    symbol: str,
    surface: str = "API",
    claim: str,
    quote: str,
    commit: str = "base0001",
    slice_text: str,
    start_line: int = 1,
    end_line: int = 1,
    section_key: str = "sec-limits",
    fact_type: str = "fact",
    feature_flags: tuple[str, ...] = (),
) -> dict[str, object]:
    surf_up = surface.upper()
    surf_low = surface.lower()
    md5_hex = code_md5(slice_text)
    quote_hash = hashlib.sha256(quote.encode("utf-8")).hexdigest()[:12]
    leaf_key = f"f3:{surf_low}:{repo}:{path}#{symbol}:{fact_type}:{quote_hash}"
    pin_obj = {"commit": commit, "code_hash": md5_hex, "own_runs": [[start_line, end_line]]}
    return {
        "product": product,
        "fact_idx": fact_idx,
        "fact_code": fact_code,
        "leaf_key": leaf_key,
        "def_id": f"{repo}:{path}#{symbol}",
        "repo": repo,
        "path": path,
        "symbol": symbol,
        "surface": surf_up,
        "section_key": section_key,
        "fact_type": fact_type,
        "claim": claim,
        "quote": quote,
        "port_kind": "",
        "port_dir": "",
        "port_key": "",
        "feature_flags": " ".join(feature_flags),
        "feature_flags_json": json.dumps(list(feature_flags)),
        "lines": f"{start_line}-{end_line}",
        "pin": f"{commit}-{md5_hex}",
        "pin_json": json.dumps(pin_obj, separators=(",", ":")),
    }


def make_piece(
    *,
    piece_id: str,
    claim_codes: list[str],
    line: int,
    end_line: int,
    text: str,
    state: str = "fresh",
    kind: str = "paragraph",
    sections: list[str] | None = None,
    facts: list[str] | None = None,
    cross_facts: list[str] | None = None,
    heading_path: str = "",
) -> dict[str, object]:
    return {
        "id": piece_id,
        "claimCodes": claim_codes,
        "sections": sections or [],
        "kind": kind,
        "lines": [line, end_line],
        "text": text,
        "state": state,
        "outcome": state,
        "verdict": None,
        "facts": facts or [],
        "crossFacts": cross_facts or [],
        "quote": None,
        "why": "",
        "group": None,
        "headingPath": heading_path,
    }


@dataclass(frozen=True)
class SampleWorkspace:
    root: Path
    facts_dir: Path
    docs_dir: Path
    source_dir: Path
    env: dict[str, str]

    def run(
        self,
        args: str | Sequence[str],
        *,
        role: str | None = None,
        run_id: str | None = None,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> CliResult:
        argv = shlex.split(args) if isinstance(args, str) else list(args)
        active_env = dict(self.env)
        if role is not None:
            active_env["FACTS_ROLE"] = role
        if run_id is not None:
            active_env["FACTS_RUN_ID"] = run_id
        if extra_env:
            active_env.update(extra_env)
        return run_cli(argv, stdin_text=stdin_text, env=active_env)

    def run_as(
        self,
        role: str,
        args: str | Sequence[str],
        *,
        run_id: str | None = None,
        stdin_text: str | None = None,
    ) -> CliResult:
        return self.run(args, role=role, run_id=run_id, stdin_text=stdin_text)

    def run_json(
        self,
        args: str | Sequence[str],
        *,
        role: str | None = None,
        run_id: str | None = None,
        stdin_text: str | None = None,
    ) -> dict[str, Any]:
        argv = shlex.split(args) if isinstance(args, str) else list(args)
        res = self.run(["--json", *argv], role=role, run_id=run_id, stdin_text=stdin_text)
        assert res.exit_code == 0, res.stderr
        assert res.stderr == ""
        return json.loads(res.stdout)


def given_workspace(tmp_path: Path) -> SampleWorkspace:
    facts_repo = tmp_path / "register-repo"
    facts_dir = facts_repo / "facts"
    docs_dir = tmp_path / "docs"
    source_dir = tmp_path / "app"

    for d in (
        facts_dir / "data",
        facts_dir / "outline" / "sample-product",
        facts_dir / "facts" / "sample-product",
        facts_dir / "facts" / "billing",
        facts_dir / "facts" / "alerts",
        docs_dir / ".git",
        facts_repo / ".git",
    ):
        d.mkdir(parents=True, exist_ok=True)

    validator_rs = (
        "pub fn validate_batch(payload: &[u8]) -> bool {\n"
        '    let event_tag = "$batch_item";\n'
        "    !payload.is_empty() && !event_tag.is_empty()\n"
        "}\n"
    )
    limits_rs = "pub const MAX_BATCH_BYTES: usize = 5_000_000;\n"
    session_py = (
        "class SessionQueryRunner:\n"
        "    def group_key(self) -> str:\n"
        '        return "session_key = properties.$session_key"\n'
    )
    sync_py = 'def list_legacy_syncs(team_id: int) -> list[str]:\n    return [f"sync-{team_id}"]\n'

    for rel, content in (
        ("src/ingest/validator.rs", validator_rs),
        ("src/ingest/limits.rs", limits_rs),
        ("src/queries/session_runner.py", session_py),
        ("products/sample_product/backend/legacy_sync.py", sync_py),
    ):
        target = source_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    overview_mdx = (
        "---\n"
        "title: Sample product\n"
        "---\n\n"
        "## Events and limits\n\n"
        "The service validates `$batch_item` properties before ingestion.\n\n"
        "Batch requests support payloads up to 5 MB by default.\n\n"
        "Configure legacy syncs from the Syncs endpoint.\n\n"
        "Groups batch items by `$session_key` during query execution.\n"
    )
    overview_path = docs_dir / "contents/docs/sample-product/overview.mdx"
    overview_path.parent.mkdir(parents=True, exist_ok=True)
    overview_path.write_text(overview_mdx, encoding="utf-8")

    repos_yml = {
        "app": {"repo": "acme/app", "commit": "base0001"},
        "docs": {"repo": "acme/docs", "commit": "docs0001"},
        "codeReferencedHash": "base0001",
    }
    (facts_dir / "repos.yml").write_text(yaml.safe_dump(repos_yml, sort_keys=False), encoding="utf-8")

    tool_yml = {
        "tool": {"code": "PROD", "name": "Sample Product"},
        "docs_path": "/docs/sample-product",
        "docs_roots": ["contents/docs/sample-product"],
        "repo_prefixes": {"app": ["src/ingest/", "src/queries/", "products/sample_product/"]},
        "required_seams": ["billing", "alerts"],
        "chapters": ["ch-01-overview"],
    }
    (facts_dir / "outline" / "sample-product" / "tool.yml").write_text(
        yaml.safe_dump(tool_yml, sort_keys=False), encoding="utf-8"
    )
    chapter_yml = {
        "key": "ch-01-overview",
        "code": "PROD-0",
        "title": "Overview",
        "sections": [{"key": "sec-limits", "code": "PROD-0.1", "title": "Events and limits", "refs": []}],
    }
    (facts_dir / "outline" / "sample-product" / "ch-01-overview.yml").write_text(
        yaml.safe_dump(chapter_yml, sort_keys=False), encoding="utf-8"
    )

    api_rows = [
        make_fact_row(
            fact_idx=0,
            fact_code="PROD-API-F-0001",
            path="src/ingest/validator.rs",
            symbol="validate_batch",
            claim="Validates $batch_item properties before ingestion.",
            quote='let event_tag = "$batch_item";',
            slice_text=validator_rs,
            start_line=1,
            end_line=4,
        ),
        make_fact_row(
            fact_idx=1,
            fact_code="PROD-API-F-0002",
            path="src/ingest/limits.rs",
            symbol="MAX_BATCH_BYTES",
            claim="Caps default batch payload size at 5 MB.",
            quote="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            slice_text=limits_rs,
            fact_type="limit",
        ),
        make_fact_row(
            fact_idx=2,
            fact_code="PROD-API-F-0003",
            path="src/queries/session_runner.py",
            symbol="SessionQueryRunner",
            claim="Groups batch items under $session_key.",
            quote="session_key = properties.$session_key",
            slice_text=session_py,
            start_line=1,
            end_line=3,
        ),
    ]
    py_rows = [
        make_fact_row(
            fact_idx=3,
            fact_code="PROD-PY-F-0001",
            path="products/sample_product/backend/legacy_sync.py",
            symbol="list_legacy_syncs",
            surface="PY",
            claim="Lists legacy sync connectors for a team.",
            quote="def list_legacy_syncs(team_id: int) -> list[str]:",
            slice_text=sync_py,
            start_line=1,
            end_line=2,
            fact_type="endpoint",
        )
    ]
    (facts_dir / "facts" / "sample-product" / "api.jsonl").write_text(
        "\n".join(json.dumps(r) for r in api_rows) + "\n", encoding="utf-8"
    )
    (facts_dir / "facts" / "sample-product" / "py.jsonl").write_text(
        "\n".join(json.dumps(r) for r in py_rows) + "\n", encoding="utf-8"
    )

    all_rows = [*api_rows, *py_rows]
    codes_yml = {
        "version": 3,
        "tool": "PROD",
        "surfaces": ["API", "PY", "UI"],
        "live": {"PROD-0": "ch-01-overview", "PROD-0.1": "sec-limits"},
        "titles": {"PROD-0": "Overview", "PROD-0.1": "Events and limits"},
        "slugs": {"PROD-0": "overview"},
        "leaves": {str(r["fact_code"]): str(r["leaf_key"]) for r in all_rows},
        "leafTitles": {str(r["fact_code"]): str(r["claim"]) for r in all_rows},
        "retired": [],
        "retiredLeaves": [
            {
                "code": "PROD-API-F-0010",
                "key": "f3:api:app:src/ingest/old.rs#old_helper:fact:000000000000",
                "title": "Retired historical helper.",
                "op": "retire",
                "to": [],
                "date": "2025-01-15",
                "reason": "Removed before baseline.",
                "surface": "api",
                "kind": "fact",
            }
        ],
    }
    (facts_dir / "data" / "sample-product.codes.yml").write_text(
        yaml.safe_dump(codes_yml, sort_keys=False), encoding="utf-8"
    )

    docsmap = {
        "tool": "sample-product",
        "pins": {"app": "base0001", "docs": "docs0001"},
        "totals": {
            "fresh": 4,
            "prose-backed": 0,
            "stale": 0,
            "contradicted": 0,
            "structural": 2,
            "unverified": 0,
            "unbound": 0,
        },
        "pages": [
            {
                "page": "/docs/sample-product/overview",
                "source": "contents/docs/sample-product/overview.mdx",
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id="sample-product/overview#p0",
                        claim_codes=[],
                        line=1,
                        end_line=3,
                        text="---\ntitle: Sample product\n---",
                        state="structural",
                        kind="frontmatter",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p1",
                        claim_codes=[],
                        line=5,
                        end_line=5,
                        text="## Events and limits",
                        state="structural",
                        kind="heading",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p2",
                        claim_codes=["CLM-001"],
                        line=7,
                        end_line=7,
                        text="The service validates `$batch_item` properties before ingestion.",
                        facts=["PROD-API-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p3",
                        claim_codes=["CLM-002"],
                        line=9,
                        end_line=9,
                        text="Batch requests support payloads up to 5 MB by default.",
                        facts=["PROD-API-F-0002"],
                        cross_facts=["BIL-API-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p4",
                        claim_codes=["CLM-003"],
                        line=11,
                        end_line=11,
                        text="Configure legacy syncs from the Syncs endpoint.",
                        facts=["PROD-PY-F-0001"],
                        cross_facts=["ALT-UI-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p5",
                        claim_codes=["CLM-004"],
                        line=13,
                        end_line=13,
                        text="Groups batch items by `$session_key` during query execution.",
                        facts=["PROD-API-F-0003"],
                        heading_path="Events and limits",
                    ),
                ],
            }
        ],
        "findings": [],
    }
    (facts_dir / "data" / "sample-product.docsmap.json").write_text(
        json.dumps(docsmap, indent=2) + "\n", encoding="utf-8"
    )
    (facts_dir / "data" / "sample-product.reach.json").write_text(
        json.dumps({"tool": "sample-product", "basis": "docsmap", "units": [], "files": []}, indent=2) + "\n",
        encoding="utf-8",
    )

    billing_row = make_fact_row(
        product="billing",
        fact_idx=0,
        fact_code="BIL-API-F-0001",
        path="src/billing/meter.rs",
        symbol="record_batch_units",
        claim="Meters ingested batch units for billing.",
        quote="pub fn record_batch_units()",
        slice_text="pub fn record_batch_units() {}",
    )
    alerts_row = make_fact_row(
        product="alerts",
        fact_idx=0,
        fact_code="ALT-UI-F-0001",
        path="products/alerts/frontend/SyncAlert.tsx",
        symbol="SyncAlert",
        surface="UI",
        claim="Displays alert banner when legacy sync fails.",
        quote="export function SyncAlert()",
        slice_text="export function SyncAlert() {}",
    )
    (facts_dir / "facts" / "billing" / "api.jsonl").write_text(json.dumps(billing_row) + "\n", encoding="utf-8")
    (facts_dir / "facts" / "alerts" / "ui.jsonl").write_text(json.dumps(alerts_row) + "\n", encoding="utf-8")

    env = {
        "FACTS_PRODUCT": "sample-product",
        "FACTS_REPO_DIR": str(facts_repo),
        "DOCS_REPO_DIR": str(docs_dir),
        "SOURCE_REPO_DIR": str(source_dir),
    }
    return SampleWorkspace(root=tmp_path, facts_dir=facts_dir, docs_dir=docs_dir, source_dir=source_dir, env=env)
