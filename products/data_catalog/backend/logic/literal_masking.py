"""Mask the secrets in a project's query text before a model reads it.

The proposed metrics flow sends example queries to a model provider and stores the drafts that come back. A literal or
a comment in a query can hold a credential, and the drafter copies such a value into its definition. The masker
replaces each secret with a placeholder, so the prompts and the stored rows never hold the secret, and nothing puts it
back.

The masker changes no other value. Email addresses, IP addresses and ids go to the model and into the stored rows as
they are.
"""

import re
from collections.abc import Iterable, Sequence
from urllib.parse import unquote

from posthog.hogql import ast
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.escape_sql import escape_hogql_string
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.visitor import TraversingVisitor

from posthog.dataclasses import frozen
from posthog.models.utils import (
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
    PERSONAL_API_KEY_PREFIX,
    SECRET_API_TOKEN_PREFIX,
)

_PLACEHOLDER = re.compile(r"__masked_secret_[1-9][0-9]*__")
# A model can change the case of a placeholder or drop an underscore. Such a variant is not a placeholder of the run.
_PLACEHOLDER_VARIANT = re.compile(r"_*masked_secret_[0-9]+_*", re.IGNORECASE)

PLACEHOLDER_PROMPT = """Some secrets in the queries are masked. A placeholder such as '__masked_secret_1__' stands for \
one secret, such as an API key, a token or a password. The same placeholder always stands for the same secret. When \
your answer needs such a value, copy its placeholder exactly. Do not change a placeholder, and do not make up a new \
one."""

# Raise this when the masker starts to mask more, so a run drafts again each measure that an older masker let through.
MASKING_VERSION = 2

# Field names are compared without case and without separators, so `apiKey`, `api_key` and `x-api-key` all match.
_SECRET_FIELD_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "pwd",
    "apikey",
    "privatekey",
    "credential",
    "authorization",
    "cookie",
)
# HogQL takes function names in any case, so the names are compared in lowercase.
_COMPARISON_CALLS = frozenset(
    {
        "equals",
        "notequals",
        "less",
        "lessorequals",
        "greater",
        "greaterorequals",
        "in",
        "notin",
        "globalin",
        "globalnotin",
        "has",
        "hasany",
        "hasall",
        "like",
        "ilike",
        "notlike",
        "notilike",
        "match",
        "startswith",
        "endswith",
        "position",
        "positioncaseinsensitive",
        "multisearchany",
        "multimatchany",
    }
)
# The JSONExtract functions take the property key as a string argument, so the key names a field and is not a value.
_JSON_EXTRACT_PREFIX = "jsonextract"

# The Signals product masks the same credential shapes in report text, in
# `products/signals/backend/credential_redaction.py`. Its facade does not expose that module, so the shapes repeat
# here. The project API token (`phc_`) is public, so it is not in the list.
_SECRET_SHAPES = (
    re.compile(
        r"\b(?:"
        + "|".join(
            re.escape(prefix)
            for prefix in (
                PERSONAL_API_KEY_PREFIX,
                SECRET_API_TOKEN_PREFIX,
                OAUTH_ACCESS_TOKEN_PREFIX,
                OAUTH_REFRESH_TOKEN_PREFIX,
            )
        )
        + r")[A-Za-z0-9]{16,}\b"
    ),
    re.compile(r"\bgh[psour]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    # The user and the password in a URL, such as `https://user:password@example.com/`.
    re.compile(r"(?<=://)[^/\s:@']+:[^/\s@']+(?=@)"),
)
# An email address and a UUID are long and mix letters and digits, but they are not random strings, so the masker
# leaves them as they are.
_EMAIL = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._+-]*@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}(?![\w-])"
)
_UUID = re.compile(r"(?<![0-9A-Fa-f-])[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f-])")
# The key leaves out `?`, so a long run of `?` costs one scan and not one scan for each `?`.
_URL_PARAMETER_VALUE = re.compile(r"(?<=[?&])([^=&#?\s]+)=([^&#\s]+)")
# A random string is long, has no space, and has letters and digits mixed: a letter touches a digit at least this many
# times. Event names, property values and dates touch a digit a few times at most.
_RANDOM_MIN_CHARS = 24
_RANDOM_MIN_LETTER_DIGIT_TOUCHES = 6
# A random string inside a longer text, such as the token after `Bearer ` or the last part of a webhook URL.
_TOKEN = re.compile(rf"[A-Za-z0-9_.+~-]{{{_RANDOM_MIN_CHARS},}}")
# A shorter known secret matches too much other text, such as a number or a keyword, outside the literal it came from.
_KNOWN_SECRET_MIN_CHARS = 4
_HOGQL_STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.|'')*'")


@frozen
class _Span:
    start: int
    end: int


