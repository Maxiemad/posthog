"""Mask the secrets in a project's query text before a model reads it.

The proposed metrics flow sends example queries to a model provider and stores the drafts that come back. A literal or
a comment in a query can hold a credential, and the drafter copies such a value into its definition. The masker
replaces each secret with a placeholder, so the prompts and the stored rows never hold the secret, and nothing puts it
back.

When a query names a field like a secret field anywhere, the masker masks every string literal and every number in
that query, and drops its comments, because a secret can sit in a shape that no narrower rule finds. A value that a
secret rule finds, or that a query compares with a secret field, is masked in every other query of the run too. A value
that the whole-query rule masks only because it sits in such a query stays visible in the other queries. Other values,
such as email addresses, IP addresses and ids, go to the model and into the stored rows as they are.
"""

import re
import json
from bisect import bisect_left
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
# The underscores before it match only from the start of their run, so a long run costs one scan.
_PLACEHOLDER_VARIANT = re.compile(r"(?:(?<!_)_+)?masked_secret_[0-9]+_*", re.IGNORECASE)

PLACEHOLDER_PROMPT = """Some secrets in the queries are masked. A placeholder such as '__masked_secret_1__' stands for \
one secret, such as an API key, a token or a password. The same placeholder always stands for the same secret. When \
your answer needs such a value, copy its placeholder exactly. Do not change a placeholder, and do not make up a new \
one."""

# Raise this when the masker starts to mask more, so a run drafts again each measure that an older masker let through.
MASKING_VERSION = 8

# A name names a secret field when its last word, or its last words joined, is one of these or its plural. Words split
# at each separator and where a capital follows a lowercase letter, so `api_key`, `apiKey`, `x-api-key`, `access_token`
# and `passwords` match. A count, such as `token_count`, does not match.
_SINGULAR_SECRET_NAMES = frozenset(
    {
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
    }
)
# `tokens` stays out, because LLM token counts such as `$ai_input_tokens` and `prompt_tokens` end in it.
_SECRET_NAMES = _SINGULAR_SECRET_NAMES | {f"{name}s" for name in _SINGULAR_SECRET_NAMES - {"token"}}
_LONGEST_SECRET_NAME_WORDS = 2
_NAME_WORD_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NAME_WORD_SEPARATOR = re.compile(r"[^a-z0-9]+")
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
_JSON_PATH_CALL = "json_value"
_JSON_PATH_START = re.compile(r"\s*\$\s*[.\[]")
_JSON_PATH_PART = re.compile(r"\[([^\[\]]*)\]|([^.\[\]]+)")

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
    # The password in a URL without a user name, such as `redis://:password@example.com/`.
    re.compile(r"(?<=://:)[^/\s@']+(?=@)"),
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
_HOGQL_STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.|'')*'", re.DOTALL)
# The key of a `key=value` pair in a URL, a connection string or a comment names a field too. The match starts only at
# the start of a run of key characters, so a long run without `=` costs one scan and not one scan for each character.
_PAIR_KEY = re.compile(r"(?<![^\s=&#?;:'\"/(),\[\]])([^\s=&#?;:'\"/(),\[\]]+)=(?!=)")
_WORD = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_COMMENT_START = re.compile(r"--|//|#|/\*")
_NUMBER = re.compile(r"(?<![\w$.])(?:0[xX][0-9A-Fa-f]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![\w$])")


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
            # A parameter named like a secret field holds a secret, also a short one, such as `?password=hunter22`. A
            # percent-encoded value is decoded first, because `%` breaks the random shape of a token.
            if _looks_random(match.group(2))
            or _looks_random(unquote(match.group(2)))
            or _names_a_secret([unquote(match.group(1))])
        )
    found.extend(
        _Span(start=match.start(), end=match.end()) for match in _TOKEN.finditer(text) if _looks_random(match.group(0))
    )
    kept: list[_Span] = []
    for span in found:
        index = bisect_left(kept, span.start, key=lambda other: other.start)
        after_previous = index == 0 or kept[index - 1].end <= span.start
        before_next = index == len(kept) or span.end <= kept[index].start
        if after_previous and before_next:
            kept.insert(index, span)
    return kept


