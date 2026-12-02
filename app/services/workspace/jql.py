"""
app/services/workspace/jql.py — tokenizer + recursive-descent parser for the workspace query language.

Example:
    assignee = me AND priority >= High AND status != Done
      AND labels in (api, ui) AND text ~ "login" ORDER BY due ASC

Grammar (keywords are case-insensitive):
    query     := [or_expr] [ORDER BY order_item ("," order_item)*] EOF
    or_expr   := and_expr (OR and_expr)*
    and_expr  := not_expr (AND not_expr)*
    not_expr  := NOT not_expr | primary
    primary   := "(" or_expr ")" | clause
    clause    := field op value
               | field [NOT] IN "(" value ("," value)* ")"
               | field IS [NOT] (EMPTY | NULL)
    value     := STRING | NUMBER | RELDATE | WORD | WORD "(" ")" | EMPTY | NULL
    order_item:= field [ASC | DESC]

This module is pure: it never touches the database. Fields and operators are checked
against a whitelist here (so errors carry a position); `jql_compile` turns the AST into
SQLAlchemy expressions with bound parameters only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Union

MAX_QUERY_LENGTH = 2000
MAX_TOKENS = 400
MAX_DEPTH = 24
MAX_IN_VALUES = 100
MAX_CLAUSES = 60
MAX_VALUE_LENGTH = 200

KEYWORDS = {"AND", "OR", "NOT", "IN", "IS", "EMPTY", "NULL", "ORDER", "BY", "ASC", "DESC"}
FUNCTIONS = {"me", "currentuser", "now", "today", "startofday", "endofday", "startofweek", "endofweek", "opensprints"}


class QueryError(ValueError):
    """A user-facing query error with the 0-based character position it refers to."""

    def __init__(self, message: str, position: int = 0):
        super().__init__(message)
        self.message = message
        self.position = max(0, int(position))

    def __str__(self) -> str:
        return f"{self.message} (at position {self.position})"

    def to_dict(self) -> dict:
        return {"message": self.message, "position": self.position}


# ── Field whitelist ────────────────────────────────────────────────────────────

EQ = ("=", "!=")
CMP = ("=", "!=", ">", ">=", "<", "<=")
SET = ("in", "not in")
EMPTY_OPS = ("is empty", "is not empty")
TEXT_OPS = ("~", "!~")


@dataclass(frozen=True)
class FieldSpec:
    name: str
    kind: str
    ops: tuple
    sortable: bool = False


FIELDS: dict[str, FieldSpec] = {s.name: s for s in (
    FieldSpec("project", "project", EQ + SET),
    FieldSpec("key", "key", EQ + SET, sortable=True),
    FieldSpec("type", "type", EQ + SET, sortable=True),
    FieldSpec("status", "status", EQ + SET, sortable=True),
    FieldSpec("category", "category", EQ + SET),
    FieldSpec("priority", "priority", CMP + SET, sortable=True),
    FieldSpec("assignee", "user", EQ + SET + EMPTY_OPS, sortable=True),
    FieldSpec("reporter", "user", EQ + SET + EMPTY_OPS),
    FieldSpec("watcher", "watcher", EQ + SET),
    FieldSpec("labels", "labels", EQ + SET + EMPTY_OPS),
    FieldSpec("components", "labels", EQ + SET + EMPTY_OPS),
    FieldSpec("text", "text", TEXT_OPS),
    FieldSpec("summary", "text", TEXT_OPS + EMPTY_OPS, sortable=True),
    FieldSpec("description", "text", TEXT_OPS + EMPTY_OPS),
    FieldSpec("due", "date", CMP + EMPTY_OPS, sortable=True),
    FieldSpec("start", "date", CMP + EMPTY_OPS, sortable=True),
    FieldSpec("created", "date", CMP, sortable=True),
    FieldSpec("updated", "date", CMP, sortable=True),
    FieldSpec("resolved", "date", CMP + EMPTY_OPS, sortable=True),
    FieldSpec("points", "number", CMP + SET + EMPTY_OPS, sortable=True),
    FieldSpec("carryforward", "number", CMP + SET, sortable=True),
    FieldSpec("sprint", "sprint", EQ + SET + EMPTY_OPS),
    FieldSpec("parent", "parent", EQ + SET + EMPTY_OPS),
    FieldSpec("department", "department", EQ + SET),
    FieldSpec("rank", "number", (), sortable=True),
)}

ALIASES = {
    "issuetype": "type", "statuscategory": "category", "label": "labels", "component": "components",
    "title": "summary", "duedate": "due", "deadline": "due", "startdate": "start", "createddate": "created",
    "updateddate": "updated", "resolution": "resolved", "resolutiondate": "resolved", "storypoints": "points",
    "story_points": "points", "issuekey": "key", "epic": "parent", "creator": "reporter", "watchers": "watcher",
    "carry_forward": "carryforward", "carry_forward_count": "carryforward", "dept": "department",
}


def resolve_field(raw: str, position: int) -> FieldSpec:
    name = raw.lower()
    name = ALIASES.get(name, name)
    spec = FIELDS.get(name)
    if spec is None:
        raise QueryError(f"Unknown field '{raw[:40]}'. Known fields: {', '.join(sorted(FIELDS))}.", position)
    return spec


# ── Tokens ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Token:
    kind: str      # STRING | NUMBER | RELDATE | WORD | KEYWORD | OP | LPAREN | RPAREN | COMMA | EOF
    value: str
    pos: int


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2})?(?![A-Za-z0-9_])")
_RELDATE_RE = re.compile(r"[+-]?\d{1,5}[mhdw](?![A-Za-z0-9_])")
_NUMBER_RE = re.compile(r"-?\d{1,9}(?:\.\d{1,6})?(?![A-Za-z_])")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-@]*")
_OPS = ("!=", ">=", "<=", "!~", "=", ">", "<", "~")
_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}


def tokenize(src: str) -> list[Token]:
    """Split a query into tokens; raises QueryError with the offending position."""
    if src is None:
        src = ""
    if len(src) > MAX_QUERY_LENGTH:
        raise QueryError(f"Query is too long (max {MAX_QUERY_LENGTH} characters).", MAX_QUERY_LENGTH)
    out: list[Token] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
            continue
        if len(out) >= MAX_TOKENS:
            raise QueryError(f"Query has too many terms (max {MAX_TOKENS}).", i)
        if c in "\"'":
            j, buf = i + 1, []
            while j < n and src[j] != c:
                if src[j] == "\\":
                    if j + 1 >= n:
                        break
                    nxt = src[j + 1]
                    if nxt not in _ESCAPES:
                        raise QueryError(f"Unknown escape sequence '\\{nxt}' in string.", j)
                    buf.append(_ESCAPES[nxt])
                    j += 2
                    continue
                buf.append(src[j])
                j += 1
            if j >= n:
                raise QueryError("Unterminated string literal.", i)
            value = "".join(buf)
            if len(value) > MAX_VALUE_LENGTH:
                raise QueryError(f"String literal is too long (max {MAX_VALUE_LENGTH} characters).", i)
            out.append(Token("STRING", value, i))
            i = j + 1
            continue
        if c == "(":
            out.append(Token("LPAREN", c, i))
            i += 1
            continue
        if c == ")":
            out.append(Token("RPAREN", c, i))
            i += 1
            continue
        if c == ",":
            out.append(Token("COMMA", c, i))
            i += 1
            continue
        op = next((o for o in _OPS if src.startswith(o, i)), None)
        if op:
            out.append(Token("OP", op, i))
            i += len(op)
            continue
        m = _DATE_RE.match(src, i)
        if m:
            out.append(Token("STRING", m.group(0), i))  # bare ISO date → treated like a quoted string
            i = m.end()
            continue
        m = _RELDATE_RE.match(src, i)
        if m:
            out.append(Token("RELDATE", m.group(0), i))
            i = m.end()
            continue
        m = _NUMBER_RE.match(src, i)
        if m:
            out.append(Token("NUMBER", m.group(0), i))
            i = m.end()
            continue
        m = _WORD_RE.match(src, i)
        if m:
            word = m.group(0)
            if len(word) > MAX_VALUE_LENGTH:
                raise QueryError("Word is too long.", i)
            kind = "KEYWORD" if word.upper() in KEYWORDS else "WORD"
            out.append(Token(kind, word.upper() if kind == "KEYWORD" else word, i))
            i = m.end()
            continue
        if c in "&|":
            raise QueryError(f"Unexpected '{c}'. Use AND / OR.", i)
        if c == ";":
            raise QueryError("Unexpected ';'. A query is a single expression.", i)
        raise QueryError(f"Unexpected character '{c}'.", i)
    out.append(Token("EOF", "", n))
    return out


# ── AST ────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Value:
    kind: str          # string | number | reldate | word | func | empty
    raw: str
    pos: int


@dataclass(frozen=True)
class Clause:
    field: str
    op: str            # = != > >= < <= ~ !~ | in | not in | is empty | is not empty
    values: tuple
    pos: int


@dataclass(frozen=True)
class BoolOp:
    op: str            # and | or
    items: tuple


@dataclass(frozen=True)
class Not:
    item: Node


Node = Union[Clause, BoolOp, Not]


@dataclass(frozen=True)
class OrderItem:
    field: str
    descending: bool
    pos: int


@dataclass(frozen=True)
class Query:
    where: Node | None
    order_by: tuple = field(default_factory=tuple)


# ── Parser ─────────────────────────────────────────────────────────────────────

class _Parser:
    def __init__(self, tokens: list[Token]):
        self.t = tokens
        self.p = 0
        self.depth = 0
        self.clauses = 0

    def peek(self, k: int = 0) -> Token:
        return self.t[min(self.p + k, len(self.t) - 1)]

    def next(self) -> Token:
        tok = self.peek()
        self.p += 1
        return tok

    def is_kw(self, word: str, k: int = 0) -> bool:
        tok = self.peek(k)
        return tok.kind == "KEYWORD" and tok.value == word

    def expect_kw(self, word: str) -> Token:
        tok = self.next()
        if tok.kind != "KEYWORD" or tok.value != word:
            raise QueryError(f"Expected {word} but found {_describe(tok)}.", tok.pos)
        return tok

    def parse(self) -> Query:
        where = None
        if not self.is_kw("ORDER") and self.peek().kind != "EOF":
            where = self.or_expr()
        order: list[OrderItem] = []
        if self.is_kw("ORDER"):
            self.next()
            self.expect_kw("BY")
            order.append(self.order_item())
            while self.peek().kind == "COMMA":
                self.next()
                order.append(self.order_item())
        tok = self.peek()
        if tok.kind != "EOF":
            hint = " Did you forget AND / OR?" if tok.kind in ("WORD", "LPAREN") else ""
            raise QueryError(f"Unexpected {_describe(tok)}.{hint}", tok.pos)
        return Query(where=where, order_by=tuple(order))

    def order_item(self) -> OrderItem:
        tok = self.next()
        if tok.kind != "WORD":
            raise QueryError(f"Expected a field to sort by but found {_describe(tok)}.", tok.pos)
        spec = resolve_field(tok.value, tok.pos)
        if not spec.sortable:
            raise QueryError(f"Cannot ORDER BY '{tok.value}'.", tok.pos)
        desc = False
        if self.is_kw("ASC") or self.is_kw("DESC"):
            desc = self.next().value == "DESC"
        return OrderItem(spec.name, desc, tok.pos)

    def _enter(self, pos: int) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise QueryError(f"Query is nested too deeply (max {MAX_DEPTH}).", pos)

    def or_expr(self) -> Node:
        items = [self.and_expr()]
        while self.is_kw("OR"):
            self.next()
            items.append(self.and_expr())
        return items[0] if len(items) == 1 else BoolOp("or", tuple(items))

    def and_expr(self) -> Node:
        items = [self.not_expr()]
        while self.is_kw("AND"):
            self.next()
            items.append(self.not_expr())
        return items[0] if len(items) == 1 else BoolOp("and", tuple(items))

    def not_expr(self) -> Node:
        if self.is_kw("NOT"):
            tok = self.next()
            self._enter(tok.pos)
            inner = self.not_expr()
            self.depth -= 1
            return Not(inner)
        return self.primary()

    def primary(self) -> Node:
        tok = self.peek()
        if tok.kind == "LPAREN":
            self.next()
            self._enter(tok.pos)
            node = self.or_expr()
            self.depth -= 1
            close = self.next()
            if close.kind != "RPAREN":
                raise QueryError(f"Expected ')' to close the '(' at position {tok.pos} but found {_describe(close)}.",
                                 close.pos)
            return node
        return self.clause()

    def clause(self) -> Clause:
        tok = self.next()
        if tok.kind != "WORD":
            raise QueryError(f"Expected a field name but found {_describe(tok)}.", tok.pos)
        spec = resolve_field(tok.value, tok.pos)
        self.clauses += 1
        if self.clauses > MAX_CLAUSES:
            raise QueryError(f"Too many conditions (max {MAX_CLAUSES}).", tok.pos)
        op_tok = self.peek()
        if self.is_kw("IS"):
            self.next()
            negate = False
            if self.is_kw("NOT"):
                self.next()
                negate = True
            val = self.next()
            if val.kind != "KEYWORD" or val.value not in ("EMPTY", "NULL"):
                raise QueryError(f"Expected EMPTY after IS but found {_describe(val)}.", val.pos)
            op = "is not empty" if negate else "is empty"
            return self._check(spec, op, (), tok.pos, op_tok.pos)
        if self.is_kw("NOT") and self.is_kw("IN", 1):
            self.next()
            self.next()
            return self._check(spec, "not in", self.value_list(), tok.pos, op_tok.pos)
        if self.is_kw("IN"):
            self.next()
            return self._check(spec, "in", self.value_list(), tok.pos, op_tok.pos)
        if op_tok.kind != "OP":
            raise QueryError(f"Expected an operator after '{tok.value}' but found {_describe(op_tok)}.", op_tok.pos)
        self.next()
        value = self.value()
        op = op_tok.value
        if value.kind == "empty":
            if op not in EQ:
                raise QueryError("EMPTY can only be compared with = or !=.", value.pos)
            return self._check(spec, "is empty" if op == "=" else "is not empty", (), tok.pos, op_tok.pos)
        return self._check(spec, op, (value,), tok.pos, op_tok.pos)

    @staticmethod
    def _check(spec: FieldSpec, op: str, values: tuple, pos: int, op_pos: int) -> Clause:
        if op not in spec.ops:
            allowed = ", ".join(o.upper() if o[0].isalpha() else o for o in spec.ops) or "none"
            raise QueryError(f"Operator '{op.upper() if op[0].isalpha() else op}' is not supported for "
                             f"'{spec.name}'. Allowed: {allowed}.", op_pos)
        return Clause(spec.name, op, values, pos)

    def value_list(self) -> tuple:
        open_tok = self.next()
        if open_tok.kind != "LPAREN":
            raise QueryError(f"Expected '(' after IN but found {_describe(open_tok)}.", open_tok.pos)
        values = [self.value()]
        while self.peek().kind == "COMMA":
            self.next()
            values.append(self.value())
            if len(values) > MAX_IN_VALUES:
                raise QueryError(f"Too many values in list (max {MAX_IN_VALUES}).", self.peek().pos)
        close = self.next()
        if close.kind != "RPAREN":
            raise QueryError(f"Expected ',' or ')' but found {_describe(close)}.", close.pos)
        if any(v.kind == "empty" for v in values):
            raise QueryError("EMPTY is not allowed inside a list; use IS EMPTY.", open_tok.pos)
        return tuple(values)

    def value(self) -> Value:
        tok = self.next()
        if tok.kind == "STRING":
            return Value("string", tok.value, tok.pos)
        if tok.kind == "NUMBER":
            return Value("number", tok.value, tok.pos)
        if tok.kind == "RELDATE":
            return Value("reldate", tok.value, tok.pos)
        if tok.kind == "KEYWORD" and tok.value in ("EMPTY", "NULL"):
            return Value("empty", tok.value, tok.pos)
        if tok.kind == "WORD":
            if self.peek().kind == "LPAREN":
                name = tok.value.lower()
                if name not in FUNCTIONS:
                    raise QueryError(f"Unknown function '{tok.value}()'.", tok.pos)
                self.next()
                close = self.next()
                if close.kind != "RPAREN":
                    raise QueryError("Functions take no arguments; expected ')'.", close.pos)
                return Value("func", name, tok.pos)
            return Value("word", tok.value, tok.pos)
        raise QueryError(f"Expected a value but found {_describe(tok)}.", tok.pos)


def _describe(tok: Token) -> str:
    if tok.kind == "EOF":
        return "end of query"
    if tok.kind == "STRING":
        return f"string \"{tok.value[:20]}\""
    return f"'{tok.value[:20]}'"


def parse(src: str) -> Query:
    """Parse a query string into an AST (raises QueryError with a position)."""
    return _Parser(tokenize(src)).parse()
