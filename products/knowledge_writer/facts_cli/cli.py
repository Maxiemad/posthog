"""Command-line argument parsing, role enforcement, and JSON/human output for `facts`."""

from __future__ import annotations

import io
import os
import sys
import json
import argparse
import dataclasses
from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import NoReturn

from .commands import (
    cmd_bind,
    cmd_check,
    cmd_edit,
    cmd_export,
    cmd_groom,
    cmd_impact,
    cmd_judge,
    cmd_propose,
    cmd_query,
    cmd_retire,
    cmd_settle,
)
from .types import (
    DOCS_REPO_DIR_ENV,
    EXIT_OK,
    FACTS_PRODUCT_ENV,
    FACTS_REPO_DIR_ENV,
    FACTS_ROLE_ENV,
    FACTS_RUN_ID_ENV,
    ROLE_ALLOWED_COMMANDS,
    SOURCE_REPO_DIR_ENV,
    BindDraftInput,
    BindInput,
    CallerRole,
    CheckInput,
    CliResult,
    EditDraftInput,
    EditInput,
    ExportInput,
    FactsError,
    FactState,
    FactsUsageError,
    FactsValidationError,
    FactsWorkspace,
    GroomInput,
    GroomVerdictInput,
    ImpactInput,
    JudgeInput,
    PinSpec,
    ProposeDraftInput,
    ProposeInput,
    QueryInput,
    QueryOutput,
    RetireInput,
    SettleInput,
    SettleOutcome,
    VerdictKind,
)

_KEY_OVERRIDES: Mapping[str, str] = {
    "from_state": "from",
    "to_state": "to",
}
_OMIT_WHEN_NONE: frozenset[str] = frozenset({"start_line", "end_line", "prose"})
_OMIT_FIELDS: frozenset[str] = frozenset({"cross_codes"})


