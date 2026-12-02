"""Register storage, monotonic code allocation, retirement, and completeness logic."""

from __future__ import annotations

import os
import re
import copy
import json
import hashlib
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from .types import (
    Claim,
    ClaimState,
    Fact,
    FactState,
    FactsValidationError,
    Pin,
    ProductScopeConfig,
    RetiredTombstone,
    SeamFact,
    SettledRunRecord,
    SettleOutcome,
    StagedClaimBinding,
    StagedClaimSnapshot,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
    StagedFilePatch,
    VerifiedQuoteEntry,
)

CODE_RE = re.compile(r"^([A-Z0-9]+(?:-[A-Z0-9]+)*)-([A-Z0-9]+)-([A-Z0-9]+)-(\d+)$")
CLAIM_CODE_RE = re.compile(r"^([A-Z0-9]+(?:-[A-Z0-9]+)*)-ALL-C-(\d+)$")
CLAIM_ID_RE = re.compile(r"^CLM-(?:[A-Za-z0-9-]+-)?(\d+)$")
COMMENT_SKIP_RE = re.compile(
    r"\b(?:skip(?:ped|s)?(?:\s+gracefully)?|ignor(?:ed|es)|no-op|does\s+not\s+fail|instead\s+of\s+failing)\b",
    re.IGNORECASE,
)
EXEC_THROW_RE = re.compile(r"\b(?:throw\s+(?:new\s+)?\w*Error|raise\s+\w+|status\s*>=\s*400)\b")
COMMENT_OR_DESC_LINE_RE = re.compile(r"^\s*(?://|#|/\*|\*|description\s*:|['\"]description['\"]\s*:)")

DEFAULT_REPO_GH: Mapping[str, str] = {
    "posthog": "PostHog/posthog",
    "posthog-js": "PostHog/posthog-js",
    "posthog-ios": "PostHog/posthog-ios",
    "posthog-android": "PostHog/posthog-android",
    "posthog-flutter": "PostHog/posthog-flutter",
    "posthog-python": "PostHog/posthog-python",
    "posthog-rs": "PostHog/posthog-rs",
    "posthog-go": "PostHog/posthog-go",
    "posthog-ruby": "PostHog/posthog-ruby",
    "posthog-php": "PostHog/posthog-php",
    "posthog-dotnet": "PostHog/posthog-dotnet",
    "posthog-java": "PostHog/posthog-java",
    "posthog-elixir": "PostHog/posthog-elixir",
    "posthog-com": "PostHog/posthog.com",
    "sdk-specs": "PostHog/sdk-specs",
}

REGISTER_ROW_KEYS: tuple[str, ...] = (
    "product",
    "fact_idx",
    "fact_code",
    "leaf_key",
    "def_id",
    "repo",
    "path",
    "symbol",
    "surface",
    "section_key",
    "fact_type",
    "claim",
    "quote",
    "port_kind",
    "port_dir",
    "port_key",
    "feature_flags",
    "feature_flags_json",
    "lines",
    "pin",
    "pin_json",
)

_JSONL_SHARD_CACHE: dict[tuple[str, int, int], tuple[dict[str, object], ...]] = {}
_SEAM_SHARD_CACHE: dict[tuple[str, int, int], tuple[SeamFact, ...]] = {}
_OUTLINE_REFS_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...]], dict[str, str]] = {}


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
    if (
        (facts_dir / "repos.yml").is_file()
        or (facts_dir / "public-tools.yml").is_file()
        or (facts_dir / "data").is_dir()
    ):
        return facts_dir
    nested = facts_dir / "facts"
    if nested.is_dir():
        return nested
    return facts_dir


def normalize_repo_key(repo: str, existing_repos: Mapping[str, str] | None = None) -> str:
    short = repo.strip().rsplit("/", 1)[-1]
    if short == "posthog.com":
        if existing_repos is not None and "posthog.com" in existing_repos and "posthog-com" not in existing_repos:
            return "posthog.com"
        return "posthog-com"
    return short


def _default_repo_slug(repo_key: str) -> str:
    if repo_key in DEFAULT_REPO_GH:
        return DEFAULT_REPO_GH[repo_key]
    if repo_key == "posthog.com":
        return "PostHog/posthog.com"
    return f"PostHog/{repo_key}"


def _staged_runs_dir(facts_root: Path, product: str) -> Path:
    repo_root = facts_root.parent if facts_root.name == "facts" else facts_root
    git_dir = repo_root / ".git"
    base = git_dir if git_dir.is_dir() else facts_root
    return base / "facts-runs" / product


def parse_fact_code(code: str) -> tuple[str, str, str, int]:
    match = CODE_RE.match(code.strip())
    if match is None:
        raise FactsValidationError(f"Invalid fact code format: {code!r}")
    return match.group(1), match.group(2), match.group(3), int(match.group(4))


