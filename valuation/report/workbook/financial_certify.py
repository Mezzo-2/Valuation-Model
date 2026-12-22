"""兼容入口，P/B 验表已迁到 pb_checks。"""
import sys
from valuation.report.workbook import pb_checks as _impl
sys.modules[__name__] = _impl
