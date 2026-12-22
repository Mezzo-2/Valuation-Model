"""财报字段唯一目录。标准名、接口别名、报表位置和单位都从这里读取。"""
from __future__ import annotations

CATALOG_VERSION = "fields-v4"

# 每条：标准名 -> 别名（含标准名自身）、报表、时点或期间、单位、方向。
# 相近但语义不同的指标各自保留，不合并。
CATALOG: dict[str, dict] = {
    "营业收入": {"aliases": ["营业收入", "营业总收入"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "营业成本": {"aliases": ["营业成本", "销售成本"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "毛利": {"aliases": ["毛利", "毛利润", "营业毛利"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "税金及附加": {"aliases": ["税金及附加"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "销售费用": {"aliases": ["销售费用", "销售及分销费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "管理费用": {"aliases": ["管理费用", "一般及行政费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "研发费用": {"aliases": ["研发费用", "研发开支"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "SG&A": {"aliases": ["销售一般管理费用", "销售及一般管理费用", "SG&A", "销售及管理费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "财务费用": {"aliases": ["财务费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "投资收益": {"aliases": ["投资收益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "信用减值损失": {"aliases": ["信用减值损失"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "资产减值损失": {"aliases": ["资产减值损失"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "公允价值变动收益": {"aliases": ["公允价值变动收益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "其他收益": {"aliases": ["其他收益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "其他经营净收益": {"aliases": ["其他经营净收益", "其他经营净收入/费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "营业利润": {"aliases": ["营业利润", "SOPR"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "营业外收入": {"aliases": ["营业外收入"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "营业外支出": {"aliases": ["营业外支出"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "税前利润": {"aliases": ["税前利润", "利润总额", "除税前溢利"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "所得税费用": {"aliases": ["所得税费用", "所得税", "INCOME_TAX"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "净利润": {"aliases": ["净利润"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "归母净利润": {"aliases": ["归母净利润", "归属于母公司所有者的净利润"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "扣非归母净利润": {"aliases": ["扣非归母净利润", "归母净利润（扣非）"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "少数股东损益": {"aliases": ["少数股东损益", "非控股权益应占利润"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "息税前利润": {"aliases": ["息税前利润", "EBIT"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "EPS": {"aliases": ["EPS", "基本每股收益", "基本每股盈利", "Basic EPS", "基本EPS"], "statement": "income", "timing": "period", "unit": "per_share", "sign": 1},
    "普通股股东净利润": {"aliases": ["普通股股东净利润", "归属于母公司普通股股东的净利润"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "历史加权平均股本_百万股": {"aliases": ["历史加权平均股本_百万股", "基本加权平均股数", "加权平均普通股股数", "Weighted average shares basic"], "statement": "income", "timing": "period", "unit": "shares", "sign": 1},
    "优先股股息": {"aliases": ["优先股股息", "优先股股利"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "联营公司损益": {"aliases": ["应占联营公司利润及亏损", "应占联营公司损益", "联营公司损益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "利息净收入": {"aliases": ["利息净收入", "净利息收入", "淨利息收益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "利息收入": {"aliases": ["利息收入"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "手续费及佣金净收入": {"aliases": ["手续费及佣金净收入", "净手续费及佣金收入", "費用收益淨額"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "保险服务收入": {"aliases": ["保险服务收入", "保險收益", "保險服務收入"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "保险服务费用": {"aliases": ["保险服务费用", "保險服務開支"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "业务及管理费": {"aliases": ["业务及管理费", "业务及管理费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "营业支出": {"aliases": ["营业支出"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "营业总成本": {"aliases": ["营业总成本"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "原料奶初始确认收益": {"aliases": ["原料奶初始确认收益"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "其他综合收益的税后净额": {"aliases": ["其他综合收益的税后净额"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "归属于母公司所有者的其他综合收益": {"aliases": ["归属于母公司所有者的其他综合收益", "归属于母公司所有者的其他综合收益的税后净额"], "statement": "income", "timing": "period", "unit": "amount", "sign": 1},
    "货币资金": {"aliases": ["货币资金", "现金及现金等价物"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应收票据及应收账款": {"aliases": ["应收票据及应收账款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "预付款项": {"aliases": ["预付款项"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "存货": {"aliases": ["存货", "存货合计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "流动资产合计": {"aliases": ["流动资产合计", "流动资产"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "长期股权投资": {"aliases": ["长期股权投资"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "投资性房地产": {"aliases": ["投资性房地产"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "固定资产": {"aliases": ["固定资产"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "无形资产": {"aliases": ["无形资产", "无形资产净额"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "非流动资产合计": {"aliases": ["非流动资产合计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "资产总计": {"aliases": ["资产总计", "资产合计", "总资产"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "短期借款": {"aliases": ["短期借款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付票据及应付账款": {"aliases": ["应付票据及应付账款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "流动负债合计": {"aliases": ["流动负债合计", "流动负债"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "长期借款": {"aliases": ["长期借款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "非流动负债合计": {"aliases": ["非流动负债合计", "非流动负债", "t_ncl"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "总负债": {"aliases": ["总负债", "负债合计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "归母股东权益": {"aliases": ["归母股东权益", "归母所有者权益合计", "归属于母公司所有者权益合计", "归属于母公司股东权益", "归属于母公司股东权益合计", "归母权益"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "少数股东权益": {"aliases": ["少数股东权益", "非控股权益"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "股东权益合计": {"aliases": ["股东权益合计", "所有者权益合计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "其他权益工具": {"aliases": ["其他权益工具"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "普通股权益": {"aliases": ["普通股权益", "普通股股东权益", "归属于普通股股东的权益"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "其他权益工具投资": {"aliases": ["其他权益工具投资"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付债券:优先股": {"aliases": ["应付债券:优先股"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "实收资本": {"aliases": ["实收资本", "实收资本(或股本)", "股本"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "期末普通股股数": {"aliases": ["期末普通股股数", "期末普通股股份总数", "发行在外普通股股数", "Ordinary shares in issue", "Number of ordinary shares", "Shares in issue"], "statement": "balance", "timing": "point", "unit": "shares", "sign": 1},
    "每股净资产": {"aliases": ["每股净资产"], "statement": "indicator", "timing": "point", "unit": "per_share", "sign": 1},
    "加权平均净资产收益率": {"aliases": ["加权平均净资产收益率", "净资产收益率"], "statement": "indicator", "timing": "period", "unit": "ratio", "sign": 1},
    "每股面值": {"aliases": ["每股面值"], "statement": "indicator", "timing": "point", "unit": "per_share", "sign": 1},
    "经营活动现金流量净额": {"aliases": ["经营活动现金流量净额", "经营活动现金流净额"], "statement": "cashflow", "timing": "period", "unit": "amount", "sign": 1},
    "折旧与摊销": {"aliases": ["折旧与摊销", "折旧及摊销", "折旧损耗摊销"], "statement": "cashflow", "timing": "period", "unit": "amount", "sign": 1},
    "资本开支": {"aliases": ["资本开支", "资本性支出", "购建固定资产等支付现金", "购买固定资产"], "statement": "cashflow", "timing": "period", "unit": "amount", "sign": -1},
    "期末现金及现金等价物余额": {"aliases": ["期末现金及现金等价物余额"], "statement": "cashflow", "timing": "point", "unit": "amount", "sign": 1},
    "受限现金": {"aliases": ["受限现金"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付债券": {"aliases": ["应付债券"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "一年内到期的非流动负债": {"aliases": ["一年内到期的非流动负债"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "租赁负债": {"aliases": ["租赁负债"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "短期债务及长期债务流动部分": {"aliases": ["短期债务及长期债务流动部分"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "长期债务": {"aliases": ["长期债务"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "债务合计": {"aliases": ["债务合计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "利息费用": {"aliases": ["利息费用"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "利息支出": {"aliases": ["利息支出"], "statement": "income", "timing": "period", "unit": "amount", "sign": -1},
    "应收账款": {"aliases": ["应收账款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应收票据": {"aliases": ["应收票据"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "合同资产": {"aliases": ["合同资产"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付账款": {"aliases": ["应付账款"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付票据": {"aliases": ["应付票据"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "合同负债": {"aliases": ["合同负债"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "应付账款及应计": {"aliases": ["应付账款及应计"], "statement": "balance", "timing": "point", "unit": "amount", "sign": 1},
    "币种": {"aliases": ["币种", "列报币种"], "statement": "meta", "timing": "point", "unit": "text", "sign": 1},
}

# 港美 decode 使用的对照表。别名与目录保持一致，键名沿用解析入口。
INCOME = {
    "营业收入": ["营业总收入", "营业收入"], "毛利": ["毛利润", "营业毛利", "毛利"],
    "销售费用": ["销售费用", "销售及分销费用"], "管理费用": ["管理费用", "一般及行政费用"],
    "研发费用": ["研发费用", "研发开支"], "SG&A": ["销售一般管理费用", "销售及一般管理费用", "SG&A"],
    "营业利润": ["营业利润", "SOPR"], "税前利润": ["税前利润", "利润总额", "除税前溢利"],
    "所得税费用": ["所得税", "所得税费用", "INCOME_TAX"], "净利润": ["净利润"],
    "归母净利润": ["归母净利润"], "少数股东损益": ["少数股东损益", "非控股权益应占利润"],
    "历史加权平均股本_百万股": ["基本加权平均股数", "加权平均普通股股数", "Weighted average shares basic"],
    "财务费用": ["财务费用"], "营业外收入": ["营业外收入"], "营业外支出": ["营业外支出"],
    "其他经营净收益": ["其他经营净收益", "其他经营净收入/费用"],
    "联营公司损益": ["应占联营公司利润及亏损", "应占联营公司损益", "联营公司损益"],
    "优先股股息": ["优先股股息", "优先股股利"],
}
BALANCE = {
    "货币资金": ["现金及现金等价物", "货币资金"], "存货": ["存货合计", "存货"],
    "固定资产": ["固定资产"], "无形资产": ["无形资产净额", "无形资产"],
    "流动资产合计": ["流动资产合计"], "非流动资产合计": ["非流动资产合计"],
    "资产总计": ["资产合计", "资产总计"], "流动负债合计": ["流动负债合计"],
    "非流动负债合计": ["非流动负债合计", "非流动负债", "t_ncl"],
    "总负债": ["负债合计", "总负债"],
    "归母股东权益": ["归母股东权益", "归母所有者权益合计", "归属于母公司所有者权益合计"],
    "少数股东权益": ["少数股东权益", "非控股权益"],
    "股东权益合计": ["股东权益合计", "所有者权益合计"],
}


def aliases_of(name: str) -> list[str]:
    entry = CATALOG.get(name)
    if entry:
        return list(dict.fromkeys([name, *entry["aliases"]]))
    return [name]


def alias_map() -> dict[str, list[str]]:
    return {name: aliases_of(name) for name in CATALOG}


def query_fields() -> list[str]:
    """展开目录中的标准名与别名，稳定去重。"""
    fields: list[str] = []
    for name, entry in CATALOG.items():
        fields.append(name)
        fields.extend(entry["aliases"])
    return list(dict.fromkeys(fields))


def lookup_name(raw: str) -> str | None:
    token = str(raw or "").strip()
    if token in CATALOG:
        return token
    for name, entry in CATALOG.items():
        if token in entry["aliases"]:
            return name
    return None


def supplement_aliases(name: str) -> list[str]:
    return aliases_of(name)
