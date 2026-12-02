"""Symbol slicing, MDX splitting, human drift reconciliation, FTS5 BM25 search, and impact tools."""

from __future__ import annotations

import re
import ast
import hashlib
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .models import FactsRegister, fact_to_rows
from .types import (
    Claim,
    ClaimState,
    Fact,
    FactState,
    ImpactClaimHit,
    ImpactOutput,
    ImpactPage,
    ImpactSeamHit,
    Pin,
    PinDeltaKind,
    SeamFact,
)

MAX_CODE_PLAIN_TEXT_CHARS = 1200

DEFAULT_EXCLUDED_PATH_RE = re.compile(
    r"(?:^|/)(?:migrations|__tests__|__mocks__|__snapshots__|tests?|fixtures)(?:/|$)"
    r"|(?:^|/)(?:conftest|factories)\.py$"
    r"|(?:^|/)test_[^/]+\.py$"
    r"|_test\.(?:py|go|rs|dart)$"
    r"|_tests\.rs$"
    r"|\.(?:test|spec|stories)\.[A-Za-z0-9]+$"
    r"|Tests?\.(?:swift|kt)$"
    r"|backend/(?:admin|apps|management/commands)(?:/|\.py$)"
    r"|_sql\.py$"
    r"|(?:^|/)(?:service_jwt\.py|scoped-service-jwt\.ts|async-function-registry\.ts)$"
)

INTERNAL_EXECUTION_PATH_RE = re.compile(
    r"(?:^|/)(?:services|consumers|temporal|facade|async-functions|tasks|internal)(?:/|$)"
)
PUBLIC_ENTRYPOINT_PATH_RE = re.compile(r"(?:^|/)(?:presentation/views|frontend|mcp/tools\.ya?ml)(?:/|$)")

BRACE_DECL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "const",
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+)?(?:const|static|let|val|var)\s+([A-Za-z_][A-Za-z0-9_]*)"),
    ),
    (
        "function",
        re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+|public\s+|private\s+|internal\s+)?(?:async\s+|suspend\s+)?(?:fn|function|func|fun|def)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "class",
        re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+|export\s+|public\s+|open\s+|data\s+|sealed\s+)?(?:class|struct|enum|interface|type|object)\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
)

YAML_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)\s*:(?:\s.*)?$")

CONTAINER_JSX_RE = re.compile(
    r"^(?:Steps|Step|MultiLanguage|QuestLog|QuestLogItem|Tab(?:\..+)?|OnboardingContentWrapper|OSButtonGroup)$",
    re.IGNORECASE,
)
MEDIA_LINE_RE = re.compile(
    r"^(?:!\[[^\]]*\]\([^)]+\)|<(?:ProductScreenshot|ProductVideo|img|video)\b)",
    re.IGNORECASE,
)

STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "your",
        "posthog",
        "can",
        "are",
        "you",
        "when",
        "how",
        "use",
        "using",
        "not",
        "only",
        "also",
        "will",
        "have",
        "has",
        "been",
        "does",
        "true",
        "false",
        "null",
        "none",
        "more",
        "all",
        "any",
        "each",
        "other",
        "than",
        "then",
        "they",
        "their",
        "what",
        "which",
    }
)

TABLE_GENERIC_CELLS = frozenset(
    {"yes", "no", "optional", "required", "default", "string", "number", "boolean", "object", "array", "n/a"}
)

MD_LINK_RE = re.compile(
    r"(!?)\[([^\]]*)\]\(\s*<?(?:https?://|mailto:|/|#|(?:\.\.?/))(?:\([^)\n]*\)|[^)\n])*\)",
    re.IGNORECASE,
)
DOCS_HREF_RE = re.compile(r"\b(?:href|to)=[\"'](?:https?://[^\"']*/docs/|/docs/)[^\"']*[\"']", re.IGNORECASE)
COMMA_NUM_RE = re.compile(r"(?<![a-zA-Z0-9_.])[1-9]\d{0,2}(?:,\d{3})+(?![0-9_])")
UNDERSCORE_NUM_RE = re.compile(r"(?<![a-zA-Z0-9_.])\d+(?:_\d+)+(?![a-zA-Z0-9_])")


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
    normalized = slice_text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def is_excluded_source_path(
    repo: str,
    path: str,
    excluded_patterns: tuple[str, ...] = (),
) -> bool:
    _ = repo
    norm = path.strip("/")
    if DEFAULT_EXCLUDED_PATH_RE.search(norm):
        return True
    return any(re.search(pattern, norm) is not None for pattern in excluded_patterns)


def is_internal_execution_path(repo: str, path: str) -> bool:
    if is_excluded_source_path(repo, path):
        return False
    norm = path.strip("/")
    if PUBLIC_ENTRYPOINT_PATH_RE.search(norm):
        return False
    return INTERNAL_EXECUTION_PATH_RE.search(norm) is not None


def _python_node_start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", ())
    if decorators:
        return min(int(getattr(d, "lineno", 1)) for d in decorators)
    return int(getattr(node, "lineno", 1))


def _slice_from_lines(
    repo: str,
    path: str,
    symbol: str,
    kind: str,
    lines: list[str],
    start_line: int,
    end_line: int,
    internal_exec: bool,
) -> SymbolSlice:
    snippet = "\n".join(lines[start_line - 1 : end_line]).rstrip("\n")
    return SymbolSlice(
        repo=repo,
        path=path,
        symbol=symbol,
        kind=kind,
        start_line=start_line,
        end_line=end_line,
        text=snippet,
        md5=compute_slice_md5(snippet),
        internal_execution=internal_exec,
    )


