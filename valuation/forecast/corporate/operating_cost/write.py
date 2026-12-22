from __future__ import annotations

from valuation.shared.cli import run_dir_arg
from valuation.shared.io import spec_dir
from valuation.shared.state import load_state


def main() -> int:
    run_dir, _ = run_dir_arg()
    load_state(run_dir)
    root = spec_dir(run_dir)
    from valuation.research.items.runner import run_item

    result = run_item({
        "kind": "corporate",
        "role": "cost",
        "item_id": "cost",
        "name": "成本与费用",
        "run_dir": run_dir,
    })
    if result["status"] != "ok":
        limit = (result.get("brief") or {}).get("limit") or "；".join(result.get("errors") or [])
        raise SystemExit(f"成本研究未通过：{limit}")
    card = result["forecast"]["card"]
    from valuation.shared.io import item_dir
    print(f"operating_cost: wrote {item_dir(root, 'cost') / 'forecast.json'}")
    gm = card.get("gross_margin") or {}
    print("  合并毛利率 " + " ".join(f"{year}={gm[year]:.2%}" for year in card.get("forecast_periods") or [] if year in gm))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