def _looks_random(text: str) -> bool:
    if len(text) < _RANDOM_MIN_CHARS or any(character.isspace() for character in text):
        return False
    if "://" in text or _EMAIL.search(text) or _UUID.fullmatch(text):
        return False
    touches = sum(
        1
        for left, right in zip(text, text[1:])
        if left.isalnum() and right.isalnum() and left.isalpha() != right.isalpha()
    )
    return touches >= _RANDOM_MIN_LETTER_DIGIT_TOUCHES


def _secret_spans(text: str, known: re.Pattern[str] | None = None) -> list[_Span]:
    """The parts of ``text`` that have a secret shape or match ``known``, in text order, without overlaps."""
    found: list[_Span] = [
        _Span(start=match.start(), end=match.end()) for pattern in _SECRET_SHAPES for match in pattern.finditer(text)
    ]
    if known is not None:
        found.extend(_Span(start=match.start(), end=match.end()) for match in known.finditer(text))
    if "://" in text:
        found.extend(
            _Span(start=match.start(2), end=match.end(2))
            for match in _URL_PARAMETER_VALUE.finditer(text)
            # A parameter named like a secret field holds a secret, also a short one, such as `?password=hunter22`.
            if _looks_random(match.group(2)) or _names_a_secret([unquote(match.group(1)).lower()])
        )
    found.extend(
        _Span(start=match.start(), end=match.end()) for match in _TOKEN.finditer(text) if _looks_random(match.group(0))
    )
    kept: list[_Span] = []
    for span in found:
        if all(span.end <= other.start or span.start >= other.end for other in kept):
            kept.append(span)
    return sorted(kept, key=lambda span: span.start)


class _FieldNames(TraversingVisitor):
    """The lowercase names of the fields that an expression reads, outside any subquery."""

    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()

    def visit_field(self, node: ast.Field) -> None:
        if node.chain and isinstance(node.chain[-1], str):
            self.names.add(node.chain[-1].lower())

    def visit_array_access(self, node: ast.ArrayAccess) -> None:
        if isinstance(node.property, ast.Constant) and isinstance(node.property.value, str):
            self.names.add(node.property.value.lower())
        self.visit(node.array)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower().startswith(_JSON_EXTRACT_PREFIX):
            self.names.update(
                arg.value.lower() for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            )
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        return

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        return


class _StringValues(TraversingVisitor):
    """The string constants of an expression that are values, outside any subquery. A property key is not a value."""

    def __init__(self) -> None:
        super().__init__()
        self.values: list[str] = []

    def visit_constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.values.append(node.value)

    def visit_array_access(self, node: ast.ArrayAccess) -> None:
        self.visit(node.array)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower().startswith(_JSON_EXTRACT_PREFIX):
            for arg in node.args:
                if not isinstance(arg, ast.Constant):
                    self.visit(arg)
            return
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        return

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        return


def _names_a_secret(field_names: Iterable[str]) -> bool:
    return any(part in re.sub(r"[^a-z0-9]", "", name) for name in field_names for part in _SECRET_FIELD_PARTS)


class _ComparedWithSecretFields(TraversingVisitor):
    """The string values that a query compares with a secret field, in query order."""

    def __init__(self) -> None:
        super().__init__()
        self.values: list[str] = []

    def visit_compare_operation(self, node: ast.CompareOperation) -> None:
        self._compare([node.left, node.right])
        super().visit_compare_operation(node)

    def visit_is_distinct_from(self, node: ast.IsDistinctFrom) -> None:
        self._compare([node.left, node.right])
        super().visit_is_distinct_from(node)

    def visit_between_expr(self, node: ast.BetweenExpr) -> None:
        self._compare([node.expr, node.low, node.high])
        super().visit_between_expr(node)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower() in _COMPARISON_CALLS:
            self._compare(node.args)
        super().visit_call(node)

    def _compare(self, operands: Sequence[ast.Expr]) -> None:
        names = []
        for operand in operands:
            reader = _FieldNames()
            reader.visit(operand)
            names.append(reader.names)
        for index, operand in enumerate(operands):
            if not _names_a_secret(name for other in range(len(operands)) if other != index for name in names[other]):
                continue
            values = _StringValues()
            values.visit(operand)
            # An empty value or a bare wildcard, as in `token != ''`, tests for presence and holds no secret.
            self.values.extend(value for value in values.values if value.strip("% "))


class _StringConstants(TraversingVisitor):
    """Each string constant of a query that sits on a quoted literal of the query text."""

    def __init__(self, sql: str) -> None:
        super().__init__()
        self._sql = sql
        self.constants: list[ast.Constant] = []

    def visit_constant(self, node: ast.Constant) -> None:
        # A constant that the parser builds from other syntax has no quoted literal of its own to replace.
        if (
            isinstance(node.value, str)
            and node.start is not None
            and node.end is not None
            and self._sql[node.start : node.start + 1] == "'"
            and self._sql[node.end - 1 : node.end] == "'"
        ):
            self.constants.append(node)