def _index_python_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _index_brace_or_line_symbols(repo, path, text)

    results: list[SymbolSlice] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(
                    repo, path, node.name, "function", lines, _python_node_start(node), end, internal_exec
                )
            )
        elif isinstance(node, ast.ClassDef):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(repo, path, node.name, "class", lines, _python_node_start(node), end, internal_exec)
            )
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    c_end = int(getattr(child, "end_lineno", child.lineno))
                    qual = f"{node.name}.{child.name}"
                    results.append(
                        _slice_from_lines(
                            repo, path, qual, "method", lines, _python_node_start(child), c_end, internal_exec
                        )
                    )
        elif isinstance(node, ast.Assign):
            end = int(getattr(node, "end_lineno", node.lineno))
            for target in node.targets:
                if isinstance(target, ast.Name):
                    results.append(
                        _slice_from_lines(repo, path, target.id, "const", lines, node.lineno, end, internal_exec)
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            end = int(getattr(node, "end_lineno", node.lineno))
            results.append(
                _slice_from_lines(repo, path, node.target.id, "const", lines, node.lineno, end, internal_exec)
            )
    return tuple(results)


def _scan_statement_end(lines: list[str], start_idx: int) -> int:
    brace_depth = 0
    bracket_depth = 0
    saw_open = False
    for idx in range(start_idx, len(lines)):
        cleaned = re.sub(r"//.*$", "", lines[idx])
        cleaned = re.sub(r"'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"", '""', cleaned)
        for ch in cleaned:
            if ch == "{":
                brace_depth += 1
                saw_open = True
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "[":
                bracket_depth += 1
                saw_open = True
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
        if saw_open and brace_depth == 0 and bracket_depth == 0:
            return idx + 1
        if not saw_open and cleaned.rstrip().endswith(";"):
            return idx + 1
    return start_idx + 1


def _index_brace_or_line_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    results: list[SymbolSlice] = []
    for idx, line in enumerate(lines):
        for kind, pattern in BRACE_DECL_PATTERNS:
            match = pattern.match(line)
            if match is not None:
                sym = match.group(1)
                end_line = _scan_statement_end(lines, idx)
                results.append(_slice_from_lines(repo, path, sym, kind, lines, idx + 1, end_line, internal_exec))
                break
    return tuple(results)


def _index_yaml_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    internal_exec = is_internal_execution_path(repo, path)
    results: list[SymbolSlice] = []
    for idx, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = YAML_KEY_RE.match(line)
        if match is None:
            continue
        indent = len(match.group(1))
        if indent > 2:
            continue
        key = match.group(2)
        end_idx = idx
        for nxt in range(idx + 1, len(lines)):
            nxt_line = lines[nxt]
            if not nxt_line.strip():
                continue
            nxt_indent = len(nxt_line) - len(nxt_line.lstrip(" "))
            if nxt_indent <= indent and not nxt_line.lstrip().startswith("-"):
                break
            end_idx = nxt
        results.append(_slice_from_lines(repo, path, key, "config", lines, idx + 1, end_idx + 1, internal_exec))
    return tuple(results)


def index_source_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    norm = path.lower()
    if norm.endswith(".py"):
        return _index_python_symbols(repo, path, text)
    if norm.endswith((".yml", ".yaml")):
        return _index_yaml_symbols(repo, path, text)
    return _index_brace_or_line_symbols(repo, path, text)


def slice_symbol(repo: str, path: str, text: str, symbol: str) -> SymbolSlice | None:
    if symbol in ("*", "<module>"):
        norm = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        line_count = max(1, len(norm.splitlines()))
        return SymbolSlice(
            repo=repo,
            path=path,
            symbol=symbol,
            kind="file",
            start_line=1,
            end_line=line_count,
            text=norm,
            md5=compute_slice_md5(norm),
            internal_execution=is_internal_execution_path(repo, path),
        )
    indexed = index_source_symbols(repo, path, text)
    for item in indexed:
        if item.symbol == symbol:
            return item
    if "." in symbol:
        parent, member = symbol.split(".", 1)
        for item in indexed:
            if item.symbol == parent and member in item.text:
                return SymbolSlice(
                    repo=item.repo,
                    path=item.path,
                    symbol=symbol,
                    kind="method",
                    start_line=item.start_line,
                    end_line=item.end_line,
                    text=item.text,
                    md5=item.md5,
                    internal_execution=item.internal_execution,
                )
    return None


def classify_pin(
    pin: Pin,
    *,
    head_commit: str,
    file_text: str | None,
    repo_files: Mapping[str, str] | None = None,
) -> PinClassification:
    if file_text is not None:
        sliced = slice_symbol(pin.repo, pin.path, file_text, pin.symbol)
        if sliced is not None:
            updated = Pin(
                repo=pin.repo,
                path=pin.path,
                symbol=pin.symbol,
                commit=head_commit,
                md5=sliced.md5,
                quote=pin.quote,
                start_line=sliced.start_line,
                end_line=sliced.end_line,
            )
            if sliced.md5 == pin.md5:
                return PinClassification(kind=PinDeltaKind.SAME, pin=pin, updated_pin=updated)
            if pin.quote in sliced.text:
                return PinClassification(kind=PinDeltaKind.RECHECK, pin=pin, updated_pin=updated)
            return PinClassification(kind=PinDeltaKind.STALE, pin=pin, updated_pin=updated)

    if repo_files:
        for cand_path, cand_text in sorted(repo_files.items()):
            if cand_path == pin.path or is_excluded_source_path(pin.repo, cand_path):
                continue
            cand_slice = slice_symbol(pin.repo, cand_path, cand_text, pin.symbol)
            if cand_slice is not None and (cand_slice.md5 == pin.md5 or pin.quote in cand_slice.text):
                relocated_pin = Pin(
                    repo=pin.repo,
                    path=cand_path,
                    symbol=pin.symbol,
                    commit=head_commit,
                    md5=cand_slice.md5,
                    quote=pin.quote,
                    start_line=cand_slice.start_line,
                    end_line=cand_slice.end_line,
                )
                return PinClassification(
                    kind=PinDeltaKind.RELOCATED,
                    pin=pin,
                    updated_pin=relocated_pin,
                    relocated_from=pin.path,
                )

    return PinClassification(kind=PinDeltaKind.GONE, pin=pin)


def _extract_diff_flags(diff_text: str, prefix_char: str) -> set[str]:
    found: set[str] = set()
    triple = prefix_char * 3
    for line in diff_text.splitlines():
        if not line.startswith(prefix_char) or line.startswith(triple):
            continue
        for match in re.finditer(r"FEATURE_FLAGS\.([A-Z0-9_]+)", line):
            found.add(match.group(1))
        for match in re.finditer(r"useFeatureFlag\(\s*['\"]([A-Za-z0-9_-]+)['\"]", line):
            found.add(match.group(1).upper().replace("-", "_"))
        for match in re.finditer(r"feature_flag\s*[:=]\s*['\"]([A-Za-z0-9_-]+)['\"]", line):
            found.add(match.group(1).upper().replace("-", "_"))
    return found


def inspect_feature_flag_gate(title: str, diff_text: str) -> FeatureFlagDelta:
    added_raw = _extract_diff_flags(diff_text, "+")
    removed_raw = _extract_diff_flags(diff_text, "-")
    added = tuple(sorted(added_raw - removed_raw))
    removed = tuple(sorted(removed_raw - added_raw))

    title_flagged = re.search(r"\bbehind a (?:feature |nav )?flag\b|\btrial\b", title, re.IGNORECASE) is not None
    title_unflag = (
        re.search(
            r"\b(?:remove|drop|delete|clean up)\b.*\bflag\b|\bship\b.*\b(?:only|everyone)\b",
            title,
            re.IGNORECASE,
        )
        is not None
    )
    has_flag_token = re.search(r"FEATURE_FLAGS|useFeatureFlag|feature_flag", diff_text) is not None
    deferred = len(removed) == 0 and not title_unflag and (len(added) > 0 or (title_flagged and has_flag_token))
    return FeatureFlagDelta(
        added_flags=added,
        removed_flags=removed,
        is_deferred_unreleased=deferred,
    )


def strip_mdx_markup(text: str) -> str:
    cleaned = re.sub(r"<!--[\s\S]*?-->", " ", text)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"</?[A-Za-z][^>]*>", " ", cleaned)
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*>\s?", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[`*~|]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _make_mdx_piece(
    page: str,
    kind: str,
    start_line: int,
    end_line: int,
    raw_chunk: str,
    heading_stack: list[tuple[int, str]],
    *,
    force_structural: bool = False,
) -> MdxPiece | None:
    trimmed = raw_chunk.strip()
    if not trimmed:
        return None
    plain = trimmed[:MAX_CODE_PLAIN_TEXT_CHARS] if kind == "code" else strip_mdx_markup(trimmed)
    heading_path = " > ".join(title for _, title in heading_stack)
    is_media = MEDIA_LINE_RE.match(trimmed) is not None
    is_struct = force_structural or kind in ("frontmatter", "import", "heading") or (not plain and not is_media)
    if is_struct:
        pre_state: ClaimState | None = ClaimState.STRUCTURAL
    elif is_media:
        pre_state = ClaimState.UNVERIFIED
    elif len(plain) < 16:
        pre_state = ClaimState.STRUCTURAL
    else:
        pre_state = None
    mappable = not is_struct and not is_media and len(plain) >= 16
    return MdxPiece(
        piece_id=f"{page}#L{start_line}-L{end_line}",
        page=page,
        kind=kind,
        heading_path=heading_path,
        start_line=start_line,
        end_line=end_line,
        text=trimmed,
        plain_text=plain,
        mappable=mappable,
        pre_state=pre_state,
    )


