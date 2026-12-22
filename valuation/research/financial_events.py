"""兼容入口，实现已迁到 research.events。"""
import sys
from valuation.research import events as _impl
sys.modules[__name__] = _impl
