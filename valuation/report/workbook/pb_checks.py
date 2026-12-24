"""P/B 工作簿结构、公式和重算校验。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from valuation.forecast.financial.financials import load_inputs

from openpyxl import Workbook, load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from valuation.methods.pb.calculate import percentile_inc
from valuation.report.workbook import PB_SHEET_ORDER, WorkbookArtifactError
from valuation.forecast.financial.schema import is_finite_number
from valuation.shared.excel_style import PAGE, SECTION
from valuation.shared.io import load_json


_DANGER_RE = re.compile(r"#DIV/0!|#REF!|#VALUE!|#NAME\?|#N/A", re.I)


# ---------------------------------------------------------------------------

class _ExcelEvaluator:
    """轻量化、确定性的 Excel 公式求值器，用于无 LibreOffice 环境下对工作簿公式做真实重算对账。"""

    def __init__(self, wb: Workbook) -> None:
        self.wb = wb
        self._cache: dict[tuple[str, str], Any] = {}
        self._visiting: set[tuple[str, str]] = set()

    def eval_cell(self, sheet_name: str, coord: str) -> Any:
        key = (sheet_name, coord.upper().replace("$", ""))
        if key in self._cache:
            return self._cache[key]
        if key in self._visiting:
            raise ValueError(f"循环引用: {sheet_name}!{coord}")
        self._visiting.add(key)
        try:
            raw = self.wb[sheet_name][key[1]].value
            if isinstance(raw, str) and raw.startswith("="):
                val = self._eval_expr(sheet_name, raw[1:].strip())
            else:
                val = raw
            self._cache[key] = val
            return val
        finally:
            self._visiting.discard(key)

    def _expand_range(self, sheet_name: str, ref_text: str) -> list[Any]:
        ref_text = ref_text.strip()
        if ref_text.startswith("(") and ref_text.endswith(")"):
            items: list[Any] = []
            for part in self._split_args(ref_text[1:-1]):
                items.extend(self._expand_range(sheet_name, part))
            return items
        if "!" in ref_text:
            sh, rest = ref_text.split("!", 1)
            sh = sh.strip("'")
        else:
            sh, rest = sheet_name, ref_text
        if ":" in rest:
            a, b = rest.split(":", 1)
            m1 = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", a.strip().upper())
            m2 = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", b.strip().upper())
            if not (m1 and m2):
                return []
            c1, r1 = column_index_from_string(m1.group(1)), int(m1.group(2))
            c2, r2 = column_index_from_string(m2.group(1)), int(m2.group(2))
            out: list[Any] = []
            for r in range(min(r1, r2), max(r1, r2) + 1):
                for c in range(min(c1, c2), max(c1, c2) + 1):
                    out.append(self.eval_cell(sh, f"{get_column_letter(c)}{r}"))
            return out
        return [self.eval_cell(sh, rest.strip())]

    @staticmethod
    def _split_args(text: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_str = False
        for ch in text:
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
            elif not in_str and ch == "(":
                depth += 1
                buf.append(ch)
            elif not in_str and ch == ")":
                depth -= 1
                buf.append(ch)
            elif not in_str and ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append("".join(buf).strip())
        return parts

    def _eval_expr(self, sheet_name: str, expr: str) -> Any:
        expr = expr.strip()
        if not expr:
            return None
        # 字符串拼接 &（顶层）
        amp_parts = self._split_top_level(expr, "&")
        if len(amp_parts) > 1:
            return "".join(str(self._eval_expr(sheet_name, p)) for p in amp_parts)

        # 字符串字面量
        if expr.startswith('"') and expr.endswith('"') and expr.count('"') == 2:
            return expr[1:-1]

        # 顶层函数调用
        fn_match = re.fullmatch(r"([A-Z0-9_.]+)\((.*)\)", expr, re.DOTALL | re.I)
        if fn_match and self._parens_wrap_whole(expr, fn_match.start(2) - 1):
            fname = fn_match.group(1).upper()
            args = self._split_args(fn_match.group(2))
            return self._eval_func(sheet_name, fname, args)

        # 顶层比较运算 (>=, <=, >, <, =)
        for op in (">=", "<=", "=", ">", "<"):
            sides = self._split_top_level(expr, op)
            if len(sides) == 2:
                lv = self._eval_expr(sheet_name, sides[0])
                rv = self._eval_expr(sheet_name, sides[1])
                if not (is_finite_number(lv) and is_finite_number(rv)):
                    return lv == rv if op == "=" else False
                if op == ">=":
                    return float(lv) >= float(rv)
                if op == "<=":
                    return float(lv) <= float(rv)
                if op == ">":
                    return float(lv) > float(rv)
                if op == "<":
                    return float(lv) < float(rv)
                return float(lv) == float(rv)

        # 单个单元格引用（含跨表）
        cell_m = re.fullmatch(r"(?:(?:'([^']+)'|([A-Za-z0-9_\u4e00-\u9fff]+))!)?(\$?[A-Z]{1,3}\$?\d+)", expr)
        if cell_m:
            sh = cell_m.group(1) or cell_m.group(2) or sheet_name
            return self.eval_cell(sh, cell_m.group(3))

        # 纯数值
        try:
            return float(expr)
        except ValueError:
            pass

        # 算术表达式：将单元格引用替换为数值后安全求值
        def _repl(match: re.Match[str]) -> str:
            sh = match.group(1) or match.group(2) or sheet_name
            val = self.eval_cell(sh, match.group(3))
            if not is_finite_number(val):
                raise ValueError(f"非数值参与算术: {match.group(0)}={val!r}")
            return repr(float(val))

        substituted = re.sub(
            r"(?:(?:'([^']+)'|([A-Za-z0-9_\u4e00-\u9fff]+))!)?(\$?[A-Z]{1,3}\$?\d+)",
            _repl,
            expr,
        )
        if not re.fullmatch(r"[0-9eE.+\-*/()\s]+", substituted):
            raise ValueError(f"不支持的公式表达式: {expr}")
        return float(eval(substituted, {"__builtins__": {}}, {}))

    @staticmethod
    def _parens_wrap_whole(expr: str, open_idx: int) -> bool:
        depth = 0
        in_str = False
        for i in range(open_idx, len(expr)):
            ch = expr[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return i == len(expr) - 1
        return False

    @staticmethod
    def _split_top_level(expr: str, sep: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_str = False
        i = 0
        n = len(expr)
        slen = len(sep)
        while i < n:
            ch = expr[i]
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
                i += 1
            elif not in_str and ch == "(":
                depth += 1
                buf.append(ch)
                i += 1
            elif not in_str and ch == ")":
                depth -= 1
                buf.append(ch)
                i += 1
            elif not in_str and depth == 0 and expr[i:i + slen] == sep:
                # 防止把 >= 或 <= 中的 = 拆开
                if sep == "=" and ((i > 0 and expr[i - 1] in "<>!") or (i + 1 < n and expr[i + 1] == "=")):
                    buf.append(ch)
                    i += 1
                    continue
                if sep in (">", "<") and i + 1 < n and expr[i + 1] == "=":
                    buf.append(ch)
                    i += 1
                    continue
                parts.append("".join(buf).strip())
                buf = []
                i += slen
            else:
                buf.append(ch)
                i += 1
        parts.append("".join(buf).strip())
        return parts

    def _eval_func(self, sheet_name: str, fname: str, args: list[str]) -> Any:
        if fname == "IF":
            cond = bool(self._eval_expr(sheet_name, args[0]))
            return self._eval_expr(sheet_name, args[1] if cond else args[2])
        if fname == "AND":
            return all(bool(self._eval_expr(sheet_name, a)) for a in args)
        if fname == "ISNUMBER":
            return is_finite_number(self._eval_expr(sheet_name, args[0]))
        if fname == "SUM":
            return sum(v for a in args for v in self._expand_range(sheet_name, a) if is_finite_number(v))
        if fname == "COUNT":
            cnt = 0
            for a in args:
                for v in self._expand_range(sheet_name, a):
                    if is_finite_number(v):
                        cnt += 1
            return cnt
        if fname in {"AVERAGE", "MEDIAN"}:
            nums = [float(v) for a in args for v in self._expand_range(sheet_name, a) if is_finite_number(v)]
            if fname == "AVERAGE":
                return sum(nums) / len(nums)
            return percentile_inc(nums, 0.5)
        if fname == "PERCENTILE.INC":
            nums = [float(v) for v in self._expand_range(sheet_name, args[0]) if is_finite_number(v)]
            p = float(self._eval_expr(sheet_name, args[1]))
            return percentile_inc(nums, p)
        if fname == "TEXT":
            val = self._eval_expr(sheet_name, args[0])
            if is_finite_number(val):
                return f"{float(val):.2f}"
            return str(val)
        raise ValueError(f"未实现的公式函数: {fname}")


def recalc_gap(expected, actual, *, required: bool = False) -> str | None:
    """预期有数时，两边都空也是缺项。真正的缺项两边同为空白才通过。"""
    if expected is None:
        if required and actual in ("-", None, ""):
            return "预期应有数，双方都为空"
        if actual not in ("-", None):
            return f"缺项应显示 '-'，实际求值 {actual!r}"
        return None
    if not is_finite_number(actual):
        return f"期望 {float(expected):.4f}，实际求值 {actual!r}"
    return None


def _find_row(ws: Worksheet, label: str, col: int = 1) -> int | None:
    for r in range(1, ws.max_row + 1):
        if str(ws.cell(row=r, column=col).value or "").strip() == label:
            return r
    return None


def _period_column(ws: Worksheet, label: str) -> str | None:
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 30), max_col=8):
        for cell in row:
            if str(cell.value or "").strip() == label:
                return cell.column_letter
    return None


def _rgb(color: Any) -> str:
    if color is None:
        return ""
    rgb = getattr(color, "rgb", None)
    return rgb[-6:].upper() if isinstance(rgb, str) else ""


def certify_pb_workbook(run_dir: Path, workbook_file: Path) -> dict[str, Any]:
    """P/B 独立验表：结构、公式、视觉样式及公式重算与 Python 独立对账。"""
    try:
        wb = load_workbook(workbook_file, data_only=False)
    except (FileNotFoundError, BadZipFile, InvalidFileException, KeyError, ParseError, ValueError) as exc:
        raise WorkbookArtifactError(f"无法读取 P/B 工作簿 {workbook_file.name}: {exc}") from exc

    inputs = load_inputs(run_dir)
    results = load_json(run_dir / "pb_results.json")

    calc_fails: list[str] = []
    format_fails: list[str] = []
    data_warnings: list[str] = list(results.get("missing_items") or [])
    recalc_checks: dict[str, Any] = {}

    # 1. 页签顺序与完整性
    if wb.sheetnames != PB_SHEET_ORDER:
        format_fails.append(f"工作表顺序 {wb.sheetnames} != {PB_SHEET_ORDER}")
    missing_sheets = [s for s in PB_SHEET_ORDER if s not in wb.sheetnames]
    if missing_sheets:
        raise WorkbookArtifactError(f"缺少工作表: {', '.join(missing_sheets)}")

    # 2. 扫描公式错误与样式
    for name in PB_SHEET_ORDER:
        ws = wb[name]
        if ws.views.sheetView[0].showGridLines is not False:
            format_fails.append(f"{name}: 未隐藏网格线")
        if ws.freeze_panes is not None:
            format_fails.append(f"{name}: 不应设置冻结窗格")
        if _rgb(ws["A1"].fill.fgColor) != PAGE:
            format_fails.append(f"{name}!A1 页头底色非 #{PAGE}")
        section_row = (_find_row(ws, "估值概览") or 2) if name == "总结" else 2
        if _rgb(ws.cell(section_row, 1).fill.fgColor) != SECTION:
            format_fails.append(f"{name}!A{section_row} 一级分区底色非 #{SECTION}")

        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and _DANGER_RE.search(cell.value):
                    calc_fails.append(f"{name}!{cell.coordinate} 含错误公式或值: {cell.value}")

    # 3. 独立重算工作簿公式并与 pb_results.json 对账
    evaluator = _ExcelEvaluator(wb)

    def _check_close(tag: str, sheet: str, coord: str, expected: float | None, tol: float = 1e-3, *, required: bool = False) -> None:
        try:
            actual = evaluator.eval_cell(sheet, coord)
        except Exception as exc:
            calc_fails.append(f"{tag} ({sheet}!{coord}) 公式重算异常: {exc}")
            return
        recalc_checks[tag] = {"cell": f"{sheet}!{coord}", "excel_eval": actual, "python": expected}
        gap = recalc_gap(expected, actual, required=required)
        if gap:
            calc_fails.append(f"{tag} ({sheet}!{coord}) {gap}")
            return
        if expected is not None and abs(float(actual) - float(expected)) > tol:
            calc_fails.append(
                f"{tag} ({sheet}!{coord}) 重算不一致: Excel={float(actual):.4f} vs Python={float(expected):.4f}"
            )

    operating = load_json(run_dir / "pb_forecast.json")["operating"]
    for line in operating.get("lines", []):
        name = line["name"]
        row = _find_row(wb["收入预测"], name)
        if not row:
            calc_fails.append(f"收入预测缺少{name}")
            continue
        for col, actual in zip("BCD", line["actual"][:operating["annual_count"]]):
            _check_close(f"{name}历史复算{col}", "收入预测", f"{col}{row}", actual, tol=0.005)
        for col, expected in zip("EFG", line.get("values", [])):
            _check_close(f"{name}预测复算{col}", "收入预测", f"{col}{row}", expected)
    for col, year in zip("EFG", operating["years"]):
        annual = operating["annual"].get(str(year), {})
        for label, key in (("营业收入", "revenue_yi"), ("净扣减合计", "deductions_yi"), ("归母净利润", "parent_net_profit_yi")):
            row = _find_row(wb["收入预测"], label)
            if row is None:
                calc_fails.append(f"收入预测缺少{label}")
                continue
            _check_close(f"{year} {key}", "收入预测", f"{col}{row}", annual.get(key))
    ws_sum = wb["总结"]
    ws_eq = wb["权益预测"]
    ws_rel = wb["相对估值预测"]
    overview_target_row = _find_row(ws_sum, "中性目标价（元）", col=3)

    # 总结页当期 P/B
    r_actual_pb = _find_row(ws_sum, "当期普通股P/B")
    if r_actual_pb is None:
        calc_fails.append("总结页缺少「当期普通股P/B」")
    else:
        actual_col = "B" if overview_target_row is not None else "C"
        _check_close(
            "当期普通股P/B", "总结", f"{actual_col}{r_actual_pb}",
            results["actual"]["actual_pb"], required=True,
        )

    # 权益预测页：目标财年期末普通股权益与 BVPS
    target_fy = int(results["target_fiscal_year"])
    target_roll = next((r for r in results["yearly_results"] if r["fiscal_year"] == target_fy), None)
    r_end_eq = _find_row(ws_eq, "期末普通股权益（亿元）")
    r_bvps = _find_row(ws_eq, "普通股BVPS（元/股）")
    if r_end_eq is None or r_bvps is None:
        calc_fails.append("权益预测页缺少期末普通股权益或普通股BVPS行")
    elif target_roll is not None:
        target_col = _period_column(ws_eq, f"{target_fy}E") or "E"
        _check_close(f"{target_fy}E 期末普通股权益", "权益预测", f"{target_col}{r_end_eq}", target_roll["ending_common_equity_yi"])
        _check_close(f"{target_fy}E 普通股BVPS", "权益预测", f"{target_col}{r_bvps}", target_roll["bvps"])

    # 相对估值预测页：核心池统计及三档目标价与空间
    peer_results = results["peers"]
    core_pbs = [peer["actual_pb"] for peer in peer_results["candidates"] if peer["in_core_pool"]]
    for label, expected in (
        ("核心池均值", sum(core_pbs) / len(core_pbs) if core_pbs else None),
        ("核心池中位数", peer_results["p50"]),
    ):
        row = _find_row(ws_rel, label)
        if row is None:
            calc_fails.append(f"相对估值预测页缺少「{label}」")
        else:
            _check_close(label, "相对估值预测", f"B{row}", expected)

    for key, label in (("bear", "悲观"), ("neutral", "中性"), ("bull", "乐观")):
        r_sc = _find_row(ws_rel, label)
        if r_sc is None:
            calc_fails.append(f"相对估值预测页缺少情景行「{label}」")
            continue
        sc = results["scenarios"][key]
        _check_close(f"{label}目标价", "相对估值预测", f"D{r_sc}", sc["target_price"])
        _check_close(f"{label}较现价空间", "相对估值预测", f"E{r_sc}", sc["upside"])

    # 总结页中性目标价与跨表引用校验
    r_sum_tp = overview_target_row or _find_row(ws_sum, "中性目标价（元）")
    if r_sum_tp is None:
        calc_fails.append("总结页缺少「中性目标价（元）」")
    else:
        target_coord = f"{'E' if overview_target_row is not None else 'C'}{r_sum_tp}"
        raw_tp_f = str(ws_sum[target_coord].value or "")
        if "相对估值预测!" not in raw_tp_f:
            calc_fails.append(f"总结页中性目标价未跨表引用相对估值预测: {raw_tp_f}")
        _check_close("总结中性目标价", "总结", target_coord, results["summary"]["target_price"])

    return {
        "schema_version": 1,
        "method": "pb",
        "valuation_status": results["valuation_status"],
        "workbook": str(workbook_file),
        "pass": len(calc_fails) == 0,
        "valuation_complete": results.get("valuation_status") == "forward_valued",
        "calc_fails": calc_fails,
        "format_fails": format_fails,
        "data_warnings": data_warnings,
        "recalc_checks": recalc_checks,
    }
