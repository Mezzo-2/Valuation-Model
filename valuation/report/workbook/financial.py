"""兼容入口，金融财务页已迁到 financial_sheets。"""
import sys
from valuation.report.workbook import financial_sheets as _impl
sys.modules[__name__] = _impl
