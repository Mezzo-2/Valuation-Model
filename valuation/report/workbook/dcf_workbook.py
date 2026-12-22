"""兼容入口，DCF 工作表已迁到 dcf_sheet。"""
import sys
from valuation.report.workbook import dcf_sheet as _impl
sys.modules[__name__] = _impl
