import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from valuation.methods.dcf.assumptions import DcfDeps, search_capex, read_source, propose, _searcher, _source_errors
from valuation.methods.dcf.calculate import calculate_dcf
from valuation.methods.dcf.fetch import historical_cashflow
from valuation.methods.dcf.write import run_dcf
from valuation.shared.io import dump_json, load_json
from valuation.tests.test_dcf import case


class DcfAnalystTests(unittest.TestCase):
    def test_search_cutoff_and_readable_references(self):
        search = Mock(return_value=[
            dict(title='可用计划',date='2025-08-01',snippet='明年投入10亿元'),
            dict(title='未来报告',date='2026-08-01',snippet='不能进入基准'),
            dict(title='无日期',snippet='不能确认时点')])
        deps = DcfDeps('样例','2025-09-27',search,max_searches=1)
        ctx = SimpleNamespace(deps=deps)
        hits = json.loads(search_capex(ctx,'资本开支'))
        self.assertEqual([h['title'] for h in hits],['可用计划'])
        ref = hits[0]['ref']
        self.assertTrue(_source_errors({'capex_note':'按计划估计','capex_sources':[ref]},deps))
        self.assertIn('10亿元',read_source(ctx,ref))
        self.assertEqual(_source_errors({'capex_note':'按计划估计','capex_sources':[ref]},deps),[])
        search_capex(ctx,'再次查询')
        self.assertEqual(search.call_count,1)

    def test_one_agent_searches_capex_and_outputs_complete_dcf_without_per_field_reasons(self):
        spec, inputs = case()
        hits = [dict(title='资本开支计划',date='2025-08-01',snippet='投入计划支持收入的7%')]
        search = Mock(return_value=hits)
        turns=[]
        def respond(messages,info):
            turns.append(messages)
            if len(turns)==1:
                prompt = next(part.content for message in messages for part in message.parts if isinstance(part,UserPromptPart))
                package = json.loads(prompt.split('\n',1)[1])
                self.assertEqual(package['collected']['historical_cashflow']['2025A']['da_ratio'],.04)
                self.assertEqual(package['collected']['historical_cashflow']['2025A']['capex_ratio'],.06)
                return ModelResponse(parts=[ToolCallPart('search_capex',{'query':'样例Capex'})])
            if len(turns)==2:
                return ModelResponse(parts=[ToolCallPart('read_source',{'ref':'capex_1:1'})])
            draft={k:inputs[k] for k in ('cashflow','terminal','capital_cost','bridge','period_end_dates')}
            draft['cashflow']={p:{**v,'capex_ratio':.07} for p,v in inputs['cashflow'].items()}
            draft.update(capex_note='按投入计划预测三年Capex，稳态沿用正常化比例。',capex_sources=['capex_1:1'])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,draft)])
        with TemporaryDirectory() as tmp, patch('valuation.methods.dcf.assumptions._searcher',return_value=search):
            collected = {'currency':spec['facts']['currency'], 'financial_records':[
                dict(period='2025Q4',name='折旧与摊销',amount_yi=4),
                dict(period='2025Q4',name='购建固定资产等支付现金',amount_yi=6)]}
            result=propose(spec,collected,mcp=object(),run_dir=Path(tmp),model=FunctionModel(respond))
            self.assertEqual(len(turns),3)
            self.assertEqual(result['evidence'],{})
            self.assertEqual(result['capital_cost'],inputs['capital_cost'])
            self.assertEqual(result['terminal'],inputs['terminal'])
            self.assertEqual(result['bridge'],inputs['bridge'])
            self.assertTrue(all(v['capex_ratio']==.07 for v in result['cashflow'].values()))
            self.assertEqual(result['capex_references'][0]['title'],'资本开支计划')
            self.assertTrue((Path(tmp)/'evidence/dcf/capex_search.json').is_file())

    def test_capex_research_retains_company_financial_forecast_tables(self):
        mcp=Mock()
        table='<table>营业收入 资本开支 销售费用 管理费用 研发费用 资产总计</table>'
        mcp.search_comein_resource.return_value=[dict(title='盈利预测表',businessTime='2025-08-01',chunkText=table)]
        spec,_=case()
        with TemporaryDirectory() as tmp:
            hits=_searcher(mcp,spec['facts'],Path(tmp))('Capex','domestic_report','capex_1')
        self.assertEqual(hits[0]['snippet'],table)
        self.assertEqual(mcp.search_comein_resource.call_args.kwargs['contentTypes'],['domestic_report'])

    def test_missing_debt_uses_recent_balance_sheet_in_retry(self):
        spec, inputs = case()
        mcp = Mock()
        mcp.call.side_effect = [
            [dict(title='中期业绩公告', businessTime='2025-08-20', chunkText='流动借款2亿元，非流动借款3亿元'),
             dict(title='估值日后发布的公告', businessTime='2025-10-02', chunkText='后续借款余额99亿元')],
            [],
        ]
        records = [
            dict(period='2025Q4', report_date='2025-12-31', publish_date='2026-03-20',
                 availability='published_after_valuation_date', name='债务合计', amount_yi=999),
            dict(period='2025Q2', report_date='2025-06-30', publish_date='2025-08-20',
                 availability='available', name='营业收入', amount_yi=40),
            dict(period='2024Q4', report_date='2024-12-31', publish_date='2025-03-20',
                 availability='available', name='营业收入', amount_yi=80),
        ]
        drafts = []

        def respond(messages, info):
            prompt = next(part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart))
            draft = {key: inputs[key] for key in ('cashflow', 'terminal', 'capital_cost', 'period_end_dates')}
            draft.update(bridge=dict(inputs['bridge']), capex_note='根据历史投入估计。')
            if drafts:
                self.assertIn('流动借款2亿元，非流动借款3亿元', prompt)
                self.assertNotIn('后续借款余额99亿元', prompt)
                draft['bridge']['cash'] = None  # 修正债务时也应保留首轮有效现金。
                draft['evidence'] = {'bridge.debt': {'source': '中期业绩公告', 'date': '2025-06-30',
                                                     'rationale': '沿用期末借款合计2+3亿元'}}
            else:
                draft['bridge']['debt'] = None
                package = json.loads(prompt.split('\n', 1)[1])
                self.assertEqual(package['collected']['financial_records'], records[1:])
            drafts.append(draft)
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

        with TemporaryDirectory() as tmp:
            result = propose(spec, {'currency': inputs['currency'], 'financial_records': records},
                             mcp=mcp, run_dir=Path(tmp), model=FunctionModel(respond))
            self.assertTrue((Path(tmp) / 'evidence/dcf/bridge_1_response.json').is_file())
        self.assertEqual(len(drafts), 2)
        self.assertEqual([call.args[1]['labelList'] for call in mcp.call.call_args_list], ['2025S1', '2024A'])
        self.assertEqual(result['bridge']['debt'], 5)
        self.assertEqual(result['bridge']['cash'], inputs['bridge']['cash'])
        self.assertEqual(result['evidence']['bridge.debt']['source'], '中期业绩公告')
        self.assertEqual(calculate_dcf(spec, result)['status'], 'estimated')

    def test_empty_search_and_failed_revision_still_complete_bridge(self):
        spec, inputs = case()
        facts = spec['facts']
        facts['balance']['总负债'] = [40, 45, 50]
        mcp = Mock()
        mcp.call.return_value = []
        draft = {key: inputs[key] for key in ('cashflow', 'terminal', 'capital_cost', 'period_end_dates')}
        draft.update(bridge=None, capex_note='根据历史估计。', open_gaps=['bridge.debt未找到', 'Capex按历史估计'])
        turns = []

        def respond(messages, info):
            turns.append(messages)
            if len(turns) > 1:
                raise RuntimeError('模型修正请求失败')
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

        with TemporaryDirectory() as tmp:
            result = propose(spec, {'currency': inputs['currency']}, mcp=mcp, run_dir=Path(tmp), model=FunctionModel(respond))
            log = load_json(Path(tmp) / 'evidence/dcf/capex_search.json')
            self.assertIn('DCF草稿修正失败：RuntimeError', log['errors'])
        self.assertEqual(len(turns), 2)
        self.assertEqual(result['bridge'], dict(cash=5., restricted_cash=0., operating_cash=55 * 30 / 365,
                                               non_operating_assets=0., debt=10., minority=0., other_claims=0.))
        self.assertNotIn('bridge.debt未找到', result['open_gaps'])
        self.assertIn('Capex按历史估计', result['open_gaps'])
        self.assertIn('总负债的20%', result['evidence']['bridge.debt']['rationale'])
        calculated = calculate_dcf(spec, result)
        self.assertEqual(calculated['status'], 'estimated')
        self.assertTrue(any('价值桥接含估算值' in warning for warning in calculated['warnings']))

    def test_saved_inputs_reuse_annual_interest_when_borrowings_are_missing(self):
        spec, inputs = case()
        inputs['bridge']['debt'] = None
        records = [
            dict(name='利息支出', amount_yi=1, report_date='2024-09-27', publish_date='2024-11-30'),
            dict(name='债务合计', amount_yi=100, report_date='2025-09-27', publish_date='2025-11-30'),
        ]
        with TemporaryDirectory() as tmp, patch('valuation.methods.corporate_spec.load_spec', return_value=spec):
            run = Path(tmp)
            path = run / 'dcf_inputs.json'
            dump_json(path, inputs)
            dump_json(run / 'evidence/dcf/collected.json', {'financial_records': records})
            result = run_dcf(run)
            saved = load_json(path)
        self.assertEqual(result['status'], 'estimated')
        self.assertEqual(saved['bridge'], {**inputs['bridge'], 'debt': 20})
        self.assertEqual(saved['evidence']['bridge.debt']['date'], '2024-09-27')

    def test_historical_capex_normalizes_only_identified_cash_outflow(self):
        records=[dict(period='2025Q4',name='购买固定资产',amount_yi=-10),
                 dict(period='2025Q4',name='折旧与摊销',amount_yi=4),
                 dict(period='2026Q3',name='购买固定资产',amount_yi=-20)]
        result=historical_cashflow({'hist_periods':['2025A']},records)
        self.assertEqual(result,{'2025A':{'capex':10,'da':4}})

    def test_historical_ratios_use_reported_revenue_without_constructing_onwc(self):
        records = [dict(period='2025Q4',name='折旧与摊销',amount_yi=4),
                   dict(period='2025Q4',name='购建固定资产等支付现金',amount_yi=0),
                   dict(period='2025Q4',name='应收账款',amount_yi=99)]
        facts = {'hist_periods':['2025A'], 'income':{'营业收入':[100]}}
        result = historical_cashflow(facts, records)
        self.assertEqual(result, {'2025A':{'da':4,'da_ratio':.04,'capex':0,'capex_ratio':0}})
        facts['income']['营业收入'] = [0]
        self.assertEqual(historical_cashflow(facts, records), {'2025A':{'da':4,'capex':0}})


if __name__=='__main__': unittest.main()
