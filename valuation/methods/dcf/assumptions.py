"""完整DCF分析师；Capex为默认检索重点，其余参数轻量整合。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext

from valuation.methods.dcf.bridge import complete_bridge, missing_bridge
from valuation.methods.dcf.calculate import validate_inputs, valuation_date
from valuation.methods.dcf.fetch import bridge_disclosures, historical_cashflow
from valuation.shared.env import build_chat_model
from valuation.shared.io import dump_json, load_json
from valuation.forecast.corporate.operating import operating_from_spec


class DcfDraft(BaseModel):
    cashflow: dict[str, dict[str, float | None]]
    terminal: dict[str, float | None]
    capital_cost: dict
    bridge: dict[str, float | None] | None = None
    period_end_dates: dict[str, str]
    financial_company: bool = False
    evidence: dict[str, dict[str, str]] = Field(default_factory=dict, description='可沿用原来源；其他参数的详细理由选填')
    capex_note: str = Field(description='简短说明三年及稳态Capex取值、主要投入和范围；无明确计划时注明估计')
    capex_sources: list[str] = Field(default_factory=list, description='实际展开读取的来源ref；未查到直接材料时可为空，不虚构引用')
    rationale: str = Field(default='', description='完整DCF的简短整体判断，其他参数不逐项写长依据')
    open_gaps: list[str] = Field(default_factory=list)


@dataclass
class DcfDeps:
    company: str
    as_of: str
    search: Callable | None = None
    max_searches: int = 3
    max_reads: int = 4
    queries: list[dict] = field(default_factory=list)
    hits: list[dict] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


agent = Agent(output_type=DcfDraft, deps_type=DcfDeps, retries=1, instructions="""你是负责 DCF 交叉验证的金融分析师。请基于已锁定的三年经营预测及系统提供的历史基线，确定自由现金流（FCFF）、资本成本（WACC）、永续稳态及现金债务桥接参数；程序负责计算价格。

【工作重点与分工】
1. 重点研究 Capex：使用 search_capex 检索公司资本开支计划、产能/算力扩张项目（必要时用 read_source 展开原文），材料足够即停。确定三年显性期及稳态的 Capex/收入比例，在 capex_note 中简明说明投向与范围（无明确计划时注明按历史估计）；capex_sources 仅列实际展开过的 ref。
2. 其余参数轻量整合：D&A 比例、营运资本（NWC）增量比例、有效税率、WACC（risk_free_rate、beta、erp、tax_shield_rate、kd_mode=spread/direct 及 credit_spread/debt_cost）及 7 项价值桥接（cash、restricted_cash、operating_cash、non_operating_assets、debt、minority、other_claims）参考 historical_cashflow 与预填基线轻量整合。有可靠基线优先沿用，仅在存在明确结构变化时微调，无需逐项反复补搜。