def short_sha256(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def format_leaf_key(surface: str, pin: Pin, kind: str = "fact") -> str:
    return f"f3:{surface.lower()}:{pin.repo}:{pin.path}#{pin.symbol}:{kind}:{short_sha256(pin.quote)}"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_lines_range(lines_val: object) -> tuple[int | None, int | None]:
    if isinstance(lines_val, list) and len(lines_val) >= 2:
        s_val, e_val = lines_val[0], lines_val[1]
        if isinstance(s_val, int) and isinstance(e_val, int):
            return s_val, e_val
    if isinstance(lines_val, str) and lines_val.strip():
        parts = lines_val.strip().split("-")
        try:
            start = int(parts[0])
            end = int(parts[-1])
            return start, end
        except ValueError:
            return None, None
    return None, None


def _parse_pin_row(row: Mapping[str, object]) -> Pin:
    commit = ""
    md5_hex = ""
    start_line, end_line = _parse_lines_range(row.get("lines"))

    pin_json_raw = row.get("pin_json")
    if isinstance(pin_json_raw, str) and pin_json_raw.strip():
        try:
            parsed_pin = json.loads(pin_json_raw)
        except ValueError:
            parsed_pin = None
        if isinstance(parsed_pin, dict):
            commit = str(parsed_pin.get("commit") or "")
            md5_hex = str(parsed_pin.get("code_hash") or parsed_pin.get("codeHash") or "")
            own_runs = parsed_pin.get("own_runs")
            if start_line is None and isinstance(own_runs, list) and own_runs:
                first_run, last_run = own_runs[0], own_runs[-1]
                if isinstance(first_run, list) and len(first_run) >= 1 and isinstance(first_run[0], int):
                    start_line = first_run[0]
                if isinstance(last_run, list) and len(last_run) >= 2 and isinstance(last_run[1], int):
                    end_line = last_run[1]

    pin_str = row.get("pin")
    if (not commit or not md5_hex) and isinstance(pin_str, str) and "-" in pin_str:
        dash_idx = pin_str.rfind("-")
        if dash_idx > 0:
            commit = commit or pin_str[:dash_idx]
            md5_hex = md5_hex or pin_str[dash_idx + 1 :]

    return Pin(
        repo=str(row.get("repo") or ""),
        path=str(row.get("path") or ""),
        symbol=str(row.get("symbol") or ""),
        commit=commit,
        md5=md5_hex,
        quote=str(row.get("quote") or ""),
        start_line=start_line,
        end_line=end_line,
    )


def _pin_from_dict(raw: dict[str, object]) -> Pin:
    start_raw = raw.get("startLine", raw.get("start_line"))
    end_raw = raw.get("endLine", raw.get("end_line"))
    return Pin(
        repo=str(raw["repo"]),
        path=str(raw["path"]),
        symbol=str(raw["symbol"]),
        commit=str(raw.get("commit") or ""),
        md5=str(raw.get("md5") or ""),
        quote=str(raw.get("quote") or ""),
        start_line=int(start_raw) if isinstance(start_raw, int) else None,
        end_line=int(end_raw) if isinstance(end_raw, int) else None,
    )


def pin_to_dict(pin: Pin) -> dict[str, object]:
    payload: dict[str, object] = {
        "repo": pin.repo,
        "path": pin.path,
        "symbol": pin.symbol,
        "commit": pin.commit,
        "md5": pin.md5,
        "quote": pin.quote,
    }
    if pin.start_line is not None:
        payload["startLine"] = pin.start_line
    if pin.end_line is not None:
        payload["endLine"] = pin.end_line
    return payload


def _extract_flag_from_row(row: Mapping[str, object]) -> str | None:
    ff_json = row.get("feature_flags_json")
    if isinstance(ff_json, str) and ff_json.strip():
        try:
            parsed = json.loads(ff_json)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and parsed:
            first = parsed[0]
            if isinstance(first, str) and first:
                return first
            if isinstance(first, dict) and isinstance(first.get("flag"), str) and first["flag"]:
                return str(first["flag"])
    ff_text = row.get("feature_flags")
    if isinstance(ff_text, str) and ff_text.strip():
        return ff_text.strip().split()[0]
    return None


def _fact_from_rows(code: str, rows: list[dict[str, object]]) -> Fact:
    first = rows[0]
    seen_pin_keys: set[tuple[str, str, str, str]] = set()
    pins: list[Pin] = []
    for r in rows:
        pin = _parse_pin_row(r)
        key = (pin.repo, pin.path, pin.symbol, pin.quote)
        if key not in seen_pin_keys:
            seen_pin_keys.add(key)
            pins.append(pin)

    prev_pins_raw = first.get("prev_pins")
    prev_pins = (
        tuple(_pin_from_dict(item) for item in prev_pins_raw if isinstance(item, dict))
        if isinstance(prev_pins_raw, list)
        else ()
    )
    state_raw = first.get("state")
    prev_state_raw = first.get("prev_state")
    run_id_raw = first.get("run_id")
    prev_claim_raw = first.get("prev_claim")
    replaced_by_raw = first.get("replaced_by")
    retire_reason_raw = first.get("retire_reason")

    return Fact(
        code=code,
        state=FactState(str(state_raw)) if isinstance(state_raw, str) and state_raw else FactState.FRESH,
        surface=str(first.get("surface") or "API").lower(),
        summary=str(first.get("claim") or ""),
        pins=tuple(pins),
        flag=_extract_flag_from_row(first),
        kind=str(first.get("fact_type") or "fact"),
        run_id=str(run_id_raw) if isinstance(run_id_raw, str) and run_id_raw else None,
        prev_state=FactState(str(prev_state_raw)) if isinstance(prev_state_raw, str) and prev_state_raw else None,
        prev_summary=str(prev_claim_raw) if isinstance(prev_claim_raw, str) else None,
        prev_pins=prev_pins,
        replaced_by=str(replaced_by_raw) if isinstance(replaced_by_raw, str) and replaced_by_raw else None,
        retire_reason=str(retire_reason_raw) if isinstance(retire_reason_raw, str) else None,
        internal_execution=bool(first.get("internal_execution", False)),
        leaf_key=str(first.get("leaf_key") or code),
        section_key=str(first.get("section_key") or ""),
        raw_rows=tuple(rows),
    )


def _format_pin_fields(pin: Pin, prev_pin_json: object = None) -> tuple[str, str, str | None]:
    lines_str = (
        f"{pin.start_line}-{pin.end_line}"
        if pin.start_line is not None and pin.end_line is not None
        else (f"{pin.start_line}-{pin.start_line}" if pin.start_line is not None else "")
    )
    pin_str = f"{pin.commit}-{pin.md5}" if pin.commit and pin.md5 else (pin.commit or "")
    own_runs: list[list[int]] = []
    if pin.start_line is not None:
        own_runs = [[pin.start_line, pin.end_line if pin.end_line is not None else pin.start_line]]
    elif isinstance(prev_pin_json, str) and prev_pin_json.strip():
        try:
            old_obj = json.loads(prev_pin_json)
            if isinstance(old_obj, dict) and isinstance(old_obj.get("own_runs"), list):
                own_runs = old_obj["own_runs"]
        except ValueError:
            own_runs = []

    if prev_pin_json is None and not own_runs and not pin.commit:
        return lines_str, pin_str, None

    pin_obj: dict[str, object] = {"commit": pin.commit, "code_hash": pin.md5}
    if own_runs:
        pin_obj["own_runs"] = own_runs
    return lines_str, pin_str, json.dumps(pin_obj, separators=(",", ":"))


def _attach_lifecycle_fields(row: dict[str, object], fact: Fact) -> dict[str, object]:
    out = {k: row[k] for k in REGISTER_ROW_KEYS if k in row}
    if fact.state != FactState.FRESH:
        out["state"] = fact.state.value
    if fact.run_id is not None:
        out["run_id"] = fact.run_id
    if fact.prev_state is not None:
        out["prev_state"] = fact.prev_state.value
    if fact.prev_summary is not None:
        out["prev_claim"] = fact.prev_summary
    if fact.prev_pins:
        out["prev_pins"] = [pin_to_dict(p) for p in fact.prev_pins]
    if fact.replaced_by is not None:
        out["replaced_by"] = fact.replaced_by
    if fact.retire_reason is not None:
        out["retire_reason"] = fact.retire_reason
    if fact.internal_execution:
        out["internal_execution"] = True
    return out


def _is_untouched_fact(fact: Fact) -> bool:
    if not fact.raw_rows or fact.state != FactState.FRESH or fact.run_id is not None:
        return False
    if fact.prev_state is not None or fact.prev_summary is not None or fact.prev_pins:
        return False
    if fact.replaced_by is not None or fact.retire_reason is not None or fact.internal_execution:
        return False
    first = fact.raw_rows[0]
    if any(k in first for k in ("state", "run_id", "prev_state", "prev_claim", "prev_pins")):
        return False
    if str(first.get("claim") or "") != fact.summary:
        return False
    orig_pins: list[Pin] = []
    seen: set[tuple[str, str, str, str]] = set()
    for r in fact.raw_rows:
        p = _parse_pin_row(r)
        k = (p.repo, p.path, p.symbol, p.quote)
        if k not in seen:
            seen.add(k)
            orig_pins.append(p)
    return tuple(orig_pins) == fact.pins


def fact_to_rows(product: str, fact: Fact, *, start_idx: int = 0) -> list[dict[str, object]]:
    if _is_untouched_fact(fact):
        return [dict(r) for r in fact.raw_rows]

    surf_up = fact.surface.upper()
    surf_low = fact.surface.lower()
    if fact.raw_rows and len(fact.pins) == 1:
        pin = fact.pins[0]
        updated_rows: list[dict[str, object]] = []
        for r in fact.raw_rows:
            base = dict(r)
            lines_str, pin_str, pin_json_str = _format_pin_fields(pin, base.get("pin_json"))
            base["product"] = product
            base["fact_code"] = fact.code
            base["def_id"] = f"{pin.repo}:{pin.path}#{pin.symbol}"
            base["repo"] = pin.repo
            base["path"] = pin.path
            base["symbol"] = pin.symbol
            base["surface"] = surf_up
            base["fact_type"] = fact.kind
            base["claim"] = fact.summary
            base["quote"] = pin.quote
            base["lines"] = lines_str or str(base.get("lines") or "")
            base["pin"] = pin_str
            base["pin_json"] = pin_json_str if base.get("pin_json") is not None else None
            updated_rows.append(_attach_lifecycle_fields(base, fact))
        return updated_rows

    flags_list = [fact.flag] if fact.flag else []
    pins_to_emit = fact.pins or (Pin(repo="posthog", path="", symbol="", commit="", md5="", quote=""),)
    built: list[dict[str, object]] = []
    for offset, pin in enumerate(pins_to_emit):
        leaf_key = fact.leaf_key or format_leaf_key(surf_low, pin, fact.kind)
        lines_str, pin_str, pin_json_str = _format_pin_fields(pin, "{}")
        raw_row: dict[str, object] = {
            "product": product,
            "fact_idx": start_idx + offset,
            "fact_code": fact.code,
            "leaf_key": leaf_key if offset == 0 else f"{leaf_key}:{offset}",
            "def_id": f"{pin.repo}:{pin.path}#{pin.symbol}",
            "repo": pin.repo,
            "path": pin.path,
            "symbol": pin.symbol,
            "surface": surf_up,
            "section_key": fact.section_key,
            "fact_type": fact.kind,
            "claim": fact.summary,
            "quote": pin.quote,
            "port_kind": "",
            "port_dir": "",
            "port_key": "",
            "feature_flags": fact.flag or "",
            "feature_flags_json": json.dumps(flags_list),
            "lines": lines_str,
            "pin": pin_str,
            "pin_json": pin_json_str,
        }
        built.append(_attach_lifecycle_fields(raw_row, fact))
    return built


def _load_scope_config(facts_root: Path, product: str) -> tuple[ProductScopeConfig | None, int | None]:
    tool_file = facts_root / "outline" / product / "tool.yml"
    if not tool_file.is_file():
        return None, None
    loaded = yaml.safe_load(tool_file.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return None, None

    tool_field = loaded.get("tool")
    if isinstance(tool_field, dict) and isinstance(tool_field.get("code"), str):
        prefix = str(tool_field["code"])
    elif isinstance(tool_field, str) and tool_field:
        prefix = tool_field
    else:
        prefix = str(loaded.get("prefix") or "FACT")

    raw_prefixes = loaded.get("repo_prefixes")
    repo_prefixes: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_prefixes, dict):
        for repo_key, paths in raw_prefixes.items():
            if isinstance(paths, list):
                repo_prefixes[str(repo_key)] = tuple(str(p) for p in paths)

    docs_roots_raw = loaded.get("docs_roots")
    docs_path_raw = loaded.get("docs_path")
    if isinstance(docs_roots_raw, list) and docs_roots_raw:
        docs_roots = tuple(str(r) for r in docs_roots_raw)
    elif isinstance(docs_path_raw, str) and docs_path_raw.strip("/"):
        docs_roots = (f"contents/{docs_path_raw.strip('/')}",)
    else:
        docs_roots = ("contents/docs",)

    seams_raw = loaded.get("required_seams")
    seams = tuple(str(s) for s in seams_raw) if isinstance(seams_raw, list) else ()
    excl_raw = loaded.get("excluded_patterns", loaded.get("exclusions"))
    excluded: list[str] = []
    if isinstance(excl_raw, list):
        for item in excl_raw:
            if isinstance(item, str):
                excluded.append(item)
            elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
                excluded.append(str(item["pattern"]))
    raw_width = loaded.get("code_width")
    explicit_width = int(raw_width) if isinstance(raw_width, int) else None
    cfg = ProductScopeConfig(
        product=product,
        prefix=prefix,
        claim_prefix=prefix,
        docs_roots=docs_roots,
        repo_prefixes=repo_prefixes or None,
        required_seams=seams,
        excluded_patterns=tuple(excluded),
    )
    return cfg, explicit_width


def _load_retired_map(codes_data: Mapping[str, object]) -> dict[str, RetiredTombstone]:
    retired: dict[str, RetiredTombstone] = {}
    raw_leaves = codes_data.get("retiredLeaves")
    if isinstance(raw_leaves, list):
        for entry in raw_leaves:
            if not isinstance(entry, dict) or not entry.get("code"):
                continue
            code = str(entry["code"])
            surf_raw = entry.get("surface")
            if isinstance(surf_raw, str) and surf_raw:
                surf = surf_raw.lower()
            else:
                match = CODE_RE.match(code)
                surf = match.group(2).lower() if match is not None else "api"
            to_raw = entry.get("to")
            repl: str | None = None
            if isinstance(to_raw, list) and to_raw and isinstance(to_raw[0], str) and to_raw[0]:
                repl = str(to_raw[0])
            elif isinstance(entry.get("replacedBy"), str) and entry.get("replacedBy"):
                repl = str(entry["replacedBy"])
            run_id = entry.get("runId")
            retired[code] = RetiredTombstone(
                code=code,
                surface=surf,
                kind=str(entry.get("kind") or "fact"),
                summary=str(entry.get("title") or entry.get("summary") or ""),
                reason=str(entry.get("reason") or ""),
                retired_at=str(entry.get("date") or entry.get("retiredAt") or ""),
                replaced_by=repl,
                run_id=str(run_id) if isinstance(run_id, str) and run_id else None,
                leaf_key=str(entry.get("key") or code),
                op=str(entry.get("op") or "retire"),
            )
    return retired


def _load_settled_runs(codes_data: Mapping[str, object]) -> dict[str, SettledRunRecord]:
    settled: dict[str, SettledRunRecord] = {}
    raw_settled = codes_data.get("settledRuns")
    if isinstance(raw_settled, dict):
        for run_key, entry in raw_settled.items():
            if not isinstance(entry, dict) or not str(run_key):
                continue
            try:
                outcome = SettleOutcome(str(entry.get("outcome") or "merged"))
                pr_num = int(entry["pr"])
            except (KeyError, TypeError, ValueError):
                continue
            settled[str(run_key)] = SettledRunRecord(
                run_id=str(run_key),
                pr=pr_num,
                outcome=outcome,
                settled_at=str(entry.get("settledAt") or ""),
            )
    return settled


def _source_to_page_url(source_or_url: str) -> str:
    cleaned = source_or_url.strip()
    if cleaned.startswith("/docs/"):
        return cleaned
    rel = cleaned.removeprefix("contents/")
    for suffix in ("/index.mdx", "/index.md", ".mdx", ".md"):
        if rel.endswith(suffix):
            rel = rel[: -len(suffix)]
            break
    return "/" + rel.lstrip("/")


def _page_url_to_source(page_url: str) -> str:
    if page_url.startswith("contents/"):
        return page_url
    trimmed = page_url.strip("/")
    return f"contents/{trimmed}.mdx"


def _load_outline_ref_map(facts_root: Path, product: str) -> dict[str, str]:
    outline_dir = facts_root / "outline" / product
    tool_file = outline_dir / "tool.yml"
    if not tool_file.is_file():
        return {}
    yml_files = sorted(outline_dir.glob("*.yml"))
    sig = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in yml_files)
    cache_key = (str(outline_dir.resolve()), sig)
    cached = _OUTLINE_REFS_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    tool_doc = yaml.safe_load(tool_file.read_text(encoding="utf-8"))
    chapters = tool_doc.get("chapters") if isinstance(tool_doc, dict) else None
    ch_files = (
        [outline_dir / f"{ch_key}.yml" for ch_key in chapters if isinstance(ch_key, str)]
        if isinstance(chapters, list) and chapters
        else [p for p in yml_files if p.name != "tool.yml"]
    )
    ref_map: dict[str, str] = {}
    for ch_path in ch_files:
        if not ch_path.is_file():
            continue
        ch_doc = yaml.safe_load(ch_path.read_text(encoding="utf-8"))
        sections = ch_doc.get("sections") if isinstance(ch_doc, dict) else None
        if not isinstance(sections, list):
            continue
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            skey = sec.get("key")
            refs = sec.get("refs")
            if not isinstance(skey, str) or not skey or not isinstance(refs, list):
                continue
            for idx, ref in enumerate(refs):
                if not isinstance(ref, dict):
                    continue
                code = ref.get("code") or ref.get("factCode") or ref.get("id")
                if isinstance(code, str) and code:
                    ref_map[f"{skey}#{idx + 1}"] = code
    _OUTLINE_REFS_CACHE[cache_key] = ref_map
    return dict(ref_map)