def _scan_jsx_piece(lines: list[str], idx: int) -> tuple[int, bool]:
    trimmed = lines[idx].strip()
    tag_match = re.match(r"^<([A-Za-z0-9_.]+)", trimmed)
    tag = tag_match.group(1) if tag_match else ""
    open_end = idx
    while (
        open_end + 1 < len(lines)
        and not lines[open_end].strip().endswith(">")
        and not re.match(r"^(`{3,}|~{3,})", lines[open_end + 1].strip())
        and lines[open_end + 1].strip() != ""
        and open_end - idx < 20
    ):
        open_end += 1

    open_block = "\n".join(lines[idx : open_end + 1])
    if lines[open_end].strip().endswith("/>"):
        return open_end, not MEDIA_LINE_RE.match(trimmed)
    if tag and f"</{tag}>" in open_block:
        return open_end, False
    if tag and CONTAINER_JSX_RE.match(tag):
        return open_end, True

    if tag:
        for k in range(open_end + 1, min(len(lines), idx + 13)):
            kt = lines[k].strip()
            if re.match(r"^(`{3,}|~{3,})", kt) or re.match(r"^#{1,6}\s", kt) or re.match(r"^<[A-Z]", kt):
                break
            if f"</{tag}>" in kt:
                return k, False
    return open_end, True