class _HelpRequested(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class _FactsParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise FactsUsageError(message)

    def print_help(self, file: object = None) -> None:
        buf = io.StringIO()
        super().print_help(buf)
        raise _HelpRequested(buf.getvalue())


def build_parser() -> argparse.ArgumentParser:
    parser = _FactsParser(prog="facts", description="Deterministic derived-knowledge CLI.")
    parser.add_argument("--product", default=None, help="Product slug (or FACTS_PRODUCT).")
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit structured JSON.")
    parser.add_argument("--facts-dir", type=Path, default=None)
    parser.add_argument("--docs-dir", type=Path, default=None)
    parser.add_argument("--source-dir", type=Path, default=None)

    subs = parser.add_subparsers(dest="command")

    p_check = subs.add_parser("check", prog="facts check")
    p_check.add_argument("--repo", default=None)
    p_check.add_argument("--commit", default=None)
    p_check.add_argument("--diff", type=Path, default=None)
    p_check.add_argument("--title", default="")

    p_query = subs.add_parser("query", prog="facts query")
    p_query.add_argument("text")
    p_query.add_argument("--surface", nargs="+", default=())
    p_query.add_argument("--state", nargs="+", default=())
    p_query.add_argument("--limit", type=int, default=20)

    p_impact = subs.add_parser("impact", prog="facts impact")
    p_impact.add_argument("codes", nargs="+")

    p_judge = subs.add_parser("judge", prog="facts judge")
    p_judge.add_argument("claim_id")
    j_grp = p_judge.add_mutually_exclusive_group(required=True)
    j_grp.add_argument("--clear", action="store_true")
    j_grp.add_argument("--contradicted", action="store_true")
    p_judge.add_argument("--reason", required=True)

    p_groom = subs.add_parser("groom", prog="facts groom")
    p_groom.add_argument("claim_id", nargs="?")
    g_grp = p_groom.add_mutually_exclusive_group(required=False)
    g_grp.add_argument("--clear", action="store_true")
    g_grp.add_argument("--contradicted", action="store_true")
    p_groom.add_argument("--reason", default=None)
    p_groom.add_argument("--stdin", action="store_true")

    p_propose = subs.add_parser("propose", prog="facts propose")
    p_propose.add_argument("--run", dest="run_id", default=None)
    p_propose.add_argument("--surface", default=None)
    p_propose.add_argument("--summary", default=None)
    p_propose.add_argument("--pin", action="append", default=[])
    p_propose.add_argument("--quote", action="append", default=[])
    p_propose.add_argument("--flag", default=None)
    p_propose.add_argument("--stdin", action="store_true")

    p_edit = subs.add_parser("edit", prog="facts edit")
    p_edit.add_argument("code", nargs="?")
    p_edit.add_argument("--run", dest="run_id", default=None)
    p_edit.add_argument("--summary", default=None)
    p_edit.add_argument("--pin", action="append", default=[])
    p_edit.add_argument("--quote", action="append", default=[])
    p_edit.add_argument("--stdin", action="store_true")

    p_retire = subs.add_parser("retire", prog="facts retire")
    p_retire.add_argument("code")
    p_retire.add_argument("--reason", required=True)
    p_retire.add_argument("--replaced-by", default=None)
    p_retire.add_argument("--run", dest="run_id", default=None)
    p_retire.add_argument("--force", action="store_true")

    p_bind = subs.add_parser("bind", prog="facts bind")
    p_bind.add_argument("page")
    b_loc = p_bind.add_mutually_exclusive_group(required=False)
    b_loc.add_argument("--line", type=int, default=None)
    b_loc.add_argument("--claim", dest="claim_id", default=None)
    b_target = p_bind.add_mutually_exclusive_group(required=False)
    b_target.add_argument("--codes", default=None)
    b_target.add_argument("--prose", default=None)
    p_bind.add_argument("--run", dest="run_id", default=None)
    p_bind.add_argument("--stdin", action="store_true")

    p_export = subs.add_parser("export", prog="facts export")
    p_export.add_argument("--run", dest="run_id", default=None)
    p_export.add_argument("--out", type=Path, required=True)

    p_settle = subs.add_parser("settle", prog="facts settle")
    p_settle.add_argument("run_id")
    p_settle.add_argument("--pr", type=int, required=True)
    s_grp = p_settle.add_mutually_exclusive_group(required=True)
    s_grp.add_argument("--merged", action="store_true")
    s_grp.add_argument("--closed", action="store_true")
    p_settle.add_argument("--staged", type=Path, required=True)

    return parser


def check_caller_role(role: CallerRole | None, command: str) -> None:
    if role is None:
        return
    allowed = ROLE_ALLOWED_COMMANDS.get(role, frozenset())
    if command not in allowed:
        raise FactsValidationError(f"Role {role.value!r} is not permitted to invoke `facts {command}`.")


def resolve_workspace(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> FactsWorkspace:
    active_env = env if env is not None else os.environ
    facts_dir = args.facts_dir or Path(active_env.get(FACTS_REPO_DIR_ENV, "."))
    docs_dir = args.docs_dir or Path(active_env.get(DOCS_REPO_DIR_ENV, "."))
    raw_source_env = active_env.get(SOURCE_REPO_DIR_ENV, "").strip()
    source_dir = args.source_dir or (Path(raw_source_env) if raw_source_env else Path("."))

    role_str = active_env.get(FACTS_ROLE_ENV, "").strip().lower()
    role: CallerRole | None = None
    if role_str:
        try:
            role = CallerRole(role_str)
        except ValueError as err:
            raise FactsUsageError(f"Unknown FACTS_ROLE: {role_str!r}") from err

    run_id = active_env.get(FACTS_RUN_ID_ENV, "").strip() or None
    source_dirs: dict[str, Path] = {
        "docs": docs_dir,
        "posthog.com": docs_dir,
        "posthog-com": docs_dir,
    }
    if docs_dir.name:
        source_dirs[docs_dir.name] = docs_dir
    if source_dir.name:
        source_dirs[source_dir.name] = source_dir
    if args.source_dir is not None or bool(raw_source_env):
        source_dirs.setdefault("posthog", source_dir)

    return FactsWorkspace(
        facts_dir=facts_dir,
        docs_dir=docs_dir,
        source_dirs=source_dirs,
        role=role,
        run_id=run_id,
    )


def _parse_pin_flag(pin_str: str, quote_str: str) -> PinSpec:
    if ":" not in pin_str or "#" not in pin_str:
        raise FactsUsageError(f"Invalid --pin format {pin_str!r}; expected <repo>:<path>#<symbol>.")
    repo, rest = pin_str.split(":", 1)
    path, symbol = rest.rsplit("#", 1)
    if not repo or not path or not symbol:
        raise FactsUsageError(f"Invalid --pin format {pin_str!r}; expected <repo>:<path>#<symbol>.")
    return PinSpec(repo=repo, path=path, symbol=symbol, quote=quote_str)


def _load_stdin_dict(stdin_text: str | None) -> dict[str, object]:
    raw = stdin_text if stdin_text is not None else sys.stdin.read()
    try:
        parsed = json.loads(raw)
    except ValueError as err:
        raise FactsUsageError(f"Invalid JSON on --stdin: {err}") from err
    if not isinstance(parsed, dict):
        raise FactsUsageError("Expected a JSON object on --stdin.")
    return parsed


def _parse_stdin_pins(raw_pins: object) -> tuple[PinSpec, ...]:
    if not isinstance(raw_pins, list) or not raw_pins:
        raise FactsUsageError("Each batch entry requires a non-empty `pins` array.")
    specs: list[PinSpec] = []
    for item in raw_pins:
        if not isinstance(item, dict):
            raise FactsUsageError("Each pin must be a JSON object.")
        for key in ("repo", "path", "symbol", "quote"):
            if not isinstance(item.get(key), str) or not str(item[key]):
                raise FactsUsageError(f"Pin missing string field {key!r}.")
        specs.append(
            PinSpec(
                repo=str(item["repo"]),
                path=str(item["path"]),
                symbol=str(item["symbol"]),
                quote=str(item["quote"]),
            )
        )
    return tuple(specs)


def _build_groom_input(product: str, args: argparse.Namespace, stdin_text: str | None) -> GroomInput:
    if args.stdin:
        body = _load_stdin_dict(stdin_text)
        raw_verdicts = body.get("verdicts")
        if not isinstance(raw_verdicts, list) or not raw_verdicts:
            raise FactsUsageError("`groom --stdin` requires a non-empty `verdicts` array.")
        items: list[GroomVerdictInput] = []
        for entry in raw_verdicts:
            if not isinstance(entry, dict) or not entry.get("claimId") or not entry.get("reason"):
                raise FactsUsageError("Each groom verdict requires `claimId`, `verdict`, and `reason`.")
            try:
                verdict = VerdictKind(str(entry.get("verdict")))
            except ValueError as err:
                raise FactsUsageError(f"Invalid groom verdict: {entry.get('verdict')!r}") from err
            items.append(
                GroomVerdictInput(
                    claim_id=str(entry["claimId"]),
                    verdict=verdict,
                    reason=str(entry["reason"]),
                )
            )
        return GroomInput(product=product, verdicts=tuple(items), batch=True)

    if not args.claim_id or not args.reason or (args.clear == args.contradicted):
        raise FactsUsageError("`facts groom <claim-id>` requires (--clear | --contradicted) and --reason.")
    verdict = VerdictKind.CLEAR if args.clear else VerdictKind.CONTRADICTED
    return GroomInput(
        product=product,
        verdicts=(GroomVerdictInput(claim_id=args.claim_id, verdict=verdict, reason=args.reason),),
        batch=False,
    )


def _build_propose_input(
    product: str,
    run_id: str,
    args: argparse.Namespace,
    stdin_text: str | None,
) -> ProposeInput:
    if args.stdin:
        body = _load_stdin_dict(stdin_text)
        raw_facts = body.get("facts")
        if not isinstance(raw_facts, list) or not raw_facts:
            raise FactsUsageError("`propose --stdin` requires a non-empty `facts` array.")
        drafts: list[ProposeDraftInput] = []
        for entry in raw_facts:
            if not isinstance(entry, dict) or not entry.get("surface") or not entry.get("summary"):
                raise FactsUsageError("Each proposed fact requires `surface`, `summary`, and `pins`.")
            flag_val = entry.get("flag")
            drafts.append(
                ProposeDraftInput(
                    surface=str(entry["surface"]),
                    summary=str(entry["summary"]),
                    pins=_parse_stdin_pins(entry.get("pins")),
                    flag=str(flag_val) if isinstance(flag_val, str) and flag_val else None,
                )
            )
        return ProposeInput(product=product, run_id=run_id, facts=tuple(drafts), batch=True)

    if not args.surface or not args.summary or not args.pin or len(args.pin) != len(args.quote):
        raise FactsUsageError("`propose` requires --surface, --summary, and matching --pin / --quote flags.")
    pins = tuple(_parse_pin_flag(p, q) for p, q in zip(args.pin, args.quote))
    return ProposeInput(
        product=product,
        run_id=run_id,
        facts=(ProposeDraftInput(surface=args.surface, summary=args.summary, pins=pins, flag=args.flag),),
        batch=False,
    )


def _build_edit_input(
    product: str,
    run_id: str,
    args: argparse.Namespace,
    stdin_text: str | None,
) -> EditInput:
    if args.stdin:
        body = _load_stdin_dict(stdin_text)
        raw_edits = body.get("edits")
        if not isinstance(raw_edits, list) or not raw_edits:
            raise FactsUsageError("`edit --stdin` requires a non-empty `edits` array.")
        drafts: list[EditDraftInput] = []
        for entry in raw_edits:
            if not isinstance(entry, dict) or not entry.get("code"):
                raise FactsUsageError("Each edit entry requires `code`.")
            raw_pins = entry.get("pins")
            pins = _parse_stdin_pins(raw_pins) if raw_pins is not None else ()
            summ = entry.get("summary")
            drafts.append(
                EditDraftInput(
                    code=str(entry["code"]),
                    summary=str(summ) if isinstance(summ, str) else None,
                    pins=pins,
                )
            )
        return EditInput(product=product, run_id=run_id, edits=tuple(drafts), batch=True)

    if not args.code:
        raise FactsUsageError("`facts edit <code>` requires a fact code or --stdin.")
    if len(args.pin) != len(args.quote):
        raise FactsUsageError("Each --pin on `facts edit` requires a matching --quote.")
    pins = tuple(_parse_pin_flag(p, q) for p, q in zip(args.pin, args.quote))
    return EditInput(
        product=product,
        run_id=run_id,
        edits=(EditDraftInput(code=args.code, summary=args.summary, pins=pins),),
        batch=False,
    )


def _build_bind_input(
    product: str,
    run_id: str | None,
    args: argparse.Namespace,
    stdin_text: str | None,
) -> BindInput:
    if args.stdin:
        body = _load_stdin_dict(stdin_text)
        raw_bindings = body.get("bindings")
        if not isinstance(raw_bindings, list) or not raw_bindings:
            raise FactsUsageError("`bind --stdin` requires a non-empty `bindings` array.")
        drafts: list[BindDraftInput] = []
        for entry in raw_bindings:
            if not isinstance(entry, dict):
                raise FactsUsageError("Each binding entry must be a JSON object.")
            line_val = entry.get("line")
            cid_val = entry.get("claimId")
            codes_raw = entry.get("codes")
            prose_val = entry.get("prose")
            drafts.append(
                BindDraftInput(
                    line=int(line_val) if isinstance(line_val, int) else None,
                    claim_id=str(cid_val) if isinstance(cid_val, str) and cid_val else None,
                    codes=tuple(str(c) for c in codes_raw) if isinstance(codes_raw, list) else (),
                    prose=str(prose_val) if isinstance(prose_val, str) and prose_val else None,
                )
            )
        return BindInput(product=product, page=args.page, bindings=tuple(drafts), run_id=run_id, batch=True)

    if (args.line is None) == (args.claim_id is None):
        raise FactsUsageError("`facts bind` requires either --line <n> or --claim <id>.")
    if (args.codes is None) == (args.prose is None):
        raise FactsUsageError("`facts bind` requires either --codes <c1,c2> or --prose <ref>.")
    codes = tuple(c.strip() for c in str(args.codes).split(",") if c.strip()) if args.codes else ()
    return BindInput(
        product=product,
        page=args.page,
        bindings=(BindDraftInput(line=args.line, claim_id=args.claim_id, codes=codes, prose=args.prose),),
        run_id=run_id,
        batch=False,
    )


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part.capitalize() for part in parts[1:])


def _normalize_json_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list):
        return [_normalize_json_value(item) for item in value]
    return value


