"""兼容入口，七种方法已迁到 research.items.corporate_methods。"""
import sys
from valuation.research.items import corporate_methods as _impl
sys.modules[__name__] = _impl