def split_mdx(page: str, raw_text: str) -> tuple[MdxPiece, ...]:
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pieces: list[MdxPiece] = []
    heading_stack: list[tuple[int, str]] = []
    idx = 0

    def emit(kind: str, s_line: int, e_line: int, chunk: str, *, structural: bool = False) -> None:
        piece = _make_mdx_piece(page, kind, s_line, e_line, chunk, heading_stack, force_structural=structural)
        if piece is not None:
            pieces.append(piece)

    if lines and lines[0].strip() == "---":
        end = 1
        while end < len(lines) and lines[end].strip() != "---":
            end += 1
        capped = min(end + 1, len(lines))
        emit("frontmatter", 1, capped, "\n".join(lines[:capped]), structural=True)
        idx = end + 1

    while idx < len(lines):
        trimmed = lines[idx].strip()
        if not trimmed:
            idx += 1
            continue

        if re.match(r"^(?:import|export)\s", trimmed):
            end = idx
            while end + 1 < len(lines) and not re.search(r"[;{}]$", lines[end].strip()) and lines[end + 1].strip():
                end += 1
            emit("import", idx + 1, end + 1, "\n".join(lines[idx : end + 1]), structural=True)
            idx = end + 1
            continue

        hm = re.match(r"^(#{1,6})\s+(.+)$", trimmed)
        if hm is not None:
            lvl = len(hm.group(1))
            heading_stack = [item for item in heading_stack if item[0] < lvl]
            heading_stack.append((lvl, strip_mdx_markup(hm.group(2))))
            emit("heading", idx + 1, idx + 1, trimmed, structural=True)
            idx += 1
            continue

        fence = re.match(r"^(`{3,}|~{3,})", trimmed)
        if fence is not None:
            f_char = fence.group(1)[0]
            f_len = len(fence.group(1))
            close_re = re.compile(rf"^{re.escape(f_char)}{{{f_len},}}\s*$")
            end = idx + 1
            while end < len(lines) and not close_re.match(lines[end].strip()):
                end += 1
            capped = min(end + 1, len(lines))
            emit("code", idx + 1, capped, "\n".join(lines[idx:capped]))
            idx = end + 1
            continue

        if trimmed.startswith("|") and idx + 1 < len(lines) and re.match(r"^\s*\|[\s:-]+\|", lines[idx + 1]):
            emit("heading", idx + 1, idx + 2, f"{trimmed}\n{lines[idx + 1].strip()}", structural=True)
            idx += 2
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                emit("table_row", idx + 1, idx + 1, lines[idx].strip())
                idx += 1
            continue

        if re.match(r"^(?:[-*+]|\d+[.)])\s+", trimmed):
            end = idx
            while (
                end + 1 < len(lines)
                and lines[end + 1].strip() != ""
                and not re.match(r"^(?:[-*+]|\d+[.)]|#{1,6}|```|~~~|\||</?[A-Z])\s*", lines[end + 1].strip())
                and re.match(r"^\s{2,}", lines[end + 1])
            ):
                end += 1
            emit("list_item", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))
            idx = end + 1
            continue

        if re.match(r"^</[A-Za-z][A-Za-z0-9_.]*\s*>$", trimmed):
            emit("jsx", idx + 1, idx + 1, trimmed, structural=True)
            idx += 1
            continue

        if re.match(r"^<[A-Z]", trimmed):
            end_idx, is_struct = _scan_jsx_piece(lines, idx)
            emit("jsx", idx + 1, end_idx + 1, "\n".join(lines[idx : end_idx + 1]), structural=is_struct)
            idx = end_idx + 1
            continue

        end = idx
        while (
            end + 1 < len(lines)
            and lines[end + 1].strip() != ""
            and not re.match(r"^(?:#{1,6}\s|```|~~~|(?:[-*+]|\d+[.)])\s|\||</?[A-Z]|import\s)", lines[end + 1].strip())
        ):
            end += 1
        emit("paragraph", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))
        idx = end + 1

    return tuple(pieces)


def _norm_identity(text: str) -> str:
    return re.sub(r"\s+", " ", strip_mdx_markup(text)).strip().lower()


def _word_tokens(text: str) -> list[str]:
    cleaned = re.sub(r"[`*_#>\[\]()]", " ", text.lower())
    return re.findall(r"[a-z0-9$_.@-]{2,}", cleaned)


def _jaccard(set_a: set[str], set_b: set[str]) -> float:
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    return inter / float(len(set_a | set_b))


def _soft_drift_similarity(prev_raw: str, next_raw: str) -> float:
    words_a = _word_tokens(strip_mdx_markup(prev_raw))
    words_b = _word_tokens(strip_mdx_markup(next_raw))
    if not words_a or not words_b:
        return 0.0
    uni = _jaccard(set(words_a), set(words_b))
    bi_a = {f"{words_a[i]} {words_a[i + 1]}" for i in range(len(words_a) - 1)}
    bi_b = {f"{words_b[i]} {words_b[i + 1]}" for i in range(len(words_b) - 1)}
    bi = _jaccard(bi_a, bi_b) if bi_a and bi_b else uni
    ids_a = {m.group(1).lower() for m in re.finditer(r"`([^`\n]{2,60})`", prev_raw)}
    ids_b = {m.group(1).lower() for m in re.finditer(r"`([^`\n]{2,60})`", next_raw)}
    bonus = 0.2 * _jaccard(ids_a, ids_b) if ids_a and ids_b else 0.0
    return min(1.0, 0.6 * uni + 0.4 * bi + bonus)


