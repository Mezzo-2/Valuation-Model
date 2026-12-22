"""兼容入口，DCF 验表已迁到 dcf_checks。"""
import sys
from valuation.report.workbook import dcf_checks as _impl
sys.modules[__name__] = _impl
