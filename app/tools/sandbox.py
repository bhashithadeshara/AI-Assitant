"""Restricted Python execution.

LLM-generated code is used in two places: the research agent's *search
plans* (RLM) and the *Python analysis tool*. Both go through the same AST
allow-list before anything runs:

  * no imports, function/class definitions, `while`, `with`, `try`, `global`,
    `del`, `lambda` bodies with side effects, or star-args;
  * no dunder / private attribute access (blocks `().__class__.__mro__` escapes);
  * calls only to allow-listed builtins, injected API functions, or methods
    of plain data values (str/list/dict);
  * `range()` capped to keep loops bounded.

Then:
  * plans run in-process (they need to call back into async agent functions)
    in a worker thread with a timeout;
  * analysis code runs in a *separate Python process* (`python -I`) with a hard
    timeout - stronger isolation for the tool exposed to users.

For production we would add OS-level isolation (container / gVisor / seccomp);
the AST layer is the policy, the process boundary is the containment.
"""
from __future__ import annotations

import ast
import asyncio
import json
import statistics
import sys
from collections import Counter
from typing import Any

from app.errors import GuardrailViolation, ToolError, ToolTimeoutError

_ALLOWED_NODES = (
    ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.List, ast.Tuple, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp,
    ast.comprehension, ast.Call, ast.keyword, ast.Attribute, ast.Subscript, ast.Slice, ast.BinOp, ast.UnaryOp,
    ast.BoolOp, ast.Compare, ast.IfExp, ast.If, ast.For, ast.Pass, ast.Break, ast.Continue, ast.JoinedStr,
    ast.FormattedValue, ast.Lambda, ast.arguments, ast.arg,
    ast.operator, ast.unaryop, ast.boolop, ast.cmpop, ast.expr_context,
)

MAX_RANGE = 10_000


def _safe_range(*args):
    r = range(*args)
    if len(r) > MAX_RANGE:
        raise GuardrailViolation(f"range() larger than {MAX_RANGE} is not allowed")
    return r


SAFE_BUILTINS: dict[str, Any] = {
    "len": len, "sum": sum, "min": min, "max": max, "sorted": sorted, "reversed": reversed, "set": set,
    "list": list, "dict": dict, "tuple": tuple, "enumerate": enumerate, "zip": zip, "round": round, "abs": abs,
    "any": any, "all": all, "str": str, "int": int, "float": float, "bool": bool, "range": _safe_range,
    "Counter": Counter, "mean": statistics.mean, "median": statistics.median, "isinstance": isinstance,
    "True": True, "False": False, "None": None,
}


def validate_code(code: str, allowed_functions: set[str], *, max_chars: int = 4000) -> ast.Module:
    if len(code) > max_chars:
        raise GuardrailViolation(f"Code longer than {max_chars} characters.")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise GuardrailViolation(f"Syntax error in generated code: {exc.msg} (line {exc.lineno})") from exc

    callable_names = set(SAFE_BUILTINS) | allowed_functions
    assigned: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise GuardrailViolation(f"Disallowed construct: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise GuardrailViolation(f"Access to private attribute '{node.attr}' is not allowed")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise GuardrailViolation(f"Access to '{node.id}' is not allowed")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            assigned.add(node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in callable_names and node.func.id not in assigned:
                raise GuardrailViolation(f"Call to '{node.func.id}' is not allowed")
    return tree


def run_plan_sync(code: str, api: dict[str, Any]) -> dict[str, Any]:
    """Execute a validated plan in-process with only `api` + safe builtins visible. Returns the namespace."""
    tree = validate_code(code, set(api))
    namespace: dict[str, Any] = dict(api)
    exec(compile(tree, "<plan>", "exec"), {"__builtins__": SAFE_BUILTINS}, namespace)  # noqa: S102 - validated above
    return namespace


# --- out-of-process execution for the analysis tool ---------------------------

_RUNNER = r"""
import json, sys, statistics
from collections import Counter
payload = json.loads(sys.stdin.read())
def _range(*a):
    r = range(*a)
    if len(r) > 10000: raise ValueError("range too large")
    return r
B = {"len": len, "sum": sum, "min": min, "max": max, "sorted": sorted, "reversed": reversed, "set": set,
     "list": list, "dict": dict, "tuple": tuple, "enumerate": enumerate, "zip": zip, "round": round, "abs": abs,
     "any": any, "all": all, "str": str, "int": int, "float": float, "bool": bool, "range": _range,
     "Counter": Counter, "mean": statistics.mean, "median": statistics.median, "isinstance": isinstance}
ns = {"records": payload["records"]}
exec(payload["code"], {"__builtins__": B}, ns)
result = ns.get("result")
print(json.dumps({"result": result}, default=str))
"""


async def run_analysis_subprocess(code: str, records: list[dict], timeout_s: float) -> Any:
    validate_code(code, {"records"})
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _RUNNER,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(json.dumps({"code": code, "records": records}, default=str).encode()), timeout=timeout_s
        )
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise ToolTimeoutError(f"Analysis exceeded {timeout_s:.0f}s and was terminated.") from exc
    if proc.returncode != 0:
        last_line = stderr.decode(errors="replace").strip().splitlines()[-1:] or ["unknown error"]
        raise ToolError(f"Analysis code failed: {last_line[0]}")
    return json.loads(stdout.decode())["result"]