def _resolve_piece_fact_codes(facts_raw: object, outline_refs: Mapping[str, str]) -> tuple[str, ...]:
    if not isinstance(facts_raw, list):
        return ()
    resolved: list[str] = []
    seen: set[str] = set()
    for item in facts_raw:
        raw_str = str(item)
        code = outline_refs.get(raw_str, raw_str)
        if code and code not in seen:
            seen.add(code)
            resolved.append(code)
    return tuple(resolved)


def _load_claims_from_docsmap(
    docsmap_path: Path,
    outline_refs: Mapping[str, str],
) -> tuple[dict[str, Claim], dict[str, str], dict[str, object]]:
    claims: dict[str, Claim] = {}
    aliases: dict[str, str] = {}
    if not docsmap_path.is_file():
        return claims, aliases, {}
    raw_map = json.loads(docsmap_path.read_text(encoding="utf-8"))
    if not isinstance(raw_map, dict):
        return claims, aliases, {}
    pages = raw_map.get("pages")
    if not isinstance(pages, list):
        return claims, aliases, raw_map

    for page_obj in pages:
        if not isinstance(page_obj, dict):
            continue
        page_url = str(page_obj.get("page") or "")
        source_path = str(page_obj.get("source") or _page_url_to_source(page_url))
        pieces = page_obj.get("pieces")
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            state_str = str(piece.get("state") or "fresh")
            if state_str == ClaimState.STRUCTURAL.value:
                continue
            piece_id = str(piece.get("id") or "")
            ccodes = piece.get("claimCodes")
            cid = (
                str(ccodes[0])
                if isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]
                else piece_id
            )
            if not cid:
                continue
            aliases[cid] = cid
            if piece_id:
                aliases[piece_id] = cid
            start_line, end_line = _parse_lines_range(piece.get("lines"))
            line_num = start_line if start_line is not None else 1
            facts_raw = piece.get("facts")
            cross_raw = piece.get("crossFacts")
            prose_raw = piece.get("proseRef")
            pending_raw = piece.get("pendingRunId")
            prev_raw = piece.get("prevState")
            reason_raw = piece.get("reason")
            claims[cid] = Claim(
                claim_id=cid,
                page=source_path,
                line=line_num,
                end_line=end_line if end_line is not None else line_num,
                state=ClaimState(state_str),
                text=str(piece.get("text") or ""),
                codes=_resolve_piece_fact_codes(facts_raw, outline_refs),
                cross_codes=tuple(str(c) for c in cross_raw) if isinstance(cross_raw, list) else (),
                prose_ref=str(prose_raw) if isinstance(prose_raw, str) and prose_raw else None,
                pending_run_id=str(pending_raw) if isinstance(pending_raw, str) and pending_raw else None,
                prev_state=ClaimState(str(prev_raw)) if isinstance(prev_raw, str) and prev_raw else None,
                heading_path=str(piece.get("headingPath") or ""),
                reason=str(reason_raw) if isinstance(reason_raw, str) else None,
                page_url=page_url,
                piece_id=piece_id,
            )
    return claims, aliases, raw_map


