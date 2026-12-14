"""保留旧批跑命令，实际入口为 valuation.batch。"""

from valuation.batch.runner import main

if __name__ == "__main__":
    raise SystemExit(main())
