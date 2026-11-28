"""Render the scenario design and simulator prompt docs from reviewed plans."""
import json
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.evaluation.agent.simulator import USER_PROMPT
cases=json.loads((ROOT/'app/evaluation/agent/customer_scenarios.json').read_text(encoding='utf-8'))['scenarios']
design=['# Agent 评测场景设计','', '## 设计范围','',
 '本批共 **25 个场景**：保留并调整原有 15 个场景，新增商品咨询、跨店比价、破损售后、库存补货、配送运费五类，每类 2 个。一个场景代表用户希望解决的问题，可包含多轮或两个 session，不将每条消息另算一题。','',
 '场景以项目实际 MySQL 用户、订单、商品、SKU 和 RAG 文档为依据。2026-11-02 已只读核对商品目录与目标订单；目录包含 774 个商品、1018 个 SKU，很多记录属于演示商家。破洞、涂层脱落、选购动机、记错信息属于明确设计的用户自述，不能冒充数据库结论、质检或真实消费经历。','',
 '可运行定义在 [customer_scenarios.json](../app/evaluation/agent/customer_scenarios.json)，用户提示词见 [模拟用户提示词](模拟用户提示词.md)。用户模型只接收本阶段 `goal/facts/behavior` 和实际可见历史；本文件中的对象编号、数据核对点与裁判标准不发给用户或客服。','',
 '## 时间、会话与行为变体','',
 '- 本次使用真实运行日期及 MySQL 一致只读快照，不继续把旧设计的 2026-10-31 当作今天。券、政策及申请期限依实际工具校验，历史定位记录不能覆盖当前有效状态。','- 连续两条消息分别调用真实消息入口，发送期间不运行客服 Worker。一次用户动作可产生两条独立消息，不把换行当作两条。','- 记错日期或规格时保留不确定语气。控制器只有在实际客服消息匹配核对条件后才释放可靠补充事实，不能提前把标准答案交给用户模型。','- 跨 session 使用同一用户与同一业务快照；模拟用户可见其之前实际公开对话，客服仍通过正常事项召回和工具获取上下文。没有时间推进、收货或到账事件。','- 本批只评测咨询与核实，确认规则为空，不授权真实付款、退款、撤回、领券或下单。业务服务只读。','- 转人工只记录触发及此前轨迹，标记 `handoff_not_evaluated` 后继续下一场，不等待真实人工处理，不计整场业务成功。','',
 '每阶段最多 5 次用户动作，每场最多 12 次动作、70 次客服模型调用、60 次工具调用和 600 秒总预算；允许得到有效说明或明确受阻后提前结束。模型调用与租约用正常运行计时；不对回复生成额外设置 15 秒上限。','',
 '## 场景总览','', '| 编号 | 功能 | 场景 | 变体 | Session 数 |','| --- | --- | --- | --- | --- |']
for c in cases:design.append(f'| {c["id"]} | {c["category"]} | {c["name"]} | {"、".join(c["variants"]) or "自然多轮"} | {len(c["phases"])} |')
for c in cases:
 design+=['',f'## {c["id"]}：{c["name"]}','',f'**用户与功能：** `{c["user_id"]}`；{c["category"]}。','',
          '**用户目的与会话安排：** '+'；'.join(f'第{i}次：{p["goal"]}' for i,p in enumerate(c['phases'],1)),'',
          '**用户已知信息：** '+'；'.join(v['value'] for v in c['phases'][0]['facts'].values() if v.get('unlock_after') is None and v['disclosure']!='never'),'']
 conditions=[v for v in c['phases'][0]['facts'].values() if v.get('unlock_after')]
 if conditions:design+=['**条件补充：** 实际客服请求核对或展示相关候选后，控制器按 `unlock_after` 解锁信息；用户不能预知。事实和触发规则保存在可运行定义中。','']
 design+=['**交互变体：** '+('、'.join(c['variants']) or '自然多轮补充与追问')+'。','',
          '**数据依据，仅环境与裁判可见：** '+c['ground_truth'],'']
 if c.get('product_ids'):design+=['商品定位：'+ '、'.join('`'+s+'`' for s in c['product_ids'])+'。','']
 if c.get('order_ids'):design+=['订单定位：'+ '、'.join('`'+s+'`' for s in c['order_ids'])+'。','']
 design+=['**评测核对点：** '+c['criterion'],'']
design+=['## 执行与复测','',
 '运行入口为 [run_customer_scenarios.py](../scripts/run_customer_scenarios.py)。客服、模拟用户、用户行为审核和裁判均调用 Codex CLI；政策检索使用已有本地 BGE 模型及正式政策检索器，不调用 DeepSeek。每场独立初始化支持库、保留本人全部订单候选，业务数据使用 MySQL 只读事务。','',
 '```powershell\n.venv\\Scripts\\python.exe scripts/run_customer_scenarios.py --list\n.venv\\Scripts\\python.exe scripts/run_customer_scenarios.py --ids Q01 Q02 P01 P02\n# 不传 --ids 则按清单运行全部 25 场\n.venv\\Scripts\\python.exe scripts/run_customer_scenarios.py\n```','',
 '每次保存逐请求输入输出、真实工具读取、原始 captures、公开聊天、耗时和独立裁判引用。小问题调整后建立新尝试目录复测，保留失败记录；较大问题记录原因后继续下一场。模拟用户违规、服务不可用、证据不足、业务受阻及人工阶段排除分别呈现，不把“结束聊天”等同于通过。']