def _camel_dict_factory(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, raw_val in pairs:
        if key in _OMIT_FIELDS or (key in _OMIT_WHEN_NONE and raw_val is None):
            continue
        mapped_key = _KEY_OVERRIDES.get(key, _snake_to_camel(key))
        out[mapped_key] = _normalize_json_value(raw_val)
    return out


def _to_json_obj(result: object) -> dict[str, object]:
    if not dataclasses.is_dataclass(result) or isinstance(result, type):
        raise TypeError(f"Unsupported output payload: {type(result)!r}")
    return dataclasses.asdict(result, dict_factory=_camel_dict_factory)


def _format_human(result: object) -> str:
    if isinstance(result, QueryOutput):
        lines = [f"{m.code}\t{m.state.value}\t{m.surface}\t{m.summary}" for m in result.matches]
        return "\n".join(lines) + ("\n" if lines else "")
    return json.dumps(_to_json_obj(result), indent=2) + "\n"


def _dispatch_subcommand(
    command: str,
    product: str,
    workspace: FactsWorkspace,
    args: argparse.Namespace,
    stdin_text: str | None,
) -> object:
    if command == "check":
        return cmd_check(
            workspace,
            CheckInput(
                product=product,
                repo=args.repo,
                commit=args.commit,
                diff_path=args.diff,
                title=args.title,
            ),
        )
    if command == "query":
        try:
            states = tuple(FactState(s) for s in args.state)
        except ValueError as err:
            raise FactsUsageError(f"Invalid --state value: {err}") from err
        return cmd_query(
            workspace,
            QueryInput(
                product=product,
                text=args.text,
                surfaces=tuple(args.surface),
                states=states,
                limit=args.limit,
            ),
        )
    if command == "impact":
        return cmd_impact(workspace, ImpactInput(product=product, codes=tuple(args.codes)))
    if command == "judge":
        verdict = VerdictKind.CLEAR if args.clear else VerdictKind.CONTRADICTED
        return cmd_judge(
            workspace,
            JudgeInput(product=product, claim_id=args.claim_id, verdict=verdict, reason=args.reason),
        )
    if command == "groom":
        return cmd_groom(workspace, _build_groom_input(product, args, stdin_text))

    run_id = getattr(args, "run_id", None) or workspace.run_id
    if command == "propose":
        if not run_id:
            raise FactsUsageError("`facts propose` requires --run <id> or FACTS_RUN_ID.")
        return cmd_propose(workspace, _build_propose_input(product, run_id, args, stdin_text))
    if command == "edit":
        if not run_id:
            raise FactsUsageError("`facts edit` requires --run <id> or FACTS_RUN_ID.")
        return cmd_edit(workspace, _build_edit_input(product, run_id, args, stdin_text))
    if command == "retire":
        return cmd_retire(
            workspace,
            RetireInput(
                product=product,
                code=args.code,
                reason=args.reason,
                replaced_by=args.replaced_by,
                run_id=run_id,
                force=bool(args.force),
            ),
        )
    if command == "bind":
        return cmd_bind(workspace, _build_bind_input(product, run_id, args, stdin_text))
    if command == "export":
        if not run_id:
            raise FactsUsageError("`facts export` requires --run <id> or FACTS_RUN_ID.")
        return cmd_export(workspace, ExportInput(product=product, run_id=run_id, out_path=args.out))
    if command == "settle":
        outcome = SettleOutcome.MERGED if args.merged else SettleOutcome.CLOSED
        return cmd_settle(
            workspace,
            SettleInput(
                product=product,
                run_id=args.run_id,
                pr_number=args.pr,
                outcome=outcome,
                staged_path=args.staged,
            ),
        )
    raise FactsUsageError(f"Unknown subcommand: {command!r}")


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdin_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CliResult:
    active_env = env if env is not None else os.environ
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
        if not args.command:
            raise FactsUsageError("Missing subcommand.")
        product = (args.product or active_env.get(FACTS_PRODUCT_ENV, "")).strip()
        if not product:
            raise FactsUsageError("Missing --product <slug> (or FACTS_PRODUCT).")
        workspace = resolve_workspace(args, active_env)
        check_caller_role(workspace.role, args.command)
        output = _dispatch_subcommand(args.command, product, workspace, args, stdin_text)
    except _HelpRequested as help_req:
        return CliResult(exit_code=EXIT_OK, stdout=help_req.text, stderr="")
    except FactsError as err:
        return CliResult(exit_code=err.exit_code, stdout="", stderr=f"error: {err}\n")

    rendered = json.dumps(_to_json_obj(output)) + "\n" if args.json_output else _format_human(output)
    return CliResult(exit_code=EXIT_OK, stdout=rendered, stderr="")


def main(argv: Sequence[str] | None = None) -> int:
    res = run_cli(argv)
    if res.stdout:
        sys.stdout.write(res.stdout)
    if res.stderr:
        sys.stderr.write(res.stderr)
    return res.exit_code
