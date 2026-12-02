"""Typed command handlers for the 11 `facts` CLI subcommands."""

from __future__ import annotations

from .types import (
    BindBatchOutput,
    BindInput,
    BindOutput,
    CheckInput,
    CheckOutput,
    EditBatchOutput,
    EditInput,
    EditOutput,
    ExportInput,
    ExportOutput,
    FactsWorkspace,
    GroomBatchOutput,
    GroomInput,
    GroomOutput,
    ImpactInput,
    ImpactOutput,
    JudgeInput,
    JudgeOutput,
    ProposeBatchOutput,
    ProposeInput,
    ProposeOutput,
    QueryInput,
    QueryOutput,
    RetireInput,
    RetireOutput,
    SettleInput,
    SettleOutput,
)


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    raise NotImplementedError


def cmd_query(workspace: FactsWorkspace, payload: QueryInput) -> QueryOutput:
    raise NotImplementedError


def cmd_impact(workspace: FactsWorkspace, payload: ImpactInput) -> ImpactOutput:
    raise NotImplementedError


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    raise NotImplementedError


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    raise NotImplementedError


def cmd_propose(workspace: FactsWorkspace, payload: ProposeInput) -> ProposeOutput | ProposeBatchOutput:
    raise NotImplementedError


def cmd_edit(workspace: FactsWorkspace, payload: EditInput) -> EditOutput | EditBatchOutput:
    raise NotImplementedError


def cmd_retire(workspace: FactsWorkspace, payload: RetireInput) -> RetireOutput:
    raise NotImplementedError


def cmd_bind(workspace: FactsWorkspace, payload: BindInput) -> BindOutput | BindBatchOutput:
    raise NotImplementedError


def cmd_export(workspace: FactsWorkspace, payload: ExportInput) -> ExportOutput:
    raise NotImplementedError


def cmd_settle(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    raise NotImplementedError