def _without_comments(text: str) -> str:
    pieces: list[str] = []
    cursor = position = 0
    # A `/*` after the last `*/` opens no comment, so the scan does not look for its end.
    last_close = text.rfind("*/")
    while start := _COMMENT_START.search(text, position):
        if start.group() != "/*":
            line_end = text.find("\n", start.end())
            end = len(text) if line_end == -1 else line_end
        elif start.end() <= last_close:
            end = text.index("*/", start.end()) + 2
        else:
            position = start.start() + 1
            continue
        pieces.append(text[cursor : start.start()])
        cursor = position = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _string_literals(text: str) -> list[re.Match[str]]:
    """The string literals of a text that is not a parsed query, in text order."""
    literals: list[re.Match[str]] = []
    position = 0
    # When one literal does not close, each later quote is an escaped quote inside it, so none of them closes either.
    while (start := text.find("'", position)) != -1 and (literal := _HOGQL_STRING_LITERAL.match(text, start)):
        literals.append(literal)
        position = literal.end()
    return literals


def _json_path_names(texts: Iterable[str]) -> set[str]:
    """Each part of each text that is a JSON path, such as `auth` and `password` in `$.auth['password']`."""
    return {
        (bracketed or part).strip(" '\"")
        for text in texts
        if _JSON_PATH_START.match(text)
        for bracketed, part in _JSON_PATH_PART.findall(text)
    }


def _path_args(node: ast.Call) -> list[ast.Constant]:
    """The JSON path arguments of a call that takes a path."""
    if node.name.lower() != _JSON_PATH_CALL:
        return []
    return [arg for arg in node.args[1:] if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]


class _FieldNames(TraversingVisitor):
    """The names of the fields that an expression reads, outside any subquery."""

    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()

    def visit_field(self, node: ast.Field) -> None:
        if node.chain and isinstance(node.chain[-1], str):
            self.names.add(node.chain[-1])

    def visit_array_access(self, node: ast.ArrayAccess) -> None:
        if isinstance(node.property, ast.Constant) and isinstance(node.property.value, str):
            self.names.add(node.property.value)
        self.visit(node.array)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower().startswith(_JSON_EXTRACT_PREFIX):
            self.names.update(
                arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            )
        self.names.update(_json_path_names(arg.value for arg in _path_args(node)))
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        return

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        return


class _AllFieldNames(TraversingVisitor):
    """The names of every field that a query reads, in each path part and in each subquery, and the constants that
    are property keys."""

    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()
        self.keys: set[int] = set()

    def visit_field(self, node: ast.Field) -> None:
        self.names.update(part for part in node.chain if isinstance(part, str))

    def visit_array_access(self, node: ast.ArrayAccess) -> None:
        if isinstance(node.property, ast.Constant) and isinstance(node.property.value, str):
            self.names.add(node.property.value)
            self.keys.add(id(node.property))
        super().visit_array_access(node)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower().startswith(_JSON_EXTRACT_PREFIX):
            # The last argument of a call with several can be a default value or a return type, which is not a key.
            keys = {id(arg) for arg in (node.args[1:-1] if len(node.args) > 2 else node.args[1:])}
            for arg in node.args[1:]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    self.names.add(arg.value)
                    if id(arg) in keys:
                        self.keys.add(id(arg))
        self.keys.update(id(arg) for arg in _path_args(node))
        super().visit_call(node)


def _pair_keys(texts: Iterable[str]) -> set[str]:
    return {unquote(key) for text in texts for key in _PAIR_KEY.findall(text)}


def _json_keys(texts: Iterable[str]) -> set[str]:
    """The object keys of each text that parses as a JSON object or array, at any depth."""
    keys: set[str] = set()
    for text in texts:
        if not text.lstrip().startswith(("{", "[")):
            continue
        try:
            pending = [json.loads(text)]
        except ValueError:
            continue
        except RecursionError:
            # The keys of a text that nests too deeply stay unread, so the text counts as one with a secret key.
            keys.add("secret")
            continue
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                keys.update(str(key) for key in item)
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
    return keys


class _StringValues(TraversingVisitor):
    """The string and integer constants of an expression that are values, outside any subquery, as text. A property
    key is not a value."""

    def __init__(self) -> None:
        super().__init__()
        self.values: list[str] = []

    def visit_constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.values.append(node.value)
        # A numeric PIN or key is a secret too, and the text of an integer is how the query and a draft spell it.
        elif isinstance(node.value, int) and not isinstance(node.value, bool):
            self.values.append(str(node.value))

    def visit_array_access(self, node: ast.ArrayAccess) -> None:
        self.visit(node.array)

    def visit_call(self, node: ast.Call) -> None:
        if node.name.lower().startswith(_JSON_EXTRACT_PREFIX):
            for arg in node.args:
                if not isinstance(arg, ast.Constant):
                    self.visit(arg)
            return
        paths = {id(arg) for arg in _path_args(node)}
        for arg in node.args:
            if id(arg) not in paths:
                self.visit(arg)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        return

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        return


