"""兼容入口，实现已迁到 research.split。"""
import sys

from valuation.research.split import write_hist as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