def reconcile_human_mdx(
    prev_claims: Sequence[Claim],
    next_pieces: Sequence[MdxPiece],
    *,
    docs_commit: str | None = None,
) -> HumanDriftReconciliation:
    _ = docs_commit
    used_piece_ids: set[str] = set()
    by_norm: dict[str, list[MdxPiece]] = {}
    for piece in next_pieces:
        if not piece.mappable:
            continue
        norm = _norm_identity(piece.text)
        if norm:
            by_norm.setdefault(norm, []).append(piece)

    matched_by_claim: dict[str, Claim] = {}
    unmatched_claims: list[Claim] = []
    exact_same_page = 0
    moved_cross_page = 0
    human_edited = 0

    for claim in prev_claims:
        norm = _norm_identity(claim.text)
        cands = [p for p in by_norm.get(norm, ()) if p.piece_id not in used_piece_ids]
        same_hit = next((p for p in cands if p.page == claim.page), None)
        if same_hit is not None:
            used_piece_ids.add(same_hit.piece_id)
            exact_same_page += 1
            matched_by_claim[claim.claim_id] = replace(
                claim,
                page=same_hit.page,
                line=same_hit.start_line,
                end_line=same_hit.end_line,
                heading_path=same_hit.heading_path,
            )
        elif cands:
            moved = cands[0]
            used_piece_ids.add(moved.piece_id)
            moved_cross_page += 1
            matched_by_claim[claim.claim_id] = replace(
                claim,
                page=moved.page,
                line=moved.start_line,
                end_line=moved.end_line,
                heading_path=moved.heading_path,
                page_url="",
            )
        else:
            unmatched_claims.append(claim)

    retired_ids: list[str] = []
    for claim in unmatched_claims:
        best_piece: MdxPiece | None = None
        best_score = 0.0
        for piece in next_pieces:
            if not piece.mappable or piece.piece_id in used_piece_ids:
                continue
            threshold = 0.36 if piece.page == claim.page else 0.65
            sim = _soft_drift_similarity(claim.text, piece.text)
            if sim >= threshold and sim > best_score:
                best_piece = piece
                best_score = sim
        if best_piece is not None:
            used_piece_ids.add(best_piece.piece_id)
            human_edited += 1
            matched_by_claim[claim.claim_id] = replace(
                claim,
                page=best_piece.page,
                line=best_piece.start_line,
                end_line=best_piece.end_line,
                state=ClaimState.UNVERIFIED_HUMAN,
                text=best_piece.text,
                prev_state=claim.state,
                heading_path=best_piece.heading_path,
                page_url=claim.page_url if best_piece.page == claim.page else "",
            )
        else:
            retired_ids.append(claim.claim_id)

    ordered_reconciled = tuple(matched_by_claim[c.claim_id] for c in prev_claims if c.claim_id in matched_by_claim)
    unmapped = tuple(p for p in next_pieces if p.mappable and p.piece_id not in used_piece_ids)
    return HumanDriftReconciliation(
        reconciled_claims=ordered_reconciled,
        retired_claim_ids=tuple(retired_ids),
        unmapped_pieces=unmapped,
        exact_same_page=exact_same_page,
        moved_cross_page=moved_cross_page,
        human_edited=human_edited,
    )


# --- Tokenization & SQLite FTS5 BM25 retrieval ---


def split_compound_words(raw: str) -> tuple[str, ...]:
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw or "")
    expanded = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", expanded).lower()
    expanded = re.sub(r"[^a-z0-9]+", " ", expanded)
    words: list[str] = []
    seen: set[str] = set()
    for word in expanded.split():
        if len(word) >= 3 and word not in STOP_WORDS and word not in seen:
            seen.add(word)
            words.append(word)
    return tuple(words)


def _strip_markdown_link_urls(text: str) -> str:
    without_md = MD_LINK_RE.sub(lambda m: " " if m.group(1) else m.group(2), text or "")
    return DOCS_HREF_RE.sub(" ", without_md)


def _normalize_formatted_numbers(text: str) -> str:
    step1 = COMMA_NUM_RE.sub(lambda m: m.group(0).replace(",", ""), text or "")
    return UNDERSCORE_NUM_RE.sub(lambda m: m.group(0).replace("_", ""), step1)


def _extract_table_identifiers(src: str, add_exact: list[str], seen_exact: set[str]) -> None:
    lines = src.split("\n")
    in_fence = False
    for li, raw_line in enumerate(lines):
        raw_trimmed = raw_line.strip()
        if re.match(r"^(`{3,}|~{3,})", raw_trimmed):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = raw_trimmed.replace(r"\|", " ")
        if not (line.startswith("|") and line.endswith("|")):
            continue
        if re.match(r"^\|\s*[:=-]+[\s|:=-]*\|$", line):
            continue
        if li + 1 < len(lines) and re.match(r"^\s*\|\s*[:=-]+[\s|:=-]*\|\s*$", lines[li + 1]):
            continue
        cell_match = re.match(r"^\|([^|]+)\|", line)
        if cell_match is None:
            continue
        cleaned_cell = re.sub(r"`[^`]*`", " ", cell_match.group(1))
        cleaned_cell = re.sub(r"\([^)]*\)", " ", cleaned_cell)
        cleaned_cell = re.sub(r"\*+", " ", cleaned_cell).strip()
        if not cleaned_cell:
            continue
        for seg in re.split(r"\s*(?:>|→)\s*", cleaned_cell):
            trimmed = re.sub(r"^[^a-zA-Z0-9$]+|[^a-zA-Z0-9$]+$", "", seg).strip()
            words = [w for w in trimmed.split() if w]
            if 2 <= len(words) <= 5 and all(re.search(r"[a-zA-Z0-9]", w) for w in words):
                cand = " ".join(words)
                if cand not in seen_exact:
                    seen_exact.add(cand)
                    add_exact.append(cand)
            elif (
                len(words) == 1
                and len(words[0]) >= 3
                and re.search(r"[a-zA-Z]", words[0])
                and words[0].lower() not in STOP_WORDS
                and words[0].lower() not in TABLE_GENERIC_CELLS
                and words[0] not in seen_exact
            ):
                seen_exact.add(words[0])
                add_exact.append(words[0])