def _is_secret_name(name: str) -> bool:
    words = [word for word in _NAME_WORD_SEPARATOR.split(_NAME_WORD_BOUNDARY.sub("_", name).lower()) if word]
    return any(
        "".join(words[-count:]) in _SECRET_NAMES for count in range(1, min(len(words), _LONGEST_SECRET_NAME_WORDS) + 1)
    )


def _names_a_secret(field_names: Iterable[str]) -> bool:
    return any(_is_secret_name(name) for name in field_names)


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
    """Each string constant of a query that sits on a quoted literal or on the text of a template string."""

    def __init__(self, sql: str) -> None:
        super().__init__()
        self._sql = sql
        self.constants: list[ast.Constant] = []
        self.template_texts: set[int] = set()

    def visit_constant(self, node: ast.Constant) -> None:
        if not isinstance(node.value, str) or node.start is None or node.end is None:
            return
        before, after = self._sql[max(node.start - 2, 0) : node.start], self._sql[node.end : node.end + 1]
        # The parser places a template string's text without its quotes, between `f'` or `}` and `'` or `{`. Any other
        # constant without quotes comes from other syntax and has no literal of its own to replace.
        if self._sql[node.start : node.start + 1] == "'" and self._sql[node.end - 1 : node.end] == "'":
            self.constants.append(node)
        elif (before.lower() == "f'" or before.endswith("}")) and after in ("'", "{"):
            self.constants.append(node)
            self.template_texts.add(id(node))


