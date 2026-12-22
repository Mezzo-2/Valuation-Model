"""兼容入口，实现已迁到 research.split。"""
import sys
from valuation.research.split import history_agent as _impl
sys.modules[__name__] = _impl
