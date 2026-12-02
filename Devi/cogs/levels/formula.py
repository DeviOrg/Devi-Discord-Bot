"""Safe evaluator for the per-guild level formula.

The formula returns the XP required to advance from level N to level N + 1,
where N is the member's current level. It is parsed into an AST and walked by
a whitelist-based evaluator: no eval(), no attribute access, no names except
N and a few math functions.

A valid formula is evaluated once for every level (0..MAX_LEVEL) when it is
compiled, and the results are stored as XP thresholds. Looking up a level
afterwards is a binary search, so it is cheap even for every message.
"""
from __future__ import annotations

import ast
import math
import operator
from bisect import bisect_right
from dataclasses import dataclass
from itertools import accumulate

MAX_LEVEL = 1000            # levels above this are not reachable
MAX_FORMULA_LENGTH = 100
MAX_AST_NODES = 60
DEFAULT_FORMULA = "100 + 45 * N + 7 * N ** 2"


class FormulaError(ValueError):
    """Invalid formula. `code` is the i18n key suffix of the error message."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _pow(a: float, b: float) -> float:
    # math.pow works on floats only: huge exponents raise OverflowError
    # instead of building gigantic integers (protects against 9**9**9)
    return math.pow(a, b)


_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: _pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCTIONS = {
    "sqrt": math.sqrt,
    "log": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "floor": math.floor,
    "ceil": math.ceil,
    "round": round,
    "abs": abs,
    "min": min,
    "max": max,
}
# (min, max) number of arguments of every function, and how to show its usage in errors
_ARGUMENT_COUNTS = {
    "sqrt": (1, 1), "log": (1, 2), "log2": (1, 1), "log10": (1, 1),
    "floor": (1, 1), "ceil": (1, 1), "round": (1, 2), "abs": (1, 1),
    "min": (2, 3), "max": (2, 3),
}
_USAGE = {
    "sqrt": "sqrt(x)", "log": "log(x) | log(x, base)", "log2": "log2(x)", "log10": "log10(x)",
    "floor": "floor(x)", "ceil": "ceil(x)", "round": "round(x) | round(x, digits)", "abs": "abs(x)",
    "min": "min(a, b) | min(a, b, c)", "max": "max(a, b) | max(a, b, c)",
}


def _eval(node: ast.AST, n: float) -> float:
    """Evaluate one AST node. Any node outside the whitelist is rejected."""
    if isinstance(node, ast.Expression):
        return _eval(node.body, n)
    if isinstance(node, ast.Constant):
        if type(node.value) in (int, float):  # excludes bool, str, None...
            return float(node.value)
        raise FormulaError("forbidden", type(node.value).__name__)
    if isinstance(node, ast.Name):
        if node.id in ("N", "n"):
            return n
        raise FormulaError("unknown_name", node.id)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval(node.operand, n))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        return _BINARY[type(node.op)](_eval(node.left, n), _eval(node.right, n))
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise FormulaError("forbidden", "call")
        if node.keywords:
            raise FormulaError("forbidden", "keyword arguments")

        name = node.func.id
        if name not in _FUNCTIONS:
            raise FormulaError("unknown_function", name)

        low, high = _ARGUMENT_COUNTS[name]
        if not low <= len(node.args) <= high:
            raise FormulaError("bad_arguments", _USAGE[name])

        args = [_eval(arg, n) for arg in node.args]
        return float(_FUNCTIONS[name](*args))
    raise FormulaError("forbidden", type(node).__name__)


@dataclass(frozen=True)
class LevelProgress:
    level: int
    xp_in_level: int   # XP collected inside the current level
    xp_needed: int     # XP needed to finish the current level (0 at max level)
    maxed: bool


class Formula:
    """A validated formula with precomputed XP thresholds."""

    __slots__ = ("expression", "steps", "thresholds")

    def __init__(self, expression: str, steps: list[int]) -> None:
        self.expression = expression
        # steps[n]: XP needed to go from level n to n + 1
        self.steps = tuple(steps)
        # thresholds[n]: total XP needed to reach level n (thresholds[0] == 0)
        self.thresholds = (0, *accumulate(steps))

    def step(self, n: int) -> int:
        """XP needed to go from level n to level n + 1 (always >= 1)."""
        return self.steps[min(max(n, 0), MAX_LEVEL)]

    def progress(self, total_xp: int) -> LevelProgress:
        """Convert total XP into level and progress."""
        total_xp = max(0, total_xp)
        level = min(bisect_right(self.thresholds, total_xp) - 1, MAX_LEVEL)
        if level >= MAX_LEVEL:
            return LevelProgress(MAX_LEVEL, 0, 0, True)
        return LevelProgress(level, total_xp - self.thresholds[level], self.steps[level], False)

    def level(self, total_xp: int) -> int:
        return self.progress(total_xp).level


def compile_formula(expression: str) -> Formula:
    """Parse and validate `expression`; raise FormulaError if it is unusable.

    The formula is evaluated for every N in 0..MAX_LEVEL - 1 and must always
    give a finite number >= 1, so level lookups can never stall or overflow.
    """
    expression = expression.strip()
    if not expression:
        raise FormulaError("syntax")
    if len(expression) > MAX_FORMULA_LENGTH:
        raise FormulaError("too_long", str(MAX_FORMULA_LENGTH))
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        raise FormulaError("syntax") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES:
        raise FormulaError("too_complex")

    steps: list[int] = []
    for n in range(MAX_LEVEL):
        try:
            value = _eval(tree, float(n))
        except FormulaError:
            raise
        except (ArithmeticError, ValueError, TypeError, RecursionError):
            raise FormulaError("math", f"N = {n}") from None
        if not math.isfinite(value) or value < 1:
            raise FormulaError("range", f"N = {n}")
        steps.append(int(value))
    return Formula(expression, steps)