class LiteralMasker:
    """Replace the secrets of one run with placeholders. One secret gets one placeholder in every prompt."""

    def __init__(self) -> None:
        self._placeholders: dict[str, str] = {}
        # The secrets that a secret rule found, which every query of the run masks. A value that the whole-query rule
        # masks only because its query names a secret field is not one, so an event name stays visible elsewhere.
        self._known: set[str] = set()
        self._known_pattern: re.Pattern[str] | None = None
        self._known_in_pattern = 0
        self._collecting = False

    def mask_queries(self, queries: Sequence[str]) -> list[str | None]:
        """Each query with its secrets masked, or None for a query that does not parse.

        A secret that a secret rule finds in one query, or a value that a query compares with a secret field, is masked
        in every query of the call, so the order of the queries does not change which values stay visible.
        """
        parsed: list[tuple[ast.SelectQuery | ast.SelectSetQuery, _AllFieldNames] | None] = []
        for sql in queries:
            try:
                node = parse_select(sql)
            except (BaseHogQLError, RecursionError):
                parsed.append(None)
                continue
            fields = _AllFieldNames()
            fields.visit(node)
            parsed.append((node, fields))
            compared = _ComparedWithSecretFields()
            compared.visit(node)
            for value in compared.values:
                self._placeholder_for(value)
        # A first pass collects the secrets of every query, and the second masks each query with all of them.
        self._collecting = True
        for sql, item in zip(queries, parsed):
            if item is not None:
                self._mask_query(sql, *item)
        self._collecting = False
        return [
            None if item is None else self._mask_known(self._mask_query(sql, *item))
            for sql, item in zip(queries, parsed)
        ]

    def mask_text(self, text: str) -> str:
        """Mask a text that holds HogQL string literals but is not a query, such as the description of a measure.

        Call it after :meth:`mask_queries`, so a value that a query compares with a secret field is known.
        """
        literals = _string_literals(text)
        contents = [literal.group(0)[1:-1] for literal in literals]
        starts = [0, *(literal.end() for literal in literals)]
        ends = [*(literal.start() for literal in literals), len(text)]
        outside = " ".join(text[start:end] for start, end in zip(starts, ends))
        # The text is not parsed, so each word outside the literals and each literal counts as a field name. That masks
        # more than the query rule, never less.
        every_literal = _names_a_secret(
            {*_WORD.findall(outside), *contents}
            | _pair_keys([text])
            | _json_keys(contents)
            | _json_path_names(contents)
        )
        pieces: list[str] = []
        cursor = 0
        for match in literals:
            pieces.append(self._mask_between(text[cursor : match.start()], every_literal))
            pieces.append(self._mask_literal(match.group(0), every_literal))
            cursor = match.end()
        pieces.append(self._mask_between(text[cursor:], every_literal))
        return self._mask_known("".join(pieces))

    def holds_known_secret(self, text: str) -> bool:
        """Whether ``text`` holds a secret that this run knows, such as a stored draft from an earlier run."""
        known = self._known_secrets()
        return any(secret == text for secret in self._known) or (known is not None and known.search(text) is not None)

    def unknown_placeholders(self, text: str) -> list[str]:
        """The placeholders in ``text`` that this run did not issue, such as one that a model made up."""
        issued = set(self._placeholders.values())
        return [match.group(0) for match in _PLACEHOLDER_VARIANT.finditer(text) if match.group(0) not in issued]

    def _placeholder_for(self, secret: str, *, known: bool = True) -> str:
        if secret not in self._placeholders:
            self._placeholders[secret] = f"__masked_secret_{len(self._placeholders) + 1}__"
        if known:
            self._known.add(secret)
        return self._placeholders[secret]

    def _mask_value(self, value: str, every_literal: bool = False) -> str:
        # An empty value or a bare wildcard holds no secret, and its placeholder would hide what the query tests.
        if every_literal and value.strip("% "):
            return self._placeholder_for(value, known=False)
        if value in self._known:
            return self._placeholders[value]
        core = value.strip("%")
        if _looks_random(core):
            return value.replace(core, self._placeholder_for(core), 1)
        return self._mask_spans(value)

    def _known_secrets(self) -> re.Pattern[str] | None:
        # The first pass finds new secrets all the time, and the second pass masks with all of them. So the first pass
        # does not build the pattern, and a later call builds it again only after a new secret.
        if self._collecting:
            return None
        if self._known_in_pattern != len(self._known):
            self._known_in_pattern = len(self._known)
            secrets = sorted(
                (secret for secret in self._known if len(secret) >= _KNOWN_SECRET_MIN_CHARS), key=len, reverse=True
            )
            alternatives = "|".join(map(re.escape, secrets))
            self._known_pattern = (
                re.compile(rf"(?<![A-Za-z0-9_])(?:{alternatives})(?![A-Za-z0-9_])") if secrets else None
            )
        return self._known_pattern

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

    def _mask_between(self, text: str, every_literal: bool) -> str:
        """Mask the text between two literals: comments, quoted identifiers, numbers and keywords."""
        if not every_literal:
            return self._mask_spans(text)
        text = self._mask_spans(_without_comments(text))
        # A bare placeholder parses wherever a number does, such as after LIMIT or INTERVAL, and a quoted one does not.
        return _NUMBER.sub(lambda match: self._placeholder_for(match.group(0), known=False), text)

    def _mask_literal(self, literal: str, every_literal: bool = False) -> str:
        try:
            constant = parse_expr(literal)
        except BaseHogQLError:
            constant = None
        if not isinstance(constant, ast.Constant) or not isinstance(constant.value, str):
            if every_literal:
                return escape_hogql_string(self._placeholder_for(literal, known=False))
            return self._mask_spans(literal)
        masked = self._mask_value(constant.value, every_literal)
        return literal if masked == constant.value else escape_hogql_string(masked)

    def _mask_template_text(self, value: str, text: str, mask_all: bool) -> str:
        """The text of a template string with its secrets masked. A placeholder needs no escape inside the quotes."""
        if value in self._known:
            return self._placeholders[value]
        if mask_all and value.strip("% "):
            return self._placeholder_for(value, known=False)
        return self._mask_spans(text)

    def _mask_query(self, sql: str, node: ast.SelectQuery | ast.SelectSetQuery, fields: _AllFieldNames) -> str:
        constants = _StringConstants(sql)
        constants.visit(node)
        values = [constant.value for constant in constants.constants]
        every_literal = _names_a_secret(
            fields.names | _pair_keys([sql, *values]) | _json_keys(values) | _json_path_names(values)
        )
        pieces: list[str] = []
        cursor = 0
        for constant in sorted(constants.constants, key=lambda constant: constant.start or 0):
            start, end = constant.start or 0, constant.end or 0
            if start < cursor:
                continue
            # Comments and quoted identifiers sit between the literals, and they can hold a secret too.
            pieces.append(self._mask_between(sql[cursor:start], every_literal))
            # A property key names the field, so it stays, and the draft can still read the field.
            mask_all = every_literal and id(constant) not in fields.keys
            if id(constant) in constants.template_texts:
                pieces.append(self._mask_template_text(constant.value, sql[start:end], mask_all))
            else:
                masked = self._mask_value(constant.value, mask_all)
                pieces.append(sql[start:end] if masked == constant.value else escape_hogql_string(masked))
            cursor = end
        pieces.append(self._mask_between(sql[cursor:], every_literal))
        return "".join(pieces)


def holds_placeholder(text: str) -> bool:
    return _PLACEHOLDER.search(text) is not None