def extract_query_tokens(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    src = _normalize_formatted_numbers(_strip_markdown_link_urls(text))
    exact_list: list[str] = []
    seen_exact: set[str] = set()

    def add_ex(val: str) -> None:
        if val and val not in seen_exact:
            seen_exact.add(val)
            exact_list.append(val)

    for m in re.finditer(r"`([^`\n]{1,80})`", src):
        inner = m.group(1).strip()
        for part in re.split(r"[\s(),;:=]+", inner):
            clean = re.sub(r"^['\"]|['\"]$", "", part).strip()
            if (len(clean) >= 2 and re.search(r"[a-zA-Z0-9_$]", clean)) or re.match(r"^\d$", clean):
                add_ex(clean)

    for m in re.finditer(r"(?<!\*)\*{2,3}(?=\S)([^*\n]{1,80}?)(?<=\S)\*{2,3}(?!\*)", src):
        if "`" in m.group(1):
            continue
        for seg in re.split(r"\s*(?:>|→)\s*", m.group(1)):
            trimmed = re.sub(r"^[^a-zA-Z0-9$]+|[^a-zA-Z0-9$]+$", "", seg).strip()
            words = [w for w in trimmed.split() if w]
            if 2 <= len(words) <= 5 and all(re.search(r"[a-zA-Z0-9]", w) for w in words):
                add_ex(" ".join(words))

    _extract_table_identifiers(src, exact_list, seen_exact)

    for m in re.finditer(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+){1,}\b", src):
        add_ex(m.group(0))
    for m in re.finditer(r"\$[a-z0-9_]{2,}", src, re.IGNORECASE):
        add_ex(m.group(0))
    for m in re.finditer(r"(?<![a-z0-9_$:])/[a-z0-9_/:.{}-]{3,}", src, re.IGNORECASE):
        route = re.sub(r"[.:-]+$", "", m.group(0))
        if len(route) >= 4:
            add_ex(route)
    for m in re.finditer(r"https?://[^/\s'\"`)]+(/[a-z0-9_/:.{}-]{3,})", src, re.IGNORECASE):
        route = re.sub(r"[.:-]+$", "", m.group(1))
        if len(route) >= 4 and not re.match(r"^/docs(?:/|$)", route, re.IGNORECASE):
            add_ex(route)
    for m in re.finditer(r"(?<![:/a-z0-9_])[a-z0-9_.-]+(?:/[a-z0-9_.-]+){2,}\b", src, re.IGNORECASE):
        rel_path = re.sub(r"[.:-]+$", "", m.group(0))
        if len(rel_path) >= 6:
            add_ex(rel_path)
    for m in re.finditer(r"\b[A-Z][a-zA-Z0-9]*[A-Z][a-zA-Z0-9]*\b", src):
        add_ex(m.group(0))
    for m in re.finditer(r"\b[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*\b", src):
        add_ex(m.group(0))
    for m in re.finditer(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b", src, re.IGNORECASE):
        add_ex(m.group(0))

    prose_no_list = re.sub(r"^\s*\d+[.)]\s+", " ", src, flags=re.MULTILINE)
    for m in re.finditer(r"(?<![a-zA-Z0-9_])(?<!\d\.)\d{2,}(?!\.\d)(?![a-zA-Z0-9_])", prose_no_list):
        add_ex(m.group(0))
    for m in re.finditer(r"(?<![a-zA-Z0-9_.])\d+\.\d+(?![a-zA-Z0-9_.])", prose_no_list):
        add_ex(m.group(0))
    for m in re.finditer(r"(?<![a-zA-Z0-9_])(?<!\d\.)\d(?!\.\d)(?![a-zA-Z0-9_])", prose_no_list):
        add_ex(m.group(0))

    general_list: list[str] = []
    seen_gen: set[str] = set()
    for tok in re.sub(r"[^a-z0-9_$-]+", " ", prose_no_list.lower()).split():
        clean = tok.strip("-")
        if (len(clean) >= 3 or clean.isdigit()) and clean not in STOP_WORDS and clean not in seen_gen:
            seen_gen.add(clean)
            general_list.append(clean)
    for sub in split_compound_words(prose_no_list):
        if sub not in seen_gen:
            seen_gen.add(sub)
            general_list.append(sub)

    return tuple(exact_list[:24]), tuple(general_list[:36])


def _escape_fts_term(term: str) -> str:
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _expand_fts_term(term: str) -> str:
    if re.match(r"^[1-9]\d{3,12}$", term):
        n = int(term)
        with_commas = f"{n:,}"
        with_underscores = f"{n:_}"
        return f"{_escape_fts_term(term)} OR {_escape_fts_term(with_underscores)} OR {_escape_fts_term(with_commas)}"
    return _escape_fts_term(term)


def _extract_route_substrings(exact_identifiers: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for ident in exact_identifiers:
        if "/" not in ident:
            continue
        clean = ident.rstrip("/").lower()
        if (
            (clean.startswith("/") and len(clean) >= 4)
            or re.match(r"^@[a-z0-9_.-]+/[a-z0-9_.-]+$", clean, re.IGNORECASE)
            or re.match(r"^[a-z0-9_.-]+(?:/[a-z0-9_.:{}-]+){2,}$", clean, re.IGNORECASE)
            or re.match(r"^[a-z0-9_.-]+/[a-z0-9_./-]+\.[a-z0-9]{1,6}$", clean, re.IGNORECASE)
        ):
            out.append(clean)
    return tuple(out)


def _compute_route_substring_boost(
    port_key: str,
    path: str,
    quote: str,
    claim: str,
    route_substrings: Sequence[str],
) -> float:
    if not route_substrings:
        return 0.0
    pk_low = port_key.lower()
    p_low = path.lower()
    q_low = quote.lower()
    c_low = claim.lower()
    boost = 0.0
    for sub in route_substrings:
        if pk_low and sub in pk_low:
            boost = max(boost, 22.0)
        elif p_low and sub in p_low:
            boost = max(boost, 16.0)
        elif (q_low and sub in q_low) or (c_low and sub in c_low):
            boost = max(boost, 12.0)
    return boost


class FactsSearchIndex:
    """SQLite + FTS5 BM25 (`porter unicode61 tokenchars '_-$'`) fact index."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(self._db_path)
        self._facts_by_code: dict[str, Fact] = {}
        self._product = ""
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS facts (
              rowid INTEGER PRIMARY KEY AUTOINCREMENT,
              product TEXT NOT NULL,
              fact_idx INTEGER NOT NULL,
              fact_code TEXT NOT NULL,
              symbol TEXT NOT NULL,
              port_key TEXT NOT NULL,
              quote TEXT NOT NULL,
              claim TEXT NOT NULL,
              path TEXT NOT NULL,
              feature_flags TEXT NOT NULL,
              search_terms TEXT NOT NULL,
              surface TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
              symbol,
              port_key,
              quote,
              claim,
              path,
              feature_flags,
              search_terms,
              product UNINDEXED,
              content='facts',
              content_rowid='rowid',
              tokenize="porter unicode61 tokenchars '_-$'"
            );
            """
        )

    @classmethod
    def from_register(
        cls,
        register: FactsRegister,
        db_path: str | Path = ":memory:",
    ) -> FactsSearchIndex:
        idx = cls(db_path=db_path)
        idx._product = register.product
        idx._facts_by_code = {code: fact for code, fact in register.facts.items() if fact.state != FactState.RETIRED}

        fact_rows_to_insert: list[dict[str, object]] = []
        emitted_codes: set[str] = set()
        next_idx = 0
        for r in register.fact_rows:
            code = str(r.get("fact_code") or "")
            if not code or code in emitted_codes or code not in idx._facts_by_code:
                continue
            emitted_codes.add(code)
            rows = fact_to_rows(register.product, idx._facts_by_code[code], start_idx=next_idx)
            fact_rows_to_insert.extend(rows)
            next_idx += len(rows)

        for code in sorted(idx._facts_by_code):
            if code in emitted_codes:
                continue
            rows = fact_to_rows(register.product, idx._facts_by_code[code], start_idx=next_idx)
            fact_rows_to_insert.extend(rows)
            next_idx += len(rows)

        fact_params: list[tuple[object, ...]] = []
        fts_params: list[tuple[object, ...]] = []
        for i, row in enumerate(fact_rows_to_insert):
            rowid = i + 1
            symbol = str(row.get("symbol") or "")
            port_key = str(row.get("port_key") or "")
            path = str(row.get("path") or "")
            quote = str(row.get("quote") or "")
            claim = str(row.get("claim") or "")
            ff_text = str(row.get("feature_flags") or "")
            surface = str(row.get("surface") or "API")
            fact_code = str(row.get("fact_code") or "")
            fact_idx = int(row["fact_idx"]) if isinstance(row.get("fact_idx"), int) else i
            search_terms = " ".join(split_compound_words(f"{symbol} {port_key} {path} {quote} {claim}"))
            fact_params.append(
                (
                    rowid,
                    register.product,
                    fact_idx,
                    fact_code,
                    symbol,
                    port_key,
                    quote,
                    claim,
                    path,
                    ff_text,
                    search_terms,
                    surface,
                )
            )
            fts_params.append((rowid, symbol, port_key, quote, claim, path, ff_text, search_terms, register.product))

        with idx._conn:
            idx._conn.executemany(
                """
                INSERT INTO facts (
                  rowid, product, fact_idx, fact_code, symbol, port_key, quote, claim, path, feature_flags, search_terms, surface
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                fact_params,
            )
            idx._conn.executemany(
                """
                INSERT INTO facts_fts (
                  rowid, symbol, port_key, quote, claim, path, feature_flags, search_terms, product
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                fts_params,
            )
        return idx

    def _run_bm25(self, expr: str, limit: int) -> list[tuple[int, str, str, str, str, str, str, str, float]]:
        try:
            cur = self._conn.execute(
                """
                SELECT f.fact_idx, f.fact_code, f.surface, f.symbol, f.port_key, f.path, f.quote, f.claim,
                       bm25(facts_fts, 6.0, 8.0, 4.0, 3.0, 1.5, 1.0, 2.5) AS score
                FROM facts_fts
                JOIN facts f ON f.rowid = facts_fts.rowid
                WHERE facts_fts MATCH ?
                ORDER BY score ASC
                LIMIT ?
                """,
                (expr, limit),
            )
            return list(cur.fetchall())
        except sqlite3.OperationalError:
            return []

    def search(
        self,
        query_text: str,
        *,
        surfaces: tuple[str, ...] = (),
        states: tuple[FactState, ...] = (),
        limit: int = 20,
    ) -> tuple[Fact, ...]:
        surf_filter = {s.lower() for s in surfaces}
        state_filter = set(states)
        exact_ids, general_terms = extract_query_tokens(query_text)
        route_substrings = _extract_route_substrings(exact_ids)
        exact_low = {eid.lower() for eid in exact_ids if len(eid) >= 3}

        fetch_cap = max(40, limit * 3)
        row_scores: dict[tuple[int, str], float] = {}

        def add_score(f_idx: int, f_code: str, delta: float) -> None:
            key = (f_idx, f_code)
            row_scores[key] = row_scores.get(key, 0.0) + delta

        # 1. Exact identifier BM25 pass
        if exact_ids:
            exact_expr = " OR ".join(_expand_fts_term(t) for t in exact_ids)
            seen_exact: set[int] = set()
            for rank, row in enumerate(self._run_bm25(exact_expr, fetch_cap)):
                f_idx, f_code, _surf, sym, pk, path, quote, claim, bm25_score = row
                seen_exact.add(f_idx)
                route_bonus = _compute_route_substring_boost(pk, path, quote, claim, route_substrings)
                sym_low = sym.lower()
                sym_tail = sym_low.rsplit(".", 1)[-1]
                exact_sym_bonus = (
                    18.0 if (sym_low in exact_low or sym_tail in exact_low or (pk and pk.lower() in exact_low)) else 0.0
                )
                add_score(
                    f_idx,
                    f_code,
                    max(0.0, 36.0 - rank) + max(0.0, -float(bm25_score)) + route_bonus + exact_sym_bonus,
                )

            if route_substrings and len(exact_ids) > len(route_substrings):
                route_expr = " OR ".join(_escape_fts_term(r) for r in route_substrings)
                for rank, row in enumerate(self._run_bm25(route_expr, 16)):
                    f_idx, f_code, _surf, _sym, pk, path, quote, claim, bm25_score = row
                    if f_idx in seen_exact:
                        continue
                    route_bonus = _compute_route_substring_boost(pk, path, quote, claim, route_substrings)
                    if route_bonus > 0.0:
                        add_score(f_idx, f_code, max(0.0, 32.0 - rank) + max(0.0, -float(bm25_score)) + route_bonus)

        # 2. Combined exact + general BM25 pass
        all_terms = list(dict.fromkeys([*exact_ids, *general_terms]))[:32]
        if all_terms:
            all_expr = " OR ".join(_expand_fts_term(t) for t in all_terms)
            for rank, row in enumerate(self._run_bm25(all_expr, fetch_cap)):
                f_idx, f_code, _surf, _sym, pk, path, quote, claim, bm25_score = row
                route_bonus = _compute_route_substring_boost(pk, path, quote, claim, route_substrings)
                add_score(f_idx, f_code, max(0.0, 24.0 - rank) + max(0.0, -float(bm25_score)) * 1.25 + route_bonus)

        # 3. Direct fact-code lookup when caller explicitly names a code (e.g. `PROD-API-F-0001`).
        q_upper = query_text.upper()
        for tok in re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+){2,}-\d+", q_upper):
            if tok in self._facts_by_code:
                add_score(-1, tok, 100.0)

        code_best: dict[str, tuple[float, int]] = {}
        for (f_idx, f_code), sc in row_scores.items():
            fact = self._facts_by_code.get(f_code)
            if fact is None:
                continue
            if surf_filter and fact.surface.lower() not in surf_filter:
                continue
            if state_filter and fact.state not in state_filter:
                continue
            prev = code_best.get(f_code)
            if prev is None or sc > prev[0] or (sc == prev[0] and f_idx < prev[1]):
                code_best[f_code] = (sc, f_idx)

        ranked_codes = sorted(code_best.items(), key=lambda kv: (-kv[1][0], kv[1][1], kv[0]))
        return tuple(self._facts_by_code[code] for code, _ in ranked_codes[: max(1, limit)])

    def close(self) -> None:
        self._conn.close()


def compute_impact(
    register: FactsRegister,
    codes: Sequence[str],
    *,
    search_index: FactsSearchIndex | None = None,
) -> ImpactOutput:
    _ = search_index
    target_codes = set(codes)
    claims_by_page: dict[str, list[ImpactClaimHit]] = {}
    referenced_seams: set[str] = set()

    for claim in sorted(register.claims.values(), key=lambda c: (c.page, c.line, c.claim_id)):
        if not (set(claim.codes) & target_codes):
            continue
        claims_by_page.setdefault(claim.page, []).append(
            ImpactClaimHit(
                claim_id=claim.claim_id,
                line=claim.line,
                state=claim.state,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
            )
        )
        referenced_seams.update(claim.cross_codes)

    seam_lookup: dict[str, SeamFact] = {sf.code: sf for items in register.seams.values() for sf in items}
    seam_hits = tuple(
        ImpactSeamHit(
            product=seam_lookup[sc].product,
            code=seam_lookup[sc].code,
            summary=seam_lookup[sc].summary,
        )
        for sc in sorted(referenced_seams)
        if sc in seam_lookup
    )
    pages = tuple(ImpactPage(page=page_path, claims=tuple(hits)) for page_path, hits in sorted(claims_by_page.items()))
    return ImpactOutput(pages=pages, seams=seam_hits)
