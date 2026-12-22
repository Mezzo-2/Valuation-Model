"""Fill missing DCF bridge inputs from saved financials and explicit assumptions."""
from __future__ import annotations

from collections import defaultdict

from valuation.methods.dcf.calculate import BRIDGE_KEYS, valuation_date
from valuation.shared.markets import number


def missing_bridge(bridge):
    bridge = bridge or {}
    return [key for key in BRIDGE_KEYS if not number(bridge.get(key)) or bridge[key] < 0]


def complete_bridge(facts, inputs, records=()):
    if not inputs.get('enabled', True) or inputs.get('financial_company'):
        return {}
    bridge = inputs.get('bridge') or {}
    missing = missing_bridge(bridge)
    if not missing:
        return {}

    cutoff = valuation_date(facts).isoformat()
    currency = inputs.get('currency')
    snapshots = defaultdict(dict)
    future_reports = set()
    for row in records:
        report = str(row.get('report_date') or '')[:10]
        published = str(row.get('publish_date') or '')[:10]
        value = row.get('amount_yi')
        if published > cutoff or row.get('availability') == 'published_after_valuation_date':
            future_reports.add(report)
            continue
        if (report and published and report <= published <= cutoff and number(value)
                and row.get('currency') in (None, currency)):
            snapshots[report][row['name']] = value

    annual = []
    for index, period in enumerate(facts['hist_periods']):
        report = (facts.get('report_dates') or {}).get(period) or f'{period[:4]}-12-31'
        if report > cutoff or report in future_reports:
            continue
        annual.append(report)
        for group in ('balance', 'income'):
            for name, values in (facts.get(group) or {}).items():
                if index >= len(values) or not number(values[index]):
                    continue
                note = (facts.get('notes') or {}).get(name, '')
                if values[index] == 0 and '按 0' in str(note):
                    continue
                snapshots[report].setdefault(name, values[index])

    def latest(*names, dates=None, minimum=0):
        for report in sorted(snapshots if dates is None else dates, reverse=True):
            values = snapshots[report]
            for name in names:
                if name in values and (minimum is None or values[name] >= minimum):
                    return values[name], report, name
        return None, cutoff, ''

    def set_estimate(key, value, rationale, *, source='DCF估值假设', as_of=cutoff):
        bridge[key] = value
        estimates[f'bridge.{key}'] = {'kind': 'fallback', 'source': source, 'date': as_of, 'rationale': rationale}

    def use_balance(key, *names):
        value, report, name = latest(*names)
        if value is None:
            return False
        set_estimate(key, value, f'沿用{report}的{name}作为估值日余额。', source='已取得财务数据', as_of=report)
        return True

    estimates = {}
    revenue, revenue_date, _ = latest('营业收入', '营业总收入', dates=annual)
    revenue = revenue or 0.0
    if 'cash' in missing:
        known_deductions = sum(bridge[key] for key in ('restricted_cash', 'operating_cash') if key not in missing)
        if not use_balance('cash', '现金及现金等价物', '货币资金', '期末现金及现金等价物余额'):
            set_estimate('cash', max(revenue * .05, known_deductions),
                         '现金余额按最近年度收入的5%估算，并至少覆盖已给出的现金扣减额。', as_of=revenue_date)
        elif bridge['cash'] < known_deductions:
            estimates['bridge.cash']['rationale'] += '按已给出的现金扣减额上调余额估计。'
            bridge['cash'] = known_deductions
    if 'restricted_cash' in missing:
        value, report, _ = latest('受限现金', '受限资金')
        available = bridge['cash'] - (bridge['operating_cash'] if 'operating_cash' not in missing else 0.0)
        if value is None:
            set_estimate('restricted_cash', 0.0, '缺少单列受限现金的依据，暂按零额外扣减。')
        else:
            set_estimate('restricted_cash', min(value, max(0.0, available)), '参考已取得的受限现金余额，以可扣减现金为上限。',
                         source='已取得财务数据', as_of=report)
    if 'operating_cash' in missing:
        ebit, _, _ = latest('息税前利润', '营业利润', dates=[revenue_date], minimum=None)
        yearly_cost = max(0.0, revenue - ebit) if ebit is not None else revenue
        available = max(0.0, bridge['cash'] - bridge['restricted_cash'])
        set_estimate('operating_cash', min(yearly_cost * 30 / 365, available),
                     '最低经营现金按约30天的历史经营成本估算，缺经营利润时按收入估算，以可用现金为上限。', as_of=revenue_date)

    if 'debt' in missing:
        # Combine only same-period current and non-current borrowing figures.
        for values in snapshots.values():
            short = values.get('短期债务及长期债务流动部分', values.get('短期借款'))
            long = values.get('长期债务', values.get('长期借款'))
            if number(short) and number(long) and min(short, long) >= 0:
                values['同期期末借款合计'] = short + long
        if not use_balance('debt', '债务合计', '同期期末借款合计'):
            partial, partial_date, partial_name = latest('短期债务及长期债务流动部分', '长期债务', '短期借款', '长期借款')
            interest, interest_date, _ = latest('利息费用', '利息支出', dates=annual, minimum=None)
            liabilities, liabilities_date, _ = latest('总负债', '负债合计')
            cost = inputs.get('capital_cost') or {}
            kd = cost.get('debt_cost')
            if cost.get('kd_mode') == 'spread':
                rf, spread = cost.get('risk_free_rate'), cost.get('credit_spread')
                kd = rf + spread if number(rf) and number(spread) else None
            if interest and number(kd) and kd > 0 and number(abs(interest) / kd):
                value = abs(interest) / kd
                set_estimate('debt', min(value, liabilities) if liabilities is not None else value,
                             f'年度利息支出{abs(interest):.4g}亿÷税前债务成本{kd:.2%}，有总负债时以其为上限。',
                             source='利息支出与DCF债务成本', as_of=interest_date)
            elif liabilities is not None:
                set_estimate('debt', liabilities * .20, '债务明细及利息支出不可用，假设最近一期总负债的20%为有息债务。',
                             as_of=liabilities_date)
            else:
                set_estimate('debt', revenue * .10, '负债及利息数据不可用，按最近年度收入的10%估算有息债务。', as_of=revenue_date)
            if partial is not None and bridge['debt'] < partial:
                set_estimate('debt', partial, f'估算值低于{partial_date}已披露的{partial_name}，以该借款分项为下限。',
                             source='已取得财务数据', as_of=partial_date)

    for key, reason in (
        ('non_operating_assets', '缺少可独立估值的非经营资产依据，暂不单独加回。'),
        ('minority', '缺少单列非控股权益余额，暂按零额外扣减。'),
        ('other_claims', '缺少需单独扣除的其他权益索取权依据，暂按零额外扣减。'),
    ):
        if key in missing and not (key == 'minority' and use_balance(key, '少数股东权益', '非控股权益')):
            set_estimate(key, 0.0, reason)

    inputs['bridge'] = bridge
    inputs['evidence'] = {**(inputs.get('evidence') or {}), **estimates}
    inputs['open_gaps'] = [gap for gap in inputs.get('open_gaps') or [] if not any(path in gap for path in estimates)]
    return estimates