def resolve_claim_id(register: FactsRegister, claim_id_or_piece_id: str) -> str | None:
    if claim_id_or_piece_id in register.claims:
        return claim_id_or_piece_id
    mapped = register.claim_aliases.get(claim_id_or_piece_id)
    if mapped is not None and mapped in register.claims:
        return mapped
    return None


def _read_jsonl_shard_cached(shard_path: Path) -> tuple[dict[str, object], ...]:
    stat = shard_path.stat()
    cache_key = (str(shard_path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _JSONL_SHARD_CACHE.get(cache_key)
    if cached is not None:
        return cached
    rows: list[dict[str, object]] = []
    for line in shard_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, dict) and parsed.get("fact_code"):
            rows.append(parsed)
    result = tuple(rows)
    _JSONL_SHARD_CACHE[cache_key] = result
    return result


def _read_seam_shard_cached(shard_path: Path, fallback_product: str) -> tuple[SeamFact, ...]:
    stat = shard_path.stat()
    cache_key = (str(shard_path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _SEAM_SHARD_CACHE.get(cache_key)
    if cached is not None:
        return cached
    items: list[SeamFact] = []
    for row in _read_jsonl_shard_cached(shard_path):
        code = str(row.get("fact_code") or "")
        if not code:
            continue
        items.append(
            SeamFact(
                product=str(row.get("product") or fallback_product),
                code=code,
                summary=str(row.get("claim") or ""),
                surface=str(row.get("surface") or "API").lower(),
                repo=str(row.get("repo") or ""),
                path=str(row.get("path") or ""),
                symbol=str(row.get("symbol") or ""),
            )
        )
    result = tuple(items)
    _SEAM_SHARD_CACHE[cache_key] = result
    return result


def _load_seams(facts_root: Path, current_product: str) -> dict[str, tuple[SeamFact, ...]]:
    facts_parent = facts_root / "facts"
    seams: dict[str, tuple[SeamFact, ...]] = {}
    if not facts_parent.is_dir():
        return seams
    for prod_dir in sorted(facts_parent.iterdir()):
        if not prod_dir.is_dir() or prod_dir.name == current_product:
            continue
        seen_codes: set[str] = set()
        merged: list[SeamFact] = []
        for shard in sorted(prod_dir.glob("*.jsonl")):
            for sf in _read_seam_shard_cached(shard, prod_dir.name):
                if sf.code not in seen_codes:
                    seen_codes.add(sf.code)
                    merged.append(sf)
        if merged:
            seams[prod_dir.name] = tuple(merged)
    return seams


def _infer_code_width(explicit_width: int | None, all_codes: list[str]) -> int:
    if explicit_width is not None:
        return explicit_width
    widths: list[int] = []
    for code in all_codes:
        match = CODE_RE.match(code)
        if match is not None and match.group(3) == "F":
            widths.append(len(match.group(4)))
    return max(widths) if widths else 6


def _infer_prefix(
    codes_dict: Mapping[str, object], scope_cfg: ProductScopeConfig | None, all_codes: list[str], product: str
) -> str:
    tool_val = codes_dict.get("tool")
    if isinstance(tool_val, str) and tool_val:
        return tool_val
    if scope_cfg is not None and scope_cfg.prefix and scope_cfg.prefix != "FACT":
        return scope_cfg.prefix
    for code in all_codes:
        match = CODE_RE.match(code)
        if match is not None:
            return match.group(1)
    return product.upper()


def load_register(facts_dir: Path, product: str) -> FactsRegister:
    facts_root = resolve_facts_root(facts_dir)
    shards_dir = facts_root / "facts" / product
    codes_file = facts_root / "data" / f"{product}.codes.yml"
    docsmap_file = facts_root / "data" / f"{product}.docsmap.json"
    outline_dir = facts_root / "outline" / product

    if not shards_dir.is_dir() and not codes_file.is_file() and not outline_dir.is_dir():
        raise FactsValidationError(f"Unknown product register: {product!r} under {facts_root}")

    scope_cfg, explicit_width = _load_scope_config(facts_root, product)

    repos_file = facts_root / "repos.yml"
    repos_raw = yaml.safe_load(repos_file.read_text(encoding="utf-8")) if repos_file.is_file() else {}
    repos: dict[str, str] = {}
    repo_slugs: dict[str, str] = {}
    code_ref_hash: str | None = None
    if isinstance(repos_raw, dict):
        for k, v in repos_raw.items():
            key_str = str(k)
            if key_str == "codeReferencedHash":
                code_ref_hash = str(v) if isinstance(v, str) and v else None
            elif isinstance(v, dict):
                commit_val = v.get("commit")
                repo_val = v.get("repo")
                if isinstance(commit_val, str):
                    repos[key_str] = commit_val
                if isinstance(repo_val, str) and repo_val:
                    repo_slugs[key_str] = repo_val
            elif isinstance(v, str):
                repos[key_str] = v
                repo_slugs[key_str] = _default_repo_slug(key_str)

    codes_raw = yaml.safe_load(codes_file.read_text(encoding="utf-8")) if codes_file.is_file() else {}
    codes_dict: dict[str, object] = codes_raw if isinstance(codes_raw, dict) else {}
    live_raw = codes_dict.get("live")
    structural_codes = [str(k) for k in live_raw] if isinstance(live_raw, dict) else []
    retired = _load_retired_map(codes_dict)
    settled_runs = _load_settled_runs(codes_dict)

    all_rows: list[dict[str, object]] = []
    rows_by_code: dict[str, list[dict[str, object]]] = {}
    if shards_dir.is_dir():
        for shard in sorted(shards_dir.glob("*.jsonl")):
            for row in _read_jsonl_shard_cached(shard):
                code = str(row["fact_code"])
                all_rows.append(row)
                rows_by_code.setdefault(code, []).append(row)

    facts: dict[str, Fact] = {code: _fact_from_rows(code, code_rows) for code, code_rows in rows_by_code.items()}
    outline_refs = _load_outline_ref_map(facts_root, product)
    claims, claim_aliases, docsmap_meta = _load_claims_from_docsmap(docsmap_file, outline_refs)
    seams = _load_seams(facts_root, product)

    staged_runs: dict[str, StagedFactsChange] = {}
    runs_dir = _staged_runs_dir(facts_root, product)
    if runs_dir.is_dir():
        for run_file in sorted(runs_dir.glob("*.json")):
            staged = load_staged_change(run_file)
            staged_runs[staged.run_id] = staged

    leaves_raw = codes_dict.get("leaves")
    leaf_keys = [str(k) for k in leaves_raw] if isinstance(leaves_raw, dict) else []
    known_codes = [*facts.keys(), *retired.keys(), *leaf_keys]
    prefix = _infer_prefix(codes_dict, scope_cfg, known_codes, product)
    code_width = _infer_code_width(explicit_width, known_codes)

    return FactsRegister(
        product=product,
        prefix=prefix,
        claim_prefix=prefix,
        code_width=code_width,
        repos=repos,
        repo_slugs=repo_slugs,
        code_referenced_hash=code_ref_hash,
        structural_codes=structural_codes,
        facts=facts,
        fact_rows=tuple(all_rows),
        retired=retired,
        claims=claims,
        claim_aliases=claim_aliases,
        seams=seams,
        staged_runs=staged_runs,
        settled_runs=settled_runs,
        scope=scope_cfg,
        codes_meta=codes_dict,
        docsmap_meta=docsmap_meta,
        outline_refs=outline_refs,
    )


def _save_repos_yml(facts_root: Path, register: FactsRegister) -> None:
    repos_file = facts_root / "repos.yml"
    had_code_ref = False
    if repos_file.is_file():
        existing_raw = yaml.safe_load(repos_file.read_text(encoding="utf-8"))
        if isinstance(existing_raw, dict) and "codeReferencedHash" in existing_raw:
            had_code_ref = True

    repos_out: dict[str, object] = {}
    for repo_key, commit_sha in register.repos.items():
        slug = register.repo_slugs.get(repo_key) or _default_repo_slug(repo_key)
        repos_out[repo_key] = {"repo": slug, "commit": commit_sha}
    if register.code_referenced_hash is not None or had_code_ref:
        repos_out["codeReferencedHash"] = register.code_referenced_hash
    _atomic_write_text(repos_file, yaml.safe_dump(repos_out, sort_keys=False))


def _save_codes_yml(facts_root: Path, register: FactsRegister) -> None:
    codes_file = facts_root / "data" / f"{register.product}.codes.yml"
    if not register.codes_meta and not codes_file.is_file() and not register.retired and not register.settled_runs:
        return

    codes_out: dict[str, object] = copy.deepcopy(register.codes_meta) if register.codes_meta else {}
    codes_out.setdefault("version", 3)
    codes_out["tool"] = register.prefix

    surfaces_raw = codes_out.get("surfaces")
    surfaces: list[str] = [str(s) for s in surfaces_raw] if isinstance(surfaces_raw, list) else []
    for fact in register.facts.values():
        surf_up = fact.surface.upper()
        if surf_up not in surfaces:
            surfaces.append(surf_up)
    codes_out["surfaces"] = surfaces
    codes_out.setdefault("live", {})
    codes_out.setdefault("titles", {})
    codes_out.setdefault("slugs", {})

    old_leaves = codes_out.get("leaves")
    leaves_dict: dict[str, object] = dict(old_leaves) if isinstance(old_leaves, dict) else {}
    old_titles = codes_out.get("leafTitles")
    leaf_titles: dict[str, object] = dict(old_titles) if isinstance(old_titles, dict) else {}

    # Remove retired leaves while keeping all live and historical leaves intact.
    for existing_code in list(leaves_dict.keys()):
        if existing_code in register.retired:
            del leaves_dict[existing_code]
            leaf_titles.pop(existing_code, None)

    for code in sorted(register.facts):
        fact = register.facts[code]
        if code not in leaves_dict:
            leaves_dict[code] = fact.leaf_key or code
        if code not in leaf_titles or not _is_untouched_fact(fact):
            leaf_titles[code] = fact.summary

    codes_out["leaves"] = leaves_dict
    codes_out["leafTitles"] = leaf_titles
    codes_out.setdefault("retired", [])

    if register.retired or "retiredLeaves" in codes_out:
        retired_list: list[dict[str, object]] = []
        for code in sorted(register.retired):
            tomb = register.retired[code]
            entry: dict[str, object] = {
                "code": tomb.code,
                "key": tomb.leaf_key or tomb.code,
                "title": tomb.summary,
                "op": tomb.op or "retire",
                "to": [tomb.replaced_by] if tomb.replaced_by is not None else [],
                "date": tomb.retired_at,
                "reason": tomb.reason,
                "surface": tomb.surface,
                "kind": tomb.kind,
            }
            if tomb.run_id is not None:
                entry["runId"] = tomb.run_id
            retired_list.append(entry)
        codes_out["retiredLeaves"] = retired_list

    if register.settled_runs or "settledRuns" in codes_out:
        codes_out["settledRuns"] = {
            rid: {"pr": rec.pr, "outcome": rec.outcome.value, "settledAt": rec.settled_at}
            for rid, rec in sorted(register.settled_runs.items())
        }

    _atomic_write_text(codes_file, yaml.safe_dump(codes_out, sort_keys=False, allow_unicode=True))


def _serialize_claim_facts(
    claim: Claim,
    base_piece: Mapping[str, object] | None,
    outline_refs: Mapping[str, str],
) -> list[str]:
    if base_piece is None or not isinstance(base_piece.get("facts"), list):
        return list(claim.codes)
    orig_list = [str(x) for x in base_piece["facts"]]
    orig_resolved = _resolve_piece_fact_codes(orig_list, outline_refs)
    if orig_resolved == claim.codes:
        return orig_list
    kept_set = set(claim.codes)
    out: list[str] = [raw for raw in orig_list if outline_refs.get(raw, raw) in kept_set]
    covered = {outline_refs.get(raw, raw) for raw in out}
    for code in claim.codes:
        if code not in covered:
            covered.add(code)
            out.append(code)
    return out


def _build_piece_dict(
    claim: Claim,
    base_piece: Mapping[str, object] | None,
    piece_seq: int,
    outline_refs: Mapping[str, str],
) -> dict[str, object]:
    slug_stem = claim.page.removeprefix("contents/docs/").removesuffix(".mdx").removesuffix(".md")
    piece_id = (
        str(base_piece["id"])
        if base_piece is not None and base_piece.get("id")
        else (claim.piece_id or f"{slug_stem}#p{piece_seq}")
    )
    ccodes_raw = base_piece.get("claimCodes") if base_piece is not None else None
    if isinstance(ccodes_raw, list) and ccodes_raw:
        claim_codes = [str(c) for c in ccodes_raw]
    elif claim.claim_id and claim.claim_id != piece_id:
        claim_codes = [claim.claim_id]
    else:
        claim_codes = []

    end_ln = claim.end_line if claim.end_line is not None else claim.line
    prev_outcome = str(base_piece.get("outcome") or claim.state.value) if base_piece is not None else claim.state.value
    prev_state_str = str(base_piece.get("state") or "") if base_piece is not None else ""
    outcome_val = prev_outcome if prev_state_str == claim.state.value else claim.state.value

    out: dict[str, object] = {
        "id": piece_id,
        "claimCodes": claim_codes,
        "sections": list(base_piece["sections"]) if base_piece and isinstance(base_piece.get("sections"), list) else [],
        "kind": str(base_piece.get("kind") or "paragraph") if base_piece is not None else "paragraph",
        "lines": [claim.line, end_ln],
        "text": claim.text,
        "state": claim.state.value,
        "outcome": outcome_val,
        "verdict": base_piece.get("verdict") if base_piece is not None else None,
        "facts": _serialize_claim_facts(claim, base_piece, outline_refs),
        "crossFacts": list(claim.cross_codes),
        "quote": base_piece.get("quote") if base_piece is not None else None,
        "why": claim.reason if claim.reason is not None else (str(base_piece.get("why") or "") if base_piece else ""),
        "group": base_piece.get("group") if base_piece is not None else None,
        "headingPath": claim.heading_path,
    }
    if claim.prose_ref is not None:
        out["proseRef"] = claim.prose_ref
    if claim.pending_run_id is not None:
        out["pendingRunId"] = claim.pending_run_id
    if claim.prev_state is not None:
        out["prevState"] = claim.prev_state.value
    if claim.reason is not None:
        out["reason"] = claim.reason
    return out


def _recompute_docsmap_totals(pages: list[dict[str, object]]) -> dict[str, int]:
    totals: dict[str, int] = {
        "fresh": 0,
        "prose-backed": 0,
        "stale": 0,
        "contradicted": 0,
        "structural": 0,
        "unverified": 0,
        "unbound": 0,
    }
    for pg in pages:
        if pg.get("live") is False:
            continue
        pieces = pg.get("pieces")
        if not isinstance(pieces, list):
            continue
        for pc in pieces:
            if not isinstance(pc, dict):
                continue
            st = str(pc.get("state") or "fresh")
            outcome = str(pc.get("outcome") or "")
            if st == "unbound" and outcome == "sdk-specs-only":
                totals["prose-backed"] += 1
            elif st in totals:
                totals[st] += 1
            else:
                totals[st] = totals.get(st, 0) + 1
    return totals


def _save_docsmap_json(facts_root: Path, register: FactsRegister) -> None:
    docsmap_file = facts_root / "data" / f"{register.product}.docsmap.json"
    if not register.docsmap_meta and not docsmap_file.is_file() and not register.claims:
        return

    raw_meta = copy.deepcopy(register.docsmap_meta) if register.docsmap_meta else {}
    pins_raw = raw_meta.get("pins")
    pins_dict: dict[str, object] = dict(pins_raw) if isinstance(pins_raw, dict) else {}
    had_initial_pins = bool(pins_dict)
    for rk, sha in register.repos.items():
        if rk in pins_dict or not had_initial_pins:
            pins_dict[rk] = sha

    remaining_claims = dict(register.claims)
    raw_pages = raw_meta.get("pages")
    pages_out: list[dict[str, object]] = []

    if isinstance(raw_pages, list):
        for page_obj in raw_pages:
            if not isinstance(page_obj, dict):
                continue
            page_url = str(page_obj.get("page") or "")
            source_path = str(page_obj.get("source") or _page_url_to_source(page_url))
            new_pieces: list[dict[str, object]] = []
            raw_pieces = page_obj.get("pieces")
            if isinstance(raw_pieces, list):
                for pc in raw_pieces:
                    if not isinstance(pc, dict):
                        continue
                    if str(pc.get("state") or "") == ClaimState.STRUCTURAL.value:
                        new_pieces.append(pc)
                        continue
                    ccodes = pc.get("claimCodes")
                    orig_cid = (
                        str(ccodes[0])
                        if isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]
                        else str(pc.get("id") or "")
                    )
                    cl = remaining_claims.pop(orig_cid, None)
                    if cl is not None and cl.page == source_path:
                        new_pieces.append(_build_piece_dict(cl, pc, len(new_pieces), register.outline_refs))
                    elif cl is not None:
                        # Claim moved across pages during human MDX reconciliation.
                        remaining_claims[orig_cid] = cl

            same_page_extras = sorted(
                [c for c in remaining_claims.values() if c.page in (source_path, page_url)],
                key=lambda c: (c.line, c.claim_id),
            )
            for extra in same_page_extras:
                remaining_claims.pop(extra.claim_id, None)
                new_pieces.append(_build_piece_dict(extra, None, len(new_pieces), register.outline_refs))

            pages_out.append(
                {
                    "page": page_url or _source_to_page_url(source_path),
                    "source": source_path,
                    "live": bool(page_obj.get("live", True)),
                    "groups": list(page_obj["groups"]) if isinstance(page_obj.get("groups"), list) else [],
                    "pieces": new_pieces,
                }
            )

    by_new_page: dict[str, list[Claim]] = {}
    for leftover in sorted(remaining_claims.values(), key=lambda c: (c.page, c.line, c.claim_id)):
        by_new_page.setdefault(leftover.page, []).append(leftover)
    for new_src, page_claims in sorted(by_new_page.items()):
        source_norm = _page_url_to_source(new_src) if new_src.startswith("/docs/") else new_src
        url_norm = new_src if new_src.startswith("/docs/") else _source_to_page_url(new_src)
        pages_out.append(
            {
                "page": url_norm,
                "source": source_norm,
                "live": True,
                "groups": [],
                "pieces": [
                    _build_piece_dict(cl, None, idx, register.outline_refs) for idx, cl in enumerate(page_claims)
                ],
            }
        )

    docsmap_out = {
        "tool": str(raw_meta.get("tool") or register.product),
        "pins": pins_dict,
        "totals": _recompute_docsmap_totals(pages_out),
        "pages": pages_out,
        "findings": list(raw_meta["findings"]) if isinstance(raw_meta.get("findings"), list) else [],
    }
    _atomic_write_text(docsmap_file, json.dumps(docsmap_out, indent=2, ensure_ascii=False) + "\n")


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    facts_root = resolve_facts_root(facts_dir)
    shards_dir = facts_root / "facts" / register.product
    shards_dir.mkdir(parents=True, exist_ok=True)

    _save_codes_yml(facts_root, register)

    by_surface: dict[str, list[dict[str, object]]] = {}
    next_idx = (
        max((int(r["fact_idx"]) for r in register.fact_rows if isinstance(r.get("fact_idx"), int)), default=-1) + 1
    )

    # Preserve original row ordering for existing facts, then append newly proposed facts in sorted code order.
    emitted_codes: set[str] = set()
    for orig_row in register.fact_rows:
        code = str(orig_row.get("fact_code") or "")
        if not code or code in emitted_codes or code not in register.facts:
            continue
        emitted_codes.add(code)
        fact = register.facts[code]
        rows = fact_to_rows(register.product, fact, start_idx=next_idx)
        next_idx += max(0, len(rows) - len(fact.raw_rows))
        for r in rows:
            surf_low = str(r.get("surface") or fact.surface).lower()
            by_surface.setdefault(surf_low, []).append(r)

    for code in sorted(register.facts):
        if code in emitted_codes:
            continue
        fact = register.facts[code]
        rows = fact_to_rows(register.product, fact, start_idx=next_idx)
        next_idx += len(rows)
        for r in rows:
            surf_low = str(r.get("surface") or fact.surface).lower()
            by_surface.setdefault(surf_low, []).append(r)

    existing_shards = {p.stem: p for p in shards_dir.glob("*.jsonl")}
    for surf, shard_path in existing_shards.items():
        if surf not in by_surface:
            shard_path.unlink()
    for surf, surf_rows in sorted(by_surface.items()):
        surf_rows_sorted = sorted(
            surf_rows,
            key=lambda r: (
                int(r["fact_idx"]) if isinstance(r.get("fact_idx"), int) else 0,
                str(r.get("fact_code") or ""),
            ),
        )
        lines = [json.dumps(r, ensure_ascii=False) for r in surf_rows_sorted]
        _atomic_write_text(shards_dir / f"{surf}.jsonl", "\n".join(lines) + ("\n" if lines else ""))

    _save_docsmap_json(facts_root, register)

    runs_dir = _staged_runs_dir(facts_root, register.product)
    if register.staged_runs:
        runs_dir.mkdir(parents=True, exist_ok=True)
        for run_id, staged in sorted(register.staged_runs.items()):
            dump_staged_change(staged, runs_dir / f"{run_id}.json")
    elif runs_dir.is_dir():
        for stale_run_file in runs_dir.glob("*.json"):
            stale_run_file.unlink()

    _save_repos_yml(facts_root, register)


def mint_fact_code(
    register: FactsRegister,
    surface: str,
    *,
    kind: str = "F",
    width: int | None = None,
) -> str:
    surf_up = surface.strip().upper()
    kind_up = kind.strip().upper()
    if not surf_up or not kind_up:
        raise FactsValidationError("Surface and kind must be non-empty when minting a fact code.")
    hi = 0
    seen_width = width or register.code_width
    leaves_raw = register.codes_meta.get("leaves")
    extra_leaves = tuple(str(k) for k in leaves_raw) if isinstance(leaves_raw, dict) else ()
    for existing in (*register.facts.keys(), *register.retired.keys(), *extra_leaves):
        match = CODE_RE.match(existing)
        if match is None:
            continue
        pref, s_part, k_part, digits = match.groups()
        if pref == register.prefix and s_part == surf_up and k_part == kind_up:
            hi = max(hi, int(digits))
            if width is None:
                seen_width = max(seen_width, len(digits))
    return f"{register.prefix}-{surf_up}-{kind_up}-{hi + 1:0{seen_width}d}"


def mint_claim_id(register: FactsRegister) -> str:
    prefix = register.prefix or register.product.upper()
    hi_code = 0
    width_code = 0
    hi_clm = 0
    width_clm = 0
    for cid in register.claims:
        match_code = CLAIM_CODE_RE.match(cid)
        if match_code is not None and match_code.group(1) == prefix:
            hi_code = max(hi_code, int(match_code.group(2)))
            width_code = max(width_code, len(match_code.group(2)))
            continue
        match_clm = CLAIM_ID_RE.match(cid)
        if match_clm is not None:
            hi_clm = max(hi_clm, int(match_clm.group(1)))
            width_clm = max(width_clm, len(match_clm.group(1)))
    if width_clm > 0 and width_code == 0:
        pad = max(3, width_clm)
        return f"CLM-{hi_clm + 1:0{pad}d}"
    pad = width_code or 6
    return f"{prefix}-ALL-C-{hi_code + 1:0{pad}d}"


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    fact = register.facts.get(code)
    if fact is None:
        raise FactsValidationError(f"Fact {code} is not live in register {register.product}.")
    if not reason.strip():
        raise FactsValidationError("Retirement reason must be non-empty.")
    if replaced_by is not None and replaced_by not in register.facts:
        raise FactsValidationError(f"Replacement code {replaced_by} does not exist in live/proposed facts.")

    del register.facts[code]
    tombstone = RetiredTombstone(
        code=code,
        surface=fact.surface,
        kind=fact.kind,
        summary=fact.summary,
        reason=reason.strip(),
        retired_at=retired_at,
        replaced_by=replaced_by,
        run_id=run_id,
        leaf_key=fact.leaf_key or code,
        op="retire",
    )
    register.retired[code] = tombstone

    unbound_claims: list[str] = []
    for cid, claim in list(register.claims.items()):
        if code not in claim.codes:
            continue
        remaining = tuple(c for c in claim.codes if c != code)
        next_state = ClaimState.UNBOUND if not remaining and claim.prose_ref is None else claim.state
        if next_state == ClaimState.UNBOUND:
            unbound_claims.append(cid)
        register.claims[cid] = replace(
            claim,
            state=next_state,
            codes=remaining,
            prev_state=claim.state,
        )
    return tombstone, tuple(unbound_claims)


def validate_register_completeness(
    register: FactsRegister,
    *,
    docs_dir: Path | None = None,
) -> CompletenessReport:
    errors: list[str] = []
    warnings: list[str] = []

    overlap = sorted(set(register.facts) & set(register.retired))
    for code in overlap:
        errors.append(f"Code {code} is both live and retired.")

    seam_codes = {sf.code for items in register.seams.values() for sf in items}
    for tomb in register.retired.values():
        if tomb.replaced_by is not None and tomb.replaced_by not in register.facts:
            errors.append(f"Tombstone {tomb.code} references missing replacement {tomb.replaced_by}.")

    for claim in register.claims.values():
        for code in claim.codes:
            if code in register.retired:
                errors.append(f"Claim {claim.claim_id} references retired fact {code}.")
            elif code not in register.facts:
                errors.append(f"Claim {claim.claim_id} references unknown fact {code}.")
        if seam_codes:
            for cross in claim.cross_codes:
                if cross not in seam_codes:
                    errors.append(f"Claim {claim.claim_id} references unknown seam fact {cross}.")
        if docs_dir is not None and not (docs_dir / claim.page).is_file():
            errors.append(f"Claim {claim.claim_id} points to missing page {claim.page}.")

    return CompletenessReport(ok=not errors, errors=tuple(errors), warnings=tuple(warnings))


def detect_code_comment_conflict(
    summary: str,
    quote: str,
    slice_text: str,
) -> str | None:
    if not COMMENT_SKIP_RE.search(summary) and not COMMENT_SKIP_RE.search(quote):
        return None
    if not COMMENT_OR_DESC_LINE_RE.search(quote):
        return None
    executable_lines = [line for line in slice_text.splitlines() if not COMMENT_OR_DESC_LINE_RE.search(line)]
    if EXEC_THROW_RE.search("\n".join(executable_lines)):
        return (
            "code-comment-conflict: executable control flow raises/throws while cited comment/description claims skip."
        )
    return None


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    payload = {
        "version": change.version,
        "product": change.product,
        "run_id": change.run_id,
        "base_sha": change.base_sha,
        "source_repository": change.source_repository,
        "source_commit_sha": change.source_commit_sha,
        "branch_outcome": change.branch_outcome,
        "summary": {
            "bumped_pins": change.bumped_pins,
            "updated_facts": [e.code for e in change.updating],
            "retired_facts": [r.code for r in change.retired],
            "minted_facts": [p.code for p in change.proposed],
        },
        "verified_quotes": [
            {"code": q.code, "repo": q.repo, "path": q.path, "quote": q.quote} for q in change.verified_quotes
        ],
        "staged": {
            "proposed": [
                {
                    "code": p.code,
                    "surface": p.surface,
                    "summary": p.summary,
                    "flag": p.flag,
                    "pins": [pin_to_dict(pin) for pin in p.pins],
                }
                for p in change.proposed
            ],
            "updating": [
                {
                    "code": e.code,
                    "prevState": e.prev_state.value,
                    "prevSummary": e.prev_summary,
                    "prevPins": [pin_to_dict(pin) for pin in e.prev_pins],
                    "summary": e.summary,
                    "pins": [pin_to_dict(pin) for pin in e.pins],
                    "affectedClaims": list(e.affected_claims),
                }
                for e in change.updating
            ],
            "retired": [
                {
                    "code": r.code,
                    "prevState": r.prev_state.value,
                    "reason": r.reason,
                    "replacedBy": r.replaced_by,
                    "unboundClaims": list(r.unbound_claims),
                    "prevSurface": r.prev_surface,
                    "prevKind": r.prev_kind,
                    "prevSummary": r.prev_summary,
                    "prevPins": [pin_to_dict(pin) for pin in r.prev_pins],
                    "prevFlag": r.prev_flag,
                    "prevLeafKey": r.prev_leaf_key,
                    "prevSectionKey": r.prev_section_key,
                    "prevInternalExecution": r.prev_internal_execution,
                    "prevClaims": [
                        {
                            "claimId": snap.claim_id,
                            "prevState": snap.prev_state.value,
                            "prevCodes": list(snap.prev_codes),
                        }
                        for snap in r.prev_claims
                    ],
                }
                for r in change.retired
            ],
            "bindings": [
                {
                    "claimId": b.claim_id,
                    "page": b.page,
                    "line": b.line,
                    "prevState": b.prev_state.value,
                    "prevCodes": list(b.prev_codes),
                    "codes": list(b.codes),
                    "proseRef": b.prose_ref,
                    "text": b.text,
                    "existedBeforeRun": b.existed_before_run,
                }
                for b in change.bindings
            ],
            "contradicted_claims": list(change.contradicted_claims),
        },
        "files": [
            {
                "path": f.path,
                "status": f.status,
                "content_b64": f.content_b64,
                "patch": f.patch,
            }
            for f in change.files
        ],
    }
    _atomic_write_text(path, json.dumps(payload, indent=2) + "\n")


def _parse_staged_proposals(items: object) -> tuple[StagedFactProposal, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactProposal] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        pins_raw = raw.get("pins")
        pins = tuple(_pin_from_dict(p) for p in pins_raw if isinstance(p, dict)) if isinstance(pins_raw, list) else ()
        flag = raw.get("flag")
        out.append(
            StagedFactProposal(
                code=str(raw["code"]),
                surface=str(raw.get("surface") or "api"),
                summary=str(raw.get("summary") or ""),
                pins=pins,
                flag=str(flag) if isinstance(flag, str) and flag else None,
            )
        )
    return tuple(out)


def _parse_staged_edits(items: object) -> tuple[StagedFactEdit, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactEdit] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        prev_pins_raw = raw.get("prevPins")
        pins_raw = raw.get("pins")
        aff_raw = raw.get("affectedClaims")
        out.append(
            StagedFactEdit(
                code=str(raw["code"]),
                prev_state=FactState(str(raw.get("prevState") or "stale")),
                prev_summary=str(raw.get("prevSummary") or ""),
                prev_pins=(
                    tuple(_pin_from_dict(p) for p in prev_pins_raw if isinstance(p, dict))
                    if isinstance(prev_pins_raw, list)
                    else ()
                ),
                summary=str(raw.get("summary") or ""),
                pins=(
                    tuple(_pin_from_dict(p) for p in pins_raw if isinstance(p, dict))
                    if isinstance(pins_raw, list)
                    else ()
                ),
                affected_claims=tuple(str(c) for c in aff_raw) if isinstance(aff_raw, list) else (),
            )
        )
    return tuple(out)


def _parse_staged_retirements(items: object) -> tuple[StagedFactRetirement, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedFactRetirement] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        repl = raw.get("replacedBy")
        unb = raw.get("unboundClaims")
        prev_pins_raw = raw.get("prevPins")
        prev_flag = raw.get("prevFlag")
        prev_claims_raw = raw.get("prevClaims")
        snaps: list[StagedClaimSnapshot] = []
        if isinstance(prev_claims_raw, list):
            for sc in prev_claims_raw:
                if isinstance(sc, dict) and sc.get("claimId"):
                    pc_raw = sc.get("prevCodes")
                    snaps.append(
                        StagedClaimSnapshot(
                            claim_id=str(sc["claimId"]),
                            prev_state=ClaimState(str(sc.get("prevState") or "fresh")),
                            prev_codes=tuple(str(c) for c in pc_raw) if isinstance(pc_raw, list) else (),
                        )
                    )
        out.append(
            StagedFactRetirement(
                code=str(raw["code"]),
                prev_state=FactState(str(raw.get("prevState") or "gone")),
                reason=str(raw.get("reason") or ""),
                replaced_by=str(repl) if isinstance(repl, str) and repl else None,
                unbound_claims=tuple(str(c) for c in unb) if isinstance(unb, list) else (),
                prev_surface=str(raw.get("prevSurface") or ""),
                prev_kind=str(raw.get("prevKind") or "fact"),
                prev_summary=str(raw.get("prevSummary") or ""),
                prev_pins=(
                    tuple(_pin_from_dict(p) for p in prev_pins_raw if isinstance(p, dict))
                    if isinstance(prev_pins_raw, list)
                    else ()
                ),
                prev_flag=str(prev_flag) if isinstance(prev_flag, str) and prev_flag else None,
                prev_leaf_key=str(raw.get("prevLeafKey") or ""),
                prev_section_key=str(raw.get("prevSectionKey") or ""),
                prev_internal_execution=bool(raw.get("prevInternalExecution", False)),
                prev_claims=tuple(snaps),
            )
        )
    return tuple(out)


def _parse_staged_bindings(items: object) -> tuple[StagedClaimBinding, ...]:
    if not isinstance(items, list):
        return ()
    out: list[StagedClaimBinding] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        prev_codes = raw.get("prevCodes")
        codes = raw.get("codes")
        prose = raw.get("proseRef")
        out.append(
            StagedClaimBinding(
                claim_id=str(raw["claimId"]),
                page=str(raw.get("page") or ""),
                line=int(raw.get("line") or 1),
                prev_state=ClaimState(str(raw.get("prevState") or "unbound")),
                prev_codes=tuple(str(c) for c in prev_codes) if isinstance(prev_codes, list) else (),
                codes=tuple(str(c) for c in codes) if isinstance(codes, list) else (),
                prose_ref=str(prose) if isinstance(prose, str) and prose else None,
                text=str(raw.get("text") or ""),
                existed_before_run=bool(raw.get("existedBeforeRun", False)),
            )
        )
    return tuple(out)


def load_staged_change(path: Path) -> StagedFactsChange:
    if not path.is_file():
        raise FactsValidationError(f"Staged change file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise FactsValidationError(f"Malformed staged change JSON in {path}: {err}") from err
    if not isinstance(raw, dict):
        raise FactsValidationError(f"Staged change root must be a JSON object: {path}")

    staged = raw.get("staged")
    staged_dict = staged if isinstance(staged, dict) else {}
    summary = raw.get("summary")
    bumped = int(summary.get("bumped_pins") or 0) if isinstance(summary, dict) else 0

    quotes_raw = raw.get("verified_quotes")
    quotes: list[VerifiedQuoteEntry] = []
    if isinstance(quotes_raw, list):
        for q in quotes_raw:
            if isinstance(q, dict) and q.get("code"):
                quotes.append(
                    VerifiedQuoteEntry(
                        code=str(q["code"]),
                        repo=str(q.get("repo") or ""),
                        path=str(q.get("path") or ""),
                        quote=str(q.get("quote") or ""),
                    )
                )

    files_raw = raw.get("files")
    files: list[StagedFilePatch] = []
    if isinstance(files_raw, list):
        for f in files_raw:
            if isinstance(f, dict) and f.get("path"):
                files.append(
                    StagedFilePatch(
                        path=str(f["path"]),
                        status=str(f.get("status") or "modified"),
                        content_b64=str(f.get("content_b64") or ""),
                        patch=str(f.get("patch") or ""),
                    )
                )

    contra_raw = staged_dict.get("contradicted_claims")
    src_repo = raw.get("source_repository")
    src_sha = raw.get("source_commit_sha")
    return StagedFactsChange(
        version=int(raw.get("version") or 1),
        product=str(raw.get("product") or ""),
        run_id=str(raw.get("run_id") or ""),
        base_sha=str(raw.get("base_sha") or ""),
        source_repository=str(src_repo) if isinstance(src_repo, str) and src_repo else None,
        source_commit_sha=str(src_sha) if isinstance(src_sha, str) and src_sha else None,
        branch_outcome=str(raw.get("branch_outcome") or "facts_and_docs"),
        proposed=_parse_staged_proposals(staged_dict.get("proposed")),
        updating=_parse_staged_edits(staged_dict.get("updating")),
        retired=_parse_staged_retirements(staged_dict.get("retired")),
        bindings=_parse_staged_bindings(staged_dict.get("bindings")),
        contradicted_claims=tuple(str(c) for c in contra_raw) if isinstance(contra_raw, list) else (),
        bumped_pins=bumped,
        verified_quotes=tuple(quotes),
        files=tuple(files),
    )
