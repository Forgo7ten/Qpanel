"""Safe AST compiler & vectorized evaluator for standard Tongdaxin / Tonghuashun MyLang formulas."""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Any

import numpy as np
from lark import Lark, Token, Tree
from lark.exceptions import LarkError

from qpanel.core.clock import FLOAT_EPSILON, finite_or_none
from qpanel.ports.formula_operator import EvalContext, FloatArray

from .operators import OperatorRegistry, create_default_operator_registry

MYLANG_GRAMMAR = r"""
start: _SEMI? stmt (_SEMI stmt)* _SEMI?

stmt: IDENT ":=" expr style_tail?   -> assign_hidden
    | IDENT ":" expr style_tail?    -> assign_output
    | expr style_tail?              -> anon_output

style_tail: ("," IDENT)+

?expr: or_expr

?or_expr: and_expr
        | or_expr OR_OP and_expr    -> bin_or

?and_expr: not_expr
         | and_expr AND_OP not_expr -> bin_and

?not_expr: NOT_OP not_expr          -> unary_not
         | cmp_expr

?cmp_expr: add_expr
         | add_expr CMP_OP add_expr -> bin_cmp

?add_expr: mul_expr
         | add_expr ADD_OP mul_expr -> bin_add

?mul_expr: unary_expr
         | mul_expr MUL_OP unary_expr -> bin_mul

?unary_expr: ADD_OP unary_expr      -> unary_sign
           | atom

?atom: NUMBER                       -> number_lit
     | IDENT "(" [arg_list] ")"     -> func_call
     | IDENT                        -> var_ref
     | "(" expr ")"

arg_list: expr ("," expr)*

OR_OP.2: /(?i:OR)\b|\|\|/
AND_OP.2: /(?i:AND)\b|&&/
NOT_OP.2: /(?i:NOT)\b|!/
CMP_OP: ">=" | "<=" | "<>" | "!=" | "==" | "=" | ">" | "<"
ADD_OP: "+" | "-"
MUL_OP: "*" | "/"

IDENT: /[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*/
NUMBER: /\d+(\.\d+)?/
_SEMI: /;+/

COMMENT_BRACE: /\{[^}]*\}/
COMMENT_LINE: /\/\/[^\n]*/

%import common.WS
%ignore WS
%ignore COMMENT_BRACE
%ignore COMMENT_LINE
"""

BUILTIN_SERIES_VARS = {
    "O": "open",
    "OPEN": "open",
    "H": "high",
    "HIGH": "high",
    "L": "low",
    "LOW": "low",
    "C": "close",
    "CLOSE": "close",
    "V": "volume",
    "VOL": "volume",
    "AMOUNT": "amount",
    "AMO": "amount",
    "AVGP": "avg_price",
    "VWAP": "avg_price",
    "AVG_PRICE": "avg_price",
    "TTM_YIELD": "ttm_yield",
    "DIV_YIELD": "ttm_yield",
}

MAX_AST_NODES = 200
MAX_AST_DEPTH = 16
MAX_OUTPUTS = 5


class FormulaCompileError(ValueError):
    """Raised on syntax errors, cyclic dependencies, unknown functions, or DoS limit violations."""


@dataclass(frozen=True, slots=True)
class CompiledStatement:
    kind: str  # "hidden" | "output" | "anon_output"
    name: str
    expr_tree: Any


@dataclass(frozen=True, slots=True)
class CompiledFormula:
    source: str
    statements: tuple[CompiledStatement, ...]
    output_names: tuple[str, ...]
    required_lookback: int