class LiteralMasker:
    """Replace the secrets of one run with placeholders. One secret gets one placeholder in every prompt."""

    def __init__(self) -> None:
        self._placeholders: dict[str, str] = {}

    def mask_queries(self, queries: Sequence[str]) -> list[str | None]:
        """Each query with its secrets masked, or None for a query that does not parse.

        A value that one query compares with a secret field is masked in every query of the call, so the order of the
        queries does not change which values stay visible.
        """
        parsed: list[ast.SelectQuery | ast.SelectSetQuery | None] = []
        for sql in queries:
            try:
                node = parse_select(sql)
            except (BaseHogQLError, RecursionError):
                parsed.append(None)
                continue
            parsed.append(node)
            compared = _ComparedWithSecretFields()
            compared.visit(node)
            for value in compared.values:
                self._placeholder_for(value)
        return [
            None if node is None else self._mask_known(self._mask_query(sql, node))
            for sql, node in zip(queries, parsed)
        ]

    def mask_text(self, text: str) -> str:
        """Mask a text that holds HogQL string literals but is not a query, such as the description of a measure.

        Call it after :meth:`mask_queries`, so a value that a query compares with a secret field is known.
        """
        pieces: list[str] = []
        cursor = 0
        for match in _HOGQL_STRING_LITERAL.finditer(text):
            pieces.append(self._mask_spans(text[cursor : match.start()]))
            pieces.append(self._mask_literal(match.group(0)))
            cursor = match.end()
        pieces.append(self._mask_spans(text[cursor:]))
        return self._mask_known("".join(pieces))

    def unknown_placeholders(self, text: str) -> list[str]:
        """The placeholders in ``text`` that this run did not issue, such as one that a model made up."""
        issued = set(self._placeholders.values())
        return [match.group(0) for match in _PLACEHOLDER_VARIANT.finditer(text) if match.group(0) not in issued]

    def _placeholder_for(self, secret: str) -> str:
        if secret not in self._placeholders:
            self._placeholders[secret] = f"__masked_secret_{len(self._placeholders) + 1}__"
        return self._placeholders[secret]

    def _mask_value(self, value: str) -> str:
        if value in self._placeholders:
            return self._placeholders[value]
        core = value.strip("%")
        if _looks_random(core):
            return value.replace(core, self._placeholder_for(core), 1)
        return self._mask_spans(value)

    def _known_secrets(self) -> re.Pattern[str] | None:
        secrets = sorted(
            (secret for secret in self._placeholders if len(secret) >= _KNOWN_SECRET_MIN_CHARS), key=len, reverse=True
        )
        if not secrets:
            return None
        return re.compile(rf"(?<![A-Za-z0-9_])(?:{'|'.join(map(re.escape, secrets))})(?![A-Za-z0-9_])")

    def _mask_known(self, text: str) -> str:
        """Replace each secret the run knows wherever it appears in ``text``.

        A secret found in a later literal, or repeated in a comment or inside a longer value, is masked there too.
        """
        known = self._known_secrets()
        return text if known is None else known.sub(lambda match: self._placeholders[match.group(0)], text)

    def _mask_spans(self, text: str) -> str:
        pieces: list[str] = []
        cursor = 0
        for span in _secret_spans(text, self._known_secrets()):
            pieces.append(text[cursor : span.start])
            pieces.append(self._placeholder_for(text[span.start : span.end]))
            cursor = span.end
        pieces.append(text[cursor:])
        return "".join(pieces)

    def _mask_literal(self, literal: str) -> str:
        try:
            constant = parse_expr(literal)
        except BaseHogQLError:
            return self._mask_spans(literal)
        if not isinstance(constant, ast.Constant) or not isinstance(constant.value, str):
            return self._mask_spans(literal)
        masked = self._mask_value(constant.value)
        return literal if masked == constant.value else escape_hogql_string(masked)

    def _mask_query(self, sql: str, node: ast.SelectQuery | ast.SelectSetQuery) -> str:
        constants = _StringConstants(sql)
        constants.visit(node)
        pieces: list[str] = []
        cursor = 0
        for constant in sorted(constants.constants, key=lambda constant: constant.start or 0):
            start, end = constant.start or 0, constant.end or 0
            if start < cursor:
                continue
            # Comments and quoted identifiers sit between the literals, and they can hold a secret too.
            pieces.append(self._mask_spans(sql[cursor:start]))
            masked = self._mask_value(constant.value)
            pieces.append(sql[start:end] if masked == constant.value else escape_hogql_string(masked))
            cursor = end
        pieces.append(self._mask_spans(sql[cursor:]))
        return "".join(pieces)


def holds_placeholder(text: str) -> bool:
    return _PLACEHOLDER.search(text) is not None
