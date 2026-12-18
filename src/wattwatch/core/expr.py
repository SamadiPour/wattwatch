"""A small, safe expression language for alert rules (no eval). From packwatch (SamadiPour/packwatch, MIT).

    battery_soc < 30 and grid_voltage < 90
    inverter_temperature > 70 or ambient_temperature > 45
    inverter_state == "battery_mode" and battery_power > 3000
    faults                      # true while any fault is active
    (load_power - output_power) > 200

Names are reading keys (see docs/api.md); a missing value makes the whole comparison false.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

TOKEN = re.compile(r"""
    \s*(?:
      (?P<num>\d+(?:\.\d+)?)
    | (?P<str>"[^"]*"|'[^']*')
    | (?P<op><=|>=|==|!=|<|>|\+|-|\*|/|\(|\))
    | (?P<name>[A-Za-z_][A-Za-z0-9_]*(?:\[\d+\])?)
    )""", re.VERBOSE)

KEYWORDS = {"and", "or", "not", "true", "false"}


class ExprError(ValueError):
    pass


class _Missing:
    """A value that is not reported: every comparison with it is false."""

    def __bool__(self) -> bool:
        return False


MISSING = _Missing()


def tokenize(text: str) -> list[tuple[str, str]]:
    pos, out = 0, []
    text = text.strip()
    while pos < len(text):
        m = TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ExprError(f"unexpected text at {pos}: {text[pos:pos + 10]!r}")
        kind = m.lastgroup or ""
        value = m.group(kind)
        if kind == "name" and value in KEYWORDS:
            kind = "kw"
        out.append((kind, value))
        pos = m.end()
    return out


Node = Callable[[Callable[[str], Any]], Any]


class Parser:
    def __init__(self, text: str) -> None:
        self.toks = tokenize(text)
        self.i = 0
        self.names: set[str] = set()

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        t = self.peek()
        if t is None or (value is not None and t[1] != value):
            raise ExprError(f"expected {value or 'more'}")
        self.i += 1
        return t

    def parse(self) -> Node:
        node = self.or_()
        if self.peek() is not None:
            raise ExprError(f"unexpected {self.peek()[1]!r}")  # type: ignore[index]
        return node

    def or_(self) -> Node:
        left = self.and_()
        while (t := self.peek()) and t == ("kw", "or"):
            self.take()
            right = self.and_()
            left = (lambda a, b: lambda g: bool(a(g)) or bool(b(g)))(left, right)
        return left

    def and_(self) -> Node:
        left = self.not_()
        while (t := self.peek()) and t == ("kw", "and"):
            self.take()
            right = self.not_()
            left = (lambda a, b: lambda g: bool(a(g)) and bool(b(g)))(left, right)
        return left

    def not_(self) -> Node:
        if self.peek() == ("kw", "not"):
            self.take()
            inner = self.not_()
            return lambda g: (lambda v: False if v is MISSING else not v)(inner(g))
        return self.cmp()

    def cmp(self) -> Node:
        left = self.sum_()
        t = self.peek()
        if t and t[0] == "op" and t[1] in ("<", "<=", ">", ">=", "==", "!="):
            op = self.take()[1]
            right = self.sum_()
            ops: dict[str, Callable[[Any, Any], bool]] = {
                "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
                ">=": lambda a, b: a >= b, "==": lambda a, b: a == b, "!=": lambda a, b: a != b}
            f = ops[op]

            def compare(g: Callable[[str], Any], left: Node = left, right: Node = right) -> bool:
                a, b = left(g), right(g)
                if a is MISSING or b is MISSING:
                    return False
                try:
                    return f(a, b)
                except TypeError:
                    return False

            return compare
        return left

    def sum_(self) -> Node:
        left = self.prod()
        while (t := self.peek()) and t[0] == "op" and t[1] in ("+", "-"):
            op = self.take()[1]
            right = self.prod()
            left = _arith(left, right, op)
        return left

    def prod(self) -> Node:
        left = self.atom()
        while (t := self.peek()) and t[0] == "op" and t[1] in ("*", "/"):
            op = self.take()[1]
            right = self.atom()
            left = _arith(left, right, op)
        return left

    def atom(self) -> Node:
        t = self.take()
        kind, v = t
        if kind == "num":
            n = float(v)
            return lambda g: n
        if kind == "str":
            s = v[1:-1]
            return lambda g: s
        if kind == "kw" and v in ("true", "false"):
            b = v == "true"
            return lambda g: b
        if kind == "op" and v == "(":
            node = self.or_()
            self.take(")")
            return node
        if kind == "op" and v == "-":
            inner = self.atom()
            return lambda g: (lambda x: MISSING if x is MISSING else -x)(inner(g))
        if kind == "name":
            self.names.add(v)
            return lambda g: g(v)
        raise ExprError(f"unexpected {v!r}")


def _arith(a: Node, b: Node, op: str) -> Node:
    def f(g: Callable[[str], Any]) -> Any:
        x, y = a(g), b(g)
        if x is MISSING or y is MISSING:
            return MISSING
        try:
            return {"+": x + y, "-": x - y, "*": x * y}[op] if op != "/" else (x / y if y else MISSING)
        except TypeError:
            return MISSING
    return f


class Expression:
    def __init__(self, text: str) -> None:
        self.text = text
        p = Parser(text)
        self._node = p.parse()
        self.names = p.names

    def evaluate(self, get: Callable[[str], Any]) -> bool:
        def lookup(name: str) -> Any:
            v = get(name.replace("[", "").replace("]", ""))
            if v is None:
                return MISSING
            if isinstance(v, bool):
                return v
            if isinstance(v, list | tuple | dict | set):
                return len(v) > 0
            return v

        return bool(self._node(lookup))