class FormulaEngine:
    """Zero-eval AST compiler and NumPy vectorized evaluator for Tongdaxin/THS formulas."""

    def __init__(self, registry: OperatorRegistry | None = None) -> None:
        self._registry = registry or create_default_operator_registry()
        self._parser = Lark(MYLANG_GRAMMAR, parser="lalr", maybe_placeholders=True)
        self._compile_memo = functools.lru_cache(maxsize=256)(self._compile_uncached)

    @property
    def registry(self) -> OperatorRegistry:
        return self._registry

    def compile(self, source: str) -> CompiledFormula:
        cleaned = (source or "").strip()
        if not cleaned:
            raise FormulaCompileError("公式内容不能为空")
        if len(cleaned) > 4000:
            raise FormulaCompileError("公式文本长度不能超过 4000 个字符")
        return self._compile_memo(cleaned)

    def _compile_uncached(self, cleaned: str) -> CompiledFormula:
        try:
            tree = self._parser.parse(cleaned)
        except LarkError as exc:
            raise FormulaCompileError(f"公式语法解析错误: {exc}") from exc

        node_count, max_depth = self._measure_tree(tree)
        if node_count > MAX_AST_NODES:
            raise FormulaCompileError(f"公式复杂度超出限制（AST 节点数 {node_count} > {MAX_AST_NODES}）")
        if max_depth > MAX_AST_DEPTH:
            raise FormulaCompileError(f"公式括号/函数嵌套层级过深（{max_depth} > {MAX_AST_DEPTH}）")

        statements: list[CompiledStatement] = []
        defined_vars: dict[str, int] = {}
        const_vars: dict[str, float] = {}
        struct_vars: dict[str, int] = {}
        output_names: list[str] = []
        used_output_upper: set[str] = set()
        anon_idx = 1

        for child in tree.children:
            if not isinstance(child, Tree):
                continue
            if child.data == "assign_hidden":
                raw_name = str(child.children[0])
                expr = child.children[1]
                key = raw_name.upper()
                if key in BUILTIN_SERIES_VARS:
                    raise FormulaCompileError(f"变量名 {raw_name!r} 与系统行情保留字冲突")
                if key in defined_vars or key in used_output_upper:
                    raise FormulaCompileError(f"变量 {raw_name!r} 重复定义")
                self._validate_expr_refs(expr, defined_vars, const_vars)
                defined_vars[key] = self._estimate_expr_lookback(expr, defined_vars, const_vars)
                struct_vars[key] = self._estimate_structural_window(expr, struct_vars, const_vars)
                lit_val = self._extract_const(expr, const_vars)
                if lit_val is not None:
                    const_vars[key] = lit_val
                statements.append(CompiledStatement("hidden", raw_name, expr))
            elif child.data == "assign_output":
                raw_name = str(child.children[0])
                expr = child.children[1]
                key = raw_name.upper()
                if key in BUILTIN_SERIES_VARS:
                    raise FormulaCompileError(f"输出名 {raw_name!r} 与系统行情保留字冲突")
                if key in defined_vars or key in used_output_upper:
                    raise FormulaCompileError(f"输出变量 {raw_name!r} 重复定义")
                self._validate_expr_refs(expr, defined_vars, const_vars)
                defined_vars[key] = self._estimate_expr_lookback(expr, defined_vars, const_vars)
                struct_vars[key] = self._estimate_structural_window(expr, struct_vars, const_vars)
                lit_val = self._extract_const(expr, const_vars)
                if lit_val is not None:
                    const_vars[key] = lit_val
                output_names.append(raw_name)
                used_output_upper.add(key)
                statements.append(CompiledStatement("output", raw_name, expr))
            elif child.data == "anon_output":
                expr = child.children[0]
                self._validate_expr_refs(expr, defined_vars, const_vars)
                while True:
                    candidate = f"OUT{anon_idx}" if anon_idx > 1 else "VALUE"
                    anon_idx += 1
                    if candidate not in defined_vars and candidate not in used_output_upper:
                        out_name = candidate
                        break
                output_names.append(out_name)
                used_output_upper.add(out_name.upper())
                statements.append(CompiledStatement("anon_output", out_name, expr))

        if not output_names:
            if statements:
                last = statements[-1]
                statements[-1] = CompiledStatement("output", last.name, last.expr_tree)
                output_names.append(last.name)
            else:
                raise FormulaCompileError("公式未包含任何有效计算语句")

        if len(output_names) > MAX_OUTPUTS:
            raise FormulaCompileError(f"单条公式最多允许 {MAX_OUTPUTS} 个输出指标线")

        max_struct_window = max(
            (self._estimate_structural_window(st.expr_tree, struct_vars, const_vars) for st in statements),
            default=0,
        )
        if max_struct_window > 1000:
            raise FormulaCompileError(
                f"公式嵌套历史回溯总跨度（{max_struct_window} 期）超过系统上限 1000 期"
            )
        total_lookback = max(
            (self._estimate_expr_lookback(st.expr_tree, defined_vars, const_vars) for st in statements),
            default=20,
        )
        bounded_lookback = min(1200, max(10, total_lookback + 5))
        return CompiledFormula(
            source=cleaned,
            statements=tuple(statements),
            output_names=tuple(output_names),
            required_lookback=bounded_lookback,
        )

    def evaluate(self, compiled: CompiledFormula, ctx: EvalContext) -> dict[str, FloatArray]:
        """Execute a compiled formula against an EvalContext with NaN-preserving vectorization."""
        env: dict[str, FloatArray] = {}
        outputs: dict[str, FloatArray] = {}
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            for stmt in compiled.statements:
                arr = self._eval_node(stmt.expr_tree, ctx, env)
                if stmt.kind in ("hidden", "output"):
                    env[stmt.name.upper()] = arr
                if stmt.kind in ("output", "anon_output"):
                    outputs[stmt.name] = arr
        return outputs

    def evaluate_latest_preview(
        self,
        source_or_compiled: str | CompiledFormula,
        ctx: EvalContext,
        bar_dates: list[str],
        preview_rows: int = 5,
    ) -> dict[str, Any]:
        compiled = (
            source_or_compiled
            if isinstance(source_or_compiled, CompiledFormula)
            else self.compile(source_or_compiled)
        )
        outputs = self.evaluate(compiled, ctx)
        n = ctx.length
        start = max(0, n - preview_rows)
        rows: list[dict[str, Any]] = []
        for idx in range(start, n):
            values = {
                out_name: finite_or_none(arr[idx], digits=4)
                for out_name, arr in outputs.items()
            }
            rows.append({"bar_date": bar_dates[idx], "values": values})
        return {
            "output_names": list(compiled.output_names),
            "required_lookback": compiled.required_lookback,
            "preview": rows,
        }

    def _eval_node(self, node: Any, ctx: EvalContext, env: dict[str, FloatArray]) -> FloatArray:
        if isinstance(node, Token):
            if node.type == "NUMBER":
                return np.full(ctx.length, float(node.value), dtype=np.float64)
            raise FormulaCompileError(f"Unexpected token {node!r}")

        data = node.data
        children = node.children

        if data == "number_lit":
            return np.full(ctx.length, float(children[0].value), dtype=np.float64)

        if data == "var_ref":
            ident = str(children[0]).upper()
            if ident in BUILTIN_SERIES_VARS:
                attr_name = BUILTIN_SERIES_VARS[ident]
                arr = getattr(ctx, attr_name)
                if attr_name == "avg_price" and arr.shape[0] != ctx.length:
                    with np.errstate(divide="ignore", invalid="ignore"):
                        ohlc4 = (ctx.open + ctx.high + ctx.low + ctx.close) / 4.0
                        valid_av = (ctx.volume > FLOAT_EPSILON) & (ctx.amount > FLOAT_EPSILON)
                        lot_vwap = np.where(valid_av, ctx.amount / (ctx.volume * 100.0), np.nan)
                        raw_vwap = np.where(valid_av, ctx.amount / ctx.volume, np.nan)
                        lo_b, hi_b = ctx.low * 0.995, ctx.high * 1.005
                        return np.where(
                            (lot_vwap >= lo_b) & (lot_vwap <= hi_b),
                            lot_vwap,
                            np.where((raw_vwap >= lo_b) & (raw_vwap <= hi_b), raw_vwap, ohlc4),
                        )
                return arr.copy()
            if ident in env:
                return env[ident]
            raise FormulaCompileError(f"未定义的变量或序列: {children[0]!r}")

        if data == "unary_sign":
            op = str(children[0])
            val = self._eval_node(children[1], ctx, env)
            return -val if op == "-" else val

        if data == "unary_not":
            val = self._eval_node(children[1], ctx, env)
            return np.where(
                np.isfinite(val),
                np.where(np.abs(val) <= FLOAT_EPSILON, 1.0, 0.0),
                np.nan,
            )

        if data == "bin_add":
            left = self._eval_node(children[0], ctx, env)
            op = str(children[1])
            right = self._eval_node(children[2], ctx, env)
            return (left + right) if op == "+" else (left - right)

        if data == "bin_mul":
            left = self._eval_node(children[0], ctx, env)
            op = str(children[1])
            right = self._eval_node(children[2], ctx, env)
            if op == "*":
                return left * right
            safe_denom = np.where(np.abs(right) > FLOAT_EPSILON, right, np.nan)
            return left / safe_denom

        if data == "bin_cmp":
            left = self._eval_node(children[0], ctx, env)
            op = str(children[1])
            right = self._eval_node(children[2], ctx, env)
            valid = np.isfinite(left) & np.isfinite(right)
            diff = left - right
            if op == ">":
                cond = diff > FLOAT_EPSILON
            elif op == ">=":
                cond = diff >= -FLOAT_EPSILON
            elif op == "<":
                cond = diff < -FLOAT_EPSILON
            elif op == "<=":
                cond = diff <= FLOAT_EPSILON
            elif op in ("=", "=="):
                cond = np.abs(diff) <= FLOAT_EPSILON
            else:
                cond = np.abs(diff) > FLOAT_EPSILON
            return np.where(valid, np.where(cond, 1.0, 0.0), np.nan)

        if data == "bin_and":
            left = self._eval_node(children[0], ctx, env)
            right = self._eval_node(children[2], ctx, env)
            l_fin = np.isfinite(left)
            r_fin = np.isfinite(right)
            l_true = l_fin & (np.abs(left) > FLOAT_EPSILON)
            r_true = r_fin & (np.abs(right) > FLOAT_EPSILON)
            l_false = l_fin & (~l_true)
            r_false = r_fin & (~r_true)
            return np.where(l_false | r_false, 0.0, np.where(l_true & r_true, 1.0, np.nan))

        if data == "bin_or":
            left = self._eval_node(children[0], ctx, env)
            right = self._eval_node(children[2], ctx, env)
            l_fin = np.isfinite(left)
            r_fin = np.isfinite(right)
            l_true = l_fin & (np.abs(left) > FLOAT_EPSILON)
            r_true = r_fin & (np.abs(right) > FLOAT_EPSILON)
            l_false = l_fin & (~l_true)
            r_false = r_fin & (~r_true)
            return np.where(l_true | r_true, 1.0, np.where(l_false & r_false, 0.0, np.nan))

        if data == "func_call":
            fn_name = str(children[0]).upper()
            op_plugin = self._registry.get(fn_name)
            if op_plugin is None:
                raise FormulaCompileError(f"不支持的函数 {children[0]!r}")
            arg_tree = children[1] if len(children) > 1 else None
            arg_nodes = list(arg_tree.children) if isinstance(arg_tree, Tree) else []
            if not (op_plugin.min_args <= len(arg_nodes) <= op_plugin.max_args):
                raise FormulaCompileError(
                    f"函数 {fn_name} 参数个数错误（期望 {op_plugin.min_args}~{op_plugin.max_args} 个，实际 {len(arg_nodes)} 个）"
                )
            eval_args = [self._eval_node(arg_n, ctx, env) for arg_n in arg_nodes]
            try:
                return op_plugin.evaluate(ctx, *eval_args)
            except ValueError as exc:
                raise FormulaCompileError(str(exc)) from exc

        raise FormulaCompileError(f"未知的语法树节点: {data}")

    def _validate_expr_refs(
        self, node: Any, defined_vars: dict[str, int], const_vars: dict[str, float]
    ) -> None:
        """Static topological DAG & function signature validation before runtime."""
        if not isinstance(node, Tree):
            return
        if node.data == "var_ref":
            ident = str(node.children[0]).upper()
            if ident not in BUILTIN_SERIES_VARS and ident not in defined_vars:
                raise FormulaCompileError(
                    f"未定义或存在前向/循环引用的变量: {node.children[0]!r}"
                )
            return
        if node.data == "func_call":
            fn_name = str(node.children[0]).upper()
            op_plugin = self._registry.get(fn_name)
            if op_plugin is None:
                raise FormulaCompileError(f"不支持的指标函数: {node.children[0]!r}")
            arg_tree = node.children[1] if len(node.children) > 1 else None
            arg_nodes = list(arg_tree.children) if isinstance(arg_tree, Tree) else []
            if not (op_plugin.min_args <= len(arg_nodes) <= op_plugin.max_args):
                raise FormulaCompileError(
                    f"函数 {fn_name} 参数数量不匹配（需 {op_plugin.min_args}~{op_plugin.max_args} 个）"
                )

            def _check_const_range(idx: int, lo: int, hi: int, label: str = "周期参数") -> int | None:
                if idx >= len(arg_nodes):
                    return None
                val = self._extract_const(arg_nodes[idx], const_vars)
                if val is None:
                    raise FormulaCompileError(f"函数 {fn_name} 的{label}须为 {lo}~{hi} 之间的常量整数")
                ival = int(round(val))
                if abs(val - ival) > 1e-6 or ival < lo or ival > hi:
                    raise FormulaCompileError(f"函数 {fn_name} {label}须在 {lo}~{hi} 之间")
                return ival

            if fn_name in {
                "MA", "PMA", "PROJ_MA", "EMA", "EXPMA", "WMA",
                "HHV", "LLV", "STD", "STDP", "AVEDEV", "COUNT", "EVERY", "EXIST",
            }:
                _check_const_range(1, 1, 1000)
            elif fn_name == "SLOPE":
                _check_const_range(1, 2, 1000)
            elif fn_name in {"REF", "SUM"}:
                _check_const_range(1, 0, 1000)
            elif fn_name == "LONGCROSS":
                _check_const_range(2, 1, 1000)
            elif fn_name == "SMA":
                n_val = _check_const_range(1, 1, 1000)
                m_val = _check_const_range(2, 1, 1000, label="权重参数 M")
                if n_val is not None and m_val is not None and m_val > n_val:
                    raise FormulaCompileError(f"函数 SMA 的权重参数 M({m_val}) 不能大于周期 N({n_val})")
            elif fn_name == "CROSS_ETA" and len(arg_nodes) >= 3:
                _check_const_range(2, 2, 60, label="斜率窗口参数")
            elif fn_name in {"ROUND", "ROUND2"} and len(arg_nodes) >= 2:
                _check_const_range(1, 0, 8, label="小数位参数")

            for a in arg_nodes:
                self._validate_expr_refs(a, defined_vars, const_vars)
            return

        for ch in node.children:
            self._validate_expr_refs(ch, defined_vars, const_vars)

    def _estimate_expr_lookback(
        self, node: Any, defined_vars: dict[str, int], const_vars: dict[str, float]
    ) -> int:
        if not isinstance(node, Tree):
            return 2
        if node.data == "var_ref":
            ident = str(node.children[0]).upper()
            return defined_vars.get(ident, 2)
        if node.data == "func_call":
            fn_name = str(node.children[0]).upper()
            op_plugin = self._registry.get(fn_name)
            arg_tree = node.children[1] if len(node.children) > 1 else None
            arg_nodes = list(arg_tree.children) if isinstance(arg_tree, Tree) else []
            child_lbs = tuple(self._estimate_expr_lookback(a, defined_vars, const_vars) for a in arg_nodes)
            lit_args = tuple(self._extract_const(a, const_vars) for a in arg_nodes)
            return op_plugin.estimate_lookback(child_lbs, lit_args) if op_plugin else 20
        child_vals = [
            self._estimate_expr_lookback(ch, defined_vars, const_vars)
            for ch in node.children
            if isinstance(ch, Tree)
        ]
        return max(child_vals, default=2)

    def _estimate_structural_window(
        self, node: Any, struct_vars: dict[str, int], const_vars: dict[str, float]
    ) -> int:
        if not isinstance(node, Tree):
            return 0
        if node.data == "var_ref":
            return struct_vars.get(str(node.children[0]).upper(), 0)
        if node.data == "func_call":
            fn_name = str(node.children[0]).upper()
            arg_tree = node.children[1] if len(node.children) > 1 else None
            arg_nodes = list(arg_tree.children) if isinstance(arg_tree, Tree) else []
            base_w = max(
                (self._estimate_structural_window(a, struct_vars, const_vars) for a in arg_nodes),
                default=0,
            )
            lit_args = tuple(self._extract_const(a, const_vars) for a in arg_nodes)
            if fn_name in (
                "MA",
                "EMA",
                "EXPMA",
                "SMA",
                "WMA",
                "PMA",
                "PROJ_MA",
                "REF",
                "HHV",
                "LLV",
                "STD",
                "STDP",
                "SUM",
                "COUNT",
                "EVERY",
                "EXIST",
                "SLOPE",
            ):
                n_val = int(round(lit_args[1])) if len(lit_args) > 1 and lit_args[1] is not None else 0
                return base_w + max(0, n_val)
            if fn_name == "CROSS_ETA":
                n_val = int(round(lit_args[2])) if len(lit_args) > 2 and lit_args[2] is not None else 5
                return base_w + max(0, n_val)
            return base_w
        return max(
            (
                self._estimate_structural_window(ch, struct_vars, const_vars)
                for ch in node.children
                if isinstance(ch, Tree)
            ),
            default=0,
        )

    @classmethod
    def _extract_const(cls, node: Any, const_vars: dict[str, float]) -> float | None:
        if not isinstance(node, Tree):
            return None
        if node.data == "number_lit":
            return float(node.children[0].value)
        if node.data == "var_ref":
            return const_vars.get(str(node.children[0]).upper())
        if node.data == "unary_sign":
            inner = cls._extract_const(node.children[1], const_vars)
            if inner is not None:
                return -inner if str(node.children[0]) == "-" else inner
        if node.data in ("bin_add", "bin_mul"):
            left = cls._extract_const(node.children[0], const_vars)
            right = cls._extract_const(node.children[2], const_vars)
            op = str(node.children[1])
            if left is not None and right is not None:
                if op == "+":
                    return left + right
                if op == "-":
                    return left - right
                if op == "*":
                    return left * right
                if op == "/" and abs(right) > FLOAT_EPSILON:
                    return left / right
        return None

    @classmethod
    def _measure_tree(cls, node: Any, depth: int = 1) -> tuple[int, int]:
        if not isinstance(node, Tree):
            return 1, depth
        total = 1
        max_d = depth
        for ch in node.children:
            c_nodes, c_depth = cls._measure_tree(ch, depth + 1)
            total += c_nodes
            if c_depth > max_d:
                max_d = c_depth
        return total, max_d
