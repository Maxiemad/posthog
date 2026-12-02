"""Command-line argument parsing, role enforcement, and JSON/human output for `facts`."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence

from .types import CallerRole, CliResult, FactsWorkspace


def build_parser() -> argparse.ArgumentParser:
    raise NotImplementedError


def check_caller_role(role: CallerRole | None, command: str) -> None:
    raise NotImplementedError


def resolve_workspace(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> FactsWorkspace:
    raise NotImplementedError


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdin_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CliResult:
    raise NotImplementedError


def main(argv: Sequence[str] | None = None) -> int:
    raise NotImplementedError
