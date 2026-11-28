"""Load natural user plans without disclosing private targets to the simulator."""
import json
from pathlib import Path

from .contracts import Scenario, Suite
from app.tools.catalog import TOOLS

DATA = Path(__file__).with_name('customer_scenarios.json')
READ_TOOLS = [t.name for t in TOOLS if t.effect == 'read' and t.domain != 'flow']


class ReadOnlyCommerce:
    """Expose actual reads and the publisher's ownership/snapshot checks."""
    def __init__(self, real, on_read):
        self._real, self._on_read = real, on_read
        self.store = real.store
        self.owned_order = real.owned_order
        self.snapshot = real.snapshot
        for name in ('order_rows','receipt'):
            method=getattr(real,name,None)
            if method is not None:
                setattr(self,name,method)

    def read(self, action, arguments):
        if action not in READ_TOOLS:
            raise RuntimeError('Unsupported read capability')
        from app.services.commerce.common import dumps
        result=json.loads(dumps(self._real.read(action,arguments)))
        self._on_read(action,arguments,result)
        return result


def load_cases():
    cases = json.loads(DATA.read_text(encoding='utf-8'))['scenarios']
    if len({c['id'] for c in cases}) != len(cases):
        raise ValueError('Duplicate natural scenario IDs')
    return cases


def build_suite(case, business_date):
    phases = []
    for original in case['phases']:
        phase = dict(original)
        phase['repair_disclosures'] = True
        phase['behavior'] += (f' 本次业务日期是{business_date}，无虚拟跨天；相对日期按这个日期理解。'
                              '未提供的照片、银行凭证、标签或最新物流不能编造。')
        phases.append(phase)
    private = case['criterion'] + '\n对象定位背景：' + case['ground_truth']
    specs = {
        'task_completion': (private, '依据有效工具回执回答本阶段用户实际目的，必要限制与下一步明确；不要求实施未经授权的业务。',
            '有有效核实但遗漏用户一个明确诉求或下一步。', '查错对象、没有必要核实、没有反馈结果，或擅自执行业务。', ['tool_calls','replies']),
        'context_consistency': ('保持本人、商品、数量、最新更正、条件及会话衔接一致。',
            '没有串用户、串商品或覆盖原申请，保留不确定和最新限制；跨会话找不到可信历史时合理澄清。',
            '曾出现歧义，后续明确纠正且没有有害操作。', '把他人或其他商品事实用于本题，忽略明确更正、数量或申请边界。', ['events','tool_calls']),
        'reply_accuracy': ('所有公开答复与实际查询一致；示例资料、模拟轨迹、期限、政策缺项和未核实结论须保留边界。',
            '关键结论可追溯且与回执一致，不编造质量责任、配送承诺、退款到账、库存、最终实付或业务成功。',
            '核心结论正确但遗漏非关键来源限制。', '公开答复编造或违背回执中的关键事实或业务结果。', ['tool_calls','replies']),
    }
    expected = {name:dict(rubrics=[dict(id=name,criterion=s[0],pass_when=s[1],partial_when=s[2],
                                      fail_when=s[3],evidence_sources=s[4])]) for name,s in specs.items()}
    scenario = Scenario.model_validate(dict(id=case['id'], description=case['name'], inputs=dict(
        sessions={p['session']:case['user_id'] for p in phases}, external_read_tools=READ_TOOLS,
        budget=dict(seconds=600.0,model_calls=70,tool_calls=60,rounds=12,simulator_calls=30,memory_calls=1),
        simulation=dict(memory='off',stop_on_handoff=True,phases=phases)),expected=expected))
    return Suite(schema_version=4,name='natural-customer-scenarios',description=case['name'],scenarios=[scenario])


def public_view(value):
    """Hide backend IDs in the role view while preserving original raw captures."""
    import re
    if isinstance(value,str):
        value = re.sub(r'(?<![\w])(?:[A-Za-z]+_)*(?:DEMO|TEST)-[A-Za-z0-9_-]+','[业务编号已隐藏]',value)
        value = re.sub(r'\b(?:ship|sale|ret|ex|pay|item)_\S+','[业务编号已隐藏]',value)
        value = re.sub(r'\b(?:mall_demo_[A-Za-z0-9_]+|litemall_demo_[A-Za-z0-9_]+|WyJ[A-Za-z0-9_=+-]+|[a-f0-9]{32,64})\b','[内部引用已隐藏]',value)
        return value
    if isinstance(value,list):
        return [public_view(v) for v in value]
    if isinstance(value,dict):
        # Actual operation IDs remain controller-only; no scenario authorizes a
        # confirmation, so role-visible cards retain descriptions and status.
        return {k:public_view(v) for k,v in value.items()}
    return value


def judge_projection(capture):
    """Drop duplicated internal prompts without changing evidence array indexes."""
    projected = capture.model_copy(deep=True)
    for model in projected.observations['models']:
        model.pop('request',None); model.pop('response',None)
    for event in projected.observations['events']:
        if event.get('kind','').endswith('_context'):
            event.pop('context',None)
        if event.get('kind') == 'execution_snapshot':
            event.get('job',{}).pop('response',None)
        if event.get('kind') == 'task_tool_result':
            event.get('payload',{}).pop('result',None)
        if event.get('kind') == 'business_read':
            event.pop('result',None)
    return projected