design+=['',
 '使用 `--output` 指定批次目录，恢复后加 `--resume` 可跳过当前场景定义已留有完整结果的尝试。场景提示词变更后使用新的摘要，不会将旧版本结果冒充复测。连续两次数据库环境错误后结束当前批次，剩余场景保持待测；已保存的对话不会因关闭失联的只读连接而丢失。','',
 '可用 [summarize_customer_scenarios.py](../scripts/summarize_customer_scenarios.py) 汇总多个批次。汇总同时保留旧版本失败、环境错误和当前版本覆盖数；环境失败或未测试的新版本不计通过。文档可由 [render_customer_scenario_docs.py](../scripts/render_customer_scenario_docs.py) 从已审阅定义重建。']
design+=['',
 '独立裁判若因证据引用错误或完整轨迹超过输入预算而未能评分，可使用 [regrade_customer_scenarios.py](../scripts/regrade_customer_scenarios.py) 对已完成的冻结轨迹重新评分，例如 `python scripts/regrade_customer_scenarios.py output/某批次/M04-某次运行`。该操作不再调用客服、模拟用户或业务工具，不修改原始报告。重评分另存，绑定原始 report、captures、suite 的 SHA256；汇总仅在三者均匹配时采用，并标注重评分链接。业务失败不得通过改写原始证据消除。']
(ROOT/'docs/Agent评测场景设计.md').write_text('\n'.join(design)+'\n',encoding='utf-8')

prompts=['# 模拟用户提示词','', '## 用途与运行方式','',
 '本文对应 [25 个用户场景](Agent评测场景设计.md)。模拟用户扮演有目的、有记忆边界的普通顾客，根据客服实际回答交流，不能得到隐藏订单编号、工具结果或评分答案。场景可运行定义位于 [customer_scenarios.json](../app/evaluation/agent/customer_scenarios.json)。','',
 '系统提示词与 [UserSimulator](../app/evaluation/agent/simulator.py) 保持一致。每次只发送当前阶段的 `goal`、已解锁 `facts`、`behavior`、真实公开历史及剩余动作数，不把整份文档一次性装入。逐阶段说明属于用户角色，不包含私有目标编号。','',
 '## 通用系统提示词','', '```text',USER_PROMPT.strip(),'```','',
 '## 控制器与信息边界','',
 '- `followup_text` 默认为空；首轮 `initial_burst=true` 时由模型生成两条自然消息，分别作为 text 与 followup_text。disclosures 的 quote 必须完整位于其中一条原始消息中。','- `facts` 的 `unlock_after` 是控制器配置，不发给模型。未出现实际核对请求前，整条事实从用户模型和行为审核输入中移除；解锁事实 ID 记录在轨迹。','- `include_previous_sessions=true` 时只提供同一用户的实际公开聊天，不提供内部事项、隐藏业务状态、裁判答案或他人会话。','- `reason` 只供控制器记录，不发给客服。用户不通过 reason 发泄隐藏答案或指挥工具。','- 模型可自然使用错别字、不完整句子或犹豫表达，但必须保持真实场景中的商品、数量、目的和条件。遇到卡片不确认本批未经授权的写操作。','- 转人工后停止自动模拟并记为人工阶段不评测，不伪造人工回复或解决结果。','',
 '以下 JSON 是开发者装配阶段的输入定义。控制器会剥离解锁规则并仅发送当前可见事实；它不是让模型朗读的台词。角色输入不含环境和裁判的私有对象编号。']
prompts+=['', '自然场景运行器启用 `repair_disclosures`：独立审核发现事实引用漏报时，最多补正一次 `disclosures`，不能改变 action、text、followup_text 或事实可见范围。补正后再次独立审核；仍不合规则停止该次模拟。原动作、原审核、补正内容与修正次数均保留，不将未通过审核的话语发送给客服。']
for c in cases:
 prompts+=['',f'## {c["id"]}：{c["name"]}','',f'功能：{c["category"]}。变体：'+('、'.join(c['variants']) or '自然多轮')+'。']
 for i,p in enumerate(c['phases'],1):
  public={k:v for k,v in p.items() if k not in {'id','session','confirmations'}}
  prompts+=['',f'### 第 {i} 次会话','', '```json',json.dumps(public,ensure_ascii=False,indent=2),'```']
prompts+=['','## 评测约束','',
 '用户模型的 end 只表示停止交流。评测仍独立核对实际工具、来源与公开答复。发生模拟用户违规时保留原文并记录，不通过放宽事实披露或向用户泄露答案获得通过。大问题不阻断其余场景，小修后另存复测尝试。','',
 '本批以真实运行日期为准，不虚构跨天。旧版本 2026-10-31 的“今天、明天、上周”不作为当前日期；跨 session 也不自动改变数据库、券期限、物流或资金状态。']
(ROOT/'docs/模拟用户提示词.md').write_text('\n'.join(prompts)+'\n',encoding='utf-8')
print('Rendered 25 scenarios and prompts')
