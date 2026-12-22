"""金融底稿使用的数字和八章正文。不填写普通企业的 EPS、毛利率或目标 PE。"""
from __future__ import annotations

from typing import Any

from valuation.forecast.financial.schema import is_finite_number
from valuation.research.dossier_schema import DISCLAIMER


def _fmt_num(val: Any, suffix: str = "", digits: int = 2) -> str:
    if not is_finite_number(val):
        return "-"
    return f"{float(val):,.{digits}f}{suffix}"


def render_pb_chapters(
    inputs: dict[str, Any],
    research: dict[str, Any],
    forecast: dict[str, Any],
    results: dict[str, Any],
) -> tuple[str, dict]:
    """按八章规则组织正文，并给出可放进封面的要点。事件明细留在研究记录里。"""
    sec = inputs["security"]
    company = sec["company"]
    target_fy = results["target_fiscal_year"]
    actual = results["actual"]
    summary = results["summary"]
    years = [f"{year}E" for year in results.get("forecast_years") or []]
    year_text = "、".join(years) or "未来三个完整财年"
    price = _fmt_num(results.get("price"))
    target_price = _fmt_num(summary.get("target_price"))
    rating = summary.get("rating") or ""
    rating_sentence = f"评级为{rating}。" if rating else "目标价或核心同业不足，因此不给出评级。"
    gaps = results.get("missing_items") or []
    gap_text = "；".join(gaps) if gaps else "年度滚动所需的利润、股利、权益和股数已经齐备"
    base = (forecast.get("starting_point") or {}).get("period_label") or "上一完整财年"
    event_count = len(research.get("events") or [])
    logic = (
        f"### 年度权益主线\n\n"
        f"{company}的估值以{base}期末普通股权益为起点，向{year_text}做完整财年滚动。"
        f"期初权益加上全年普通股利润，减去该财年确认的现金股利，再加上其他综合收益和其他资本变动，得到年末权益和每股净资产。"
        f"季报、半年报只用来检查全年假设是否过猛或过慢，不会再被加进首年金额，也不会扣减已经入账的累计利润。\n\n"
        f"### 与市场价格的差异\n\n"
        f"现价 {price} 元。目标财年 {target_fy}E 的每股净资产是 {_fmt_num(summary.get('target_bvps'))} 元，"
        f"中性目标市净率 {_fmt_num(summary.get('target_pb'), '倍')}，对应目标价 {target_price} 元。"
        f"{rating_sentence}当前披露期 {actual.get('period') or '-'} 的市净率 {_fmt_num(actual.get('actual_pb'), '倍')} "
        f"只说明交易价格相对最新净资产的位置，不代替前瞻目标价。若重定价、信用成本或分红政策偏离基准，应先改对应全年假设，再重算利润、权益和目标价。"
    )
    outlook = (
        f"### 利息与手续费\n\n"
        f"{company}的三年路径都按合并口径全年金额衔接，明细用于解释，不能把已经含在合计里的项目再减一次，也不能用营业总成本代替营业成本。\n\n"
        f"### 利润到净资产\n\n"
        f"利润表先得到归母利润，再扣除非普通股分派，得到普通股利润。权益表用这份全年利润滚动。"
        f"预测年度包括{year_text}。机构盈利预测只在独立预测完成后对照，不直接填入标的收入或利润。"
        f"中期累计数用来判断全年假设是否过快或过慢，并说明余下期间需要达到的水平，但不进入收入、费用、股利或期初权益。"
        f"已经含在净收入里的明细不再重复扣减，未单列的差额保留符号，税费和少数股东损益只在汇总后处理一次。"
    )
    prose_years = " ".join(years)
    chapters = [
        f"# {company}（{sec['canonical_code']}）研究底稿\n",
        "## 一、投资要点\n",
        f"估值日 {results.get('valuation_date')}，现价 {price} 元。{rating_sentence}"
        f"{target_fy}E 目标价 {target_price} 元，目标市净率 {_fmt_num(summary.get('target_pb'), '倍')}，"
        f"对应每股净资产 {_fmt_num(summary.get('target_bvps'))} 元。{gap_text}。",
        "\n## 二、研究口径与最新经营验证\n",
        f"资料截止日 {results.get('valuation_date')}。历史基期是{base}，预测列为{year_text}，目标列是 {target_fy}E。"
        f"报表币种 {results.get('currency') or 'CNY'}。最新中期 {actual.get('period') or '尚无'} 只作为全年假设的对照，不进入期初权益公式。"
        f"公司事件 {event_count} 条保存在研究记录中，正文只写已经进入全年假设的判断。",
        "\n## 三、投资逻辑\n",
        logic,
        "\n## 四、业务展望\n",
        outlook,
        "\n## 五、盈利预测\n",
        f"全年预测覆盖 {prose_years}。归母利润经过非普通股分派调整后得到普通股利润，再进入权益滚动。"
        f"{target_fy}E 普通股每股净资产 {_fmt_num(summary.get('target_bvps'))} 元。"
        f"与机构预测的差异保留在利润表对照中，不反向修改已完成的独立预测。",
        "\n## 六、估值与评级\n",
        f"同业按同一目标财年 {target_fy}E 的每股净资产计算前瞻市净率。核心池 {results['peers']['core_count']} 家。"
        f"{results['peers'].get('multiple_basis') or '核心同业不足时只保留当期市净率。'}"
        f"目标价 {target_price} 元是目标财年每股净资产乘以目标市净率，与当期市净率 {_fmt_num(actual.get('actual_pb'), '倍')} 不是同一个口径。",
        "\n## 七、反证与跟踪\n",
        "### 替代解释\n\n"
        "若资产重定价对收益的拖累超过负债成本下降，或信用成本明显高于历史，全年收入和普通股利润会低于基准，年末净资产和目标价都要下调。"
        "这个替代解释直接作用在净息差或费用率上，而不是在利润之外再加一段调节。\n\n"
        "### 跟踪指标\n\n"
        f"下一份完整年报的净息差、信用成本和现金分红。若这些指标偏离，就修改 {target_fy}E 的对应假设并重算目标价。",
        "\n## 八、主要风险\n",
        "利率重定价、资产质量和分红政策会分别传导到利息净收入、信用成本、普通股利润和每股净资产，从而改变目标价方向。"
        f"\n\n{DISCLAIMER}\n",
    ]
    notes = {
        "thesis": [{"title": "完整财年", "text": f"从{base}滚动普通股权益，季报不加入首年金额。"}],
        "outlook": [{"title": "三年路径", "text": f"{year_text}按合并口径全年预测，机构数只作对照。"}],
        "risks": [{"title": "重定价", "text": "净息差、信用成本或分红偏离时，先改假设再重算目标价。"}],
        "sources": [company],
    }
    return "\n".join(chapters), notes