【关键财务约束】
1. 统一口径：金额均为报表币种亿元，比率均为小数。cashflow 每年须含 da_ratio、capex_ratio、nwc_ratio、tax_rate、ebit_adjustment；terminal 须含 growth、ebit_margin、tax_rate、da_ratio、capex_ratio、nwc_ratio。
2. 现金流与 WACC：Capex 投入为正数，不重复扣除资本化研发或租赁；经营税率与债务税盾分开设置，Rf 和 Beta 优先沿用提供值，WACC 须严格大于永续增长率 g（三年比率可相同，不刻意制造波动）。
3. 价值桥接：7 项均须给数值，优先采用估值日前最近一期已披露的货币资金、受限现金、有息借款（流动+非流动借款，不含无息经营负债）及少数股东权益；无单独依据的非经营资产或其他索取权可设为 0，并在 evidence 中按 bridge.字段名 记录 source、date、rationale（推算项标 kind=estimate）。多地上市直接沿用归属地行情与总股本，金融企业标记 financial_company=true。
4. 独立定位：DCF 用于与 PE 主估值交叉验证，请以客观财务假设独立计算，不为向 PE 靠拢人为调节参数；rationale 用简短中文概括核心驱动与限制即可，不复述字段名。""")


def _before_cutoff(hit, cutoff):
    raw = str(hit.get('date') or '')[:10]
    try:
        return date.fromisoformat(raw) <= date.fromisoformat(cutoff)
    except ValueError:
        return False


@agent.tool
def search_capex(ctx: RunContext[DcfDeps], query: str,
                 source_type: Literal['announcement', 'domestic_report', 'foreign_report'] = 'domestic_report') -> str:
    """检索公司Capex计划和投入信息；结果包含可展开的ref。"""
    deps = ctx.deps
    if deps.search is None or len(deps.queries) >= deps.max_searches:
        return '本轮检索已结束，请根据已有材料完成完整DCF。'
    query_id = f'capex_{len(deps.queries) + 1}'
    deps.queries.append({'id': query_id, 'query': query, 'source_type': source_type})
    try:
        hits = deps.search(query, source_type, query_id)
    except Exception as exc:
        deps.errors.append(f'{query_id}: {type(exc).__name__}')
        return '本次检索失败，可换资料类型或根据已有材料估计，不编造来源。'
    view = []
    for hit in hits:
        if not _before_cutoff(hit, deps.as_of):
            continue
        text = str(hit.get('snippet') or '')
        if not text:
            continue
        if any(h.get('snippet') == text for h in deps.hits):
            continue
        item = {**hit, 'ref': f'{query_id}:{len(view)+1}'}
        deps.hits.append(item)
        view.append({k: item.get(k) for k in ('ref', 'title', 'institution', 'date')})
        view[-1]['peek'] = text[:1000]
    deps.queries[-1]['eligible_hits'] = len(view)
    return json.dumps(view, ensure_ascii=False) if view else '没有新增的估值日前可用材料，可换关键词或按已有信息估计。'


@agent.tool
def read_source(ctx: RunContext[DcfDeps], ref: str, offset: int = 0) -> str:
    """展开搜索命中的原文；长片段可用next_offset续读。"""
    deps = ctx.deps
    if len(deps.reads) >= deps.max_reads:
        return '本轮展开已结束，根据已读材料完成估值。'
    hit = next((h for h in deps.hits if h['ref'] == ref), None)
    if hit is None:
        return '未找到该ref，请使用实际搜索返回的ref。'
    deps.reads.append(ref)
    text = hit['snippet']
    start = max(0, offset)
    end = min(len(text), start + 7000)
    return json.dumps({**{k: hit.get(k) for k in ('ref', 'title', 'institution', 'date', 'url', 'pointer')},
                       'text': text[start:end], 'next_offset': end if end < len(text) else None}, ensure_ascii=False)


def _searcher(mcp, facts, log_dir):
    from valuation.research.agent_tools import _items, _biz_date

    def search(query, source_type, query_id):
        if source_type != 'announcement':
            args = {'query': query, 'filterImage': True, 'contentTypes': [source_type], 'topK': 6,
                    'start_time': f"{int(facts['hist_periods'][-1][:4])-1}-01-01"}
            dump_json(log_dir / f'{query_id}_request.json', args)
            raw = mcp.search_comein_resource(**args)
            dump_json(log_dir / f'{query_id}_response.json', raw)
            # 收入拆分检索器会过滤公司级财务预测表；Capex研究保留这些表格。
            return [{'title': h.get('title'), 'date': _biz_date(h.get('businessTime'))[:10],
                     'institution': h.get('institutionName') or h.get('author'),
                     'url': h.get('url') or h.get('displayUrl'),
                     'snippet': h.get('chunkText') or h.get('viewpoint') or h.get('mainText') or ''}
                    for h in _items(raw) if isinstance(h, dict)]
        from valuation.methods.dcf.fetch import canonical_code
        args = {'fullCode': canonical_code(facts.get('full_code') or facts['ticker']),
                'query': query, 'topK': 4}
        dump_json(log_dir / f'{query_id}_request.json', args)
        raw = mcp.call('searchAnnouncementReport', args)
        dump_json(log_dir / f'{query_id}_response.json', raw)
        return [{'title': h.get('title'), 'date': _biz_date(h.get('businessTime') or h.get('publishDate'))[:10],
                 'institution': facts['company'], 'url': h.get('url'), 'pointer': h.get('locations'),
                 'snippet': h.get('chunkText') or h.get('viewpoint') or ''}
                for h in raw if isinstance(h, dict)] if isinstance(raw, list) else []
    return search


def _existing_context(run_dir):
    if run_dir is None:
        return {}
    root = Path(run_dir)
    context = {}
    for name in ('dcf_inputs.json', 'research_dossier.md'):
        path = root / ('deliverables' if name == 'research_dossier.md' else '') / name
        if path.is_file():
            context[name] = load_json(path) if path.suffix == '.json' else path.read_text(encoding='utf-8')[:12000]
    return context


def _source_errors(draft, deps):
    refs = set(deps.reads)
    errors = [f'Capex来源{ref}没有实际展开，请展开或删除该引用' for ref in draft.get('capex_sources', []) if ref not in refs]
    if not draft.get('capex_note', '').strip():
        errors.append('请简短说明Capex取值；没有直接计划时说明按历史估计')
    return errors


def propose(spec, collected, *, mcp=None, run_dir=None, model=None, use_previous=True):
    facts = spec['facts']
    all_records = collected.get('financial_records') or []
    records = [row for row in all_records
               if row.get('availability') != 'published_after_valuation_date']
    calibration = historical_cashflow(facts, records)
    revenue, pnl = operating_from_spec(spec)
    beta = dict(collected.get('beta') or {})
    beta.pop('pairs', None)
    log_dir = Path(run_dir) / 'evidence' / 'dcf' if run_dir is not None else None
    deps = DcfDeps(facts['company'], valuation_date(facts).isoformat(),
                   _searcher(mcp, facts, log_dir) if mcp is not None and log_dir is not None else None)
    baseline_inputs = {'bridge': {}, 'evidence': {}, 'open_gaps': [], 'valuation_date': deps.as_of}
    complete_bridge(facts, baseline_inputs, all_records)
    package = {'facts': {k: v for k, v in facts.items() if k != 'statement_rows'},
               'forecast': {p: {'revenue': revenue[p], 'ebit': pnl[p]['ebit']} for p in facts['forecast_periods']},
               'collected': {**collected, 'beta': beta, 'financial_records': records,
                             'historical_cashflow': calibration}, 'cost': spec['cost'],
               'baseline_bridge': {'bridge': baseline_inputs['bridge'], 'evidence': baseline_inputs['evidence']},
               'existing': _existing_context(run_dir) if use_previous else {}}
    prompt = '负责完整DCF，重点补搜Capex，其余参数轻量整合。资料截止日以行情估值日为准。\n' + json.dumps(package, ensure_ascii=False)
    chat = model or build_chat_model()
    result = agent.run_sync(prompt, deps=deps, model=chat)
    draft = result.output.model_dump()
    inputs = {**draft, 'version': 2, 'enabled': True, 'company': facts['company'], 'ticker': facts['ticker'],
              'currency': collected['currency'], 'valuation_date': deps.as_of}
    errors = validate_inputs(spec, inputs) + _source_errors(draft, deps)
    if deps.search is not None and not deps.queries:
        errors.append('本轮尚未检索Capex，请进行一次针对性检索后完成DCF')
    if errors:
        missing = missing_bridge(draft['bridge'])
        bridge_context = ''
        if missing and not draft['financial_company']:
            docs = (bridge_disclosures(facts, records, missing, mcp, log_dir)
                    if mcp is not None and log_dir is not None else [])
            bridge_context = ('\n待补的价值桥接项目：' + json.dumps(missing, ensure_ascii=False)
                              + '\n补查的财报余额附注：' + json.dumps(docs, ensure_ascii=False)
                              + '\n核对报告期、披露日、币种与口径。能取披露余额时直接采用。'
                                '估值日无新报表时可以沿用最近有据可查的余额，并写明出处及估计依据。'
                                '仍缺直接披露时，根据历史余额、利息支出或经营规模估算，说明公式及取值依据。'
                                '最低经营现金按资金周转及营运规模给出数值假设。'
                                '没有证据支持单独加回非经营资产或扣减其他索取权时，可明确假设该调整为0。'
                                '更新已解决事项的 open_gaps 和 rationale。')
        try:
            result = agent.run_sync(prompt + '\n已有草稿：' + json.dumps(inputs, ensure_ascii=False) +
                                    '\n请仅修正：' + '；'.join(errors) + bridge_context, deps=deps, model=chat)
        except Exception as exc:
            deps.errors.append(f'DCF草稿修正失败：{type(exc).__name__}')
        else:
            revised = result.output.model_dump()
            revised['bridge'] = revised['bridge'] or {}
            for key in missing_bridge(revised['bridge']):
                if key in missing:
                    continue
                revised['bridge'][key] = draft['bridge'][key]
                path = f'bridge.{key}'
                if path in draft['evidence']:
                    revised['evidence'][path] = draft['evidence'][path]
            draft = revised
            inputs.update(draft)
    complete_bridge(facts, inputs, all_records)
    final_errors = _source_errors(draft, deps)
    if deps.search is not None and not deps.queries:
        final_errors.append('Capex检索尚未执行，本轮仅采用已有材料估计')
    if final_errors:
        inputs['open_gaps'] = list(dict.fromkeys(inputs.get('open_gaps', []) + final_errors))
        inputs['capex_sources'] = [r for r in inputs.get('capex_sources', []) if r in deps.reads]
    inputs['capex_references'] = [{k: hit.get(k) for k in ('ref', 'title', 'date', 'institution', 'url')}
                                  for hit in deps.hits if hit['ref'] in inputs.get('capex_sources', [])]
    inputs['historical_cashflow'] = calibration
    if log_dir is not None:
        dump_json(log_dir / 'capex_search.json', {'queries': deps.queries, 'hits': deps.hits,
                                                'reads': deps.reads, 'errors': deps.errors})
        (log_dir / 'analyst_messages.json').write_text(result.all_messages_json().decode(), encoding='utf-8')
    return inputs
