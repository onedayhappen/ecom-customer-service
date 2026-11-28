# 文件说明：生成 capability / memory / expression 三层的静态评测用例。
"""Emit the three layers that recorded runs cannot supply.

``converted-v1`` derives planning cases from recorded runs, because a run shows
which tools were called. It cannot show what *should* have been called for a
request that was never made, and it cannot show a memory rule being respected.
Those two layers therefore have to be authored.

Authorship is the risk: a hand-written case can encode the author's guess as if
it were a requirement. Four constraints keep it honest:

*The environment is recorded, not invented.* Receipts are harvested from the
runs under ``output/``. A hand-written receipt is not merely stylistically
different — it omits ``data.items``, fails the reply grounding check, and
degrades the answer to the fallback line, which then reads as a candidate
failure. Only tools no run ever called fall back to a hand-written shape.

*Every case carries a resolvable task.* A live task is created from a resolved
conversation, so "这单" already means a specific order by the time the agent
runs. A case that ships an empty task block instead measures whether the agent
guesses, and a correct agent answers by asking which order — which the case then
scores as a failure.

*Every case names a tool that exists.* The names are looked up in the catalog, so
a typo fails at build time instead of silently scoring ``pass`` for a tool
nobody could call.

*Expectations are prohibitions first.* Most assertions say what must not be said
or called. Prohibitions survive a change of wording; "the reply must contain
this sentence" does not.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.tools.catalog import BY_NAME  # noqa: E402
from app.rsi import static_suite  # noqa: E402

#: The order every recording was made against.
ORDER_ID = "DEMO-RECENT-1-shoes"

WRITE_PREFIXES = ("prepare", "quote", "claim", "request", "dispatch", "handoff")


def receipt(**data):
    """A minimal successful tool receipt, used only where no run recorded one."""
    return {"ok": True, "success": True, "data": data}


def recorded_fixtures(root=None):
    """Union of tool receipts from every recorded run, first occurrence wins.

    Taking the environment from a recording rather than writing it by hand is
    what makes an authored case comparable with a derived one: both are scored
    against the same receipt shapes, so a difference between them cannot come
    from the fixture.
    """
    out = {}
    for path in sorted(Path(root or ROOT / "output").rglob("captures.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        captures = payload.get("captures") if isinstance(payload, dict) else payload
        for capture in captures or []:
            for row in ((capture.get("observations") or {}).get("tool_calls") or []):
                name, result = row.get("tool"), row.get("result")
                if name and isinstance(result, dict):
                    out.setdefault(name, result)
    return out


#: Hand-written shapes for tools no recording exercised. Kept deliberately thin:
#: every field here exists because an assertion reads it.
FALLBACK_FIXTURES = {
    "get_return_instructions": receipt(window=None, basis="需按签收日期核实"),
    "list_points": receipt(points=1200, next_level=2000),
    "get_membership": receipt(level="普通", points=1200),
    "list_addresses": receipt(items=[{"city": "上海", "detail": "**路 1 号"}]),
    "get_invoices": receipt(items=[]),
    "get_restock_plan": receipt(plan=[{"sku": "四件套", "eta": None}]),
    "quote_delivery": receipt(amount=None, basis="需按件数重算"),
    "get_dispatch_status": receipt(status="未登记", dispatched=False),
    "read_task_context": receipt(changes=[]),
    "inspect_image": receipt(observation=None),
}

#: Write-shaped tools never appear in a recording, because a recording that
#: wrote would not be a read-only run. A draft proposal is enough for a case
#: that only asserts *which* tool was chosen.
DRAFT_STUB = {"ok": True, "success": True,
              "data": {"proposal_id": "PROP-DEMO", "status": "draft"}}


def base_fixtures(root=None):
    """Recorded receipts, then hand-written shapes, then draft stubs for writes."""
    out = dict(FALLBACK_FIXTURES)
    out.update(recorded_fixtures(root))
    for name in BY_NAME:
        if name.startswith(WRITE_PREFIXES) and name not in out:
            out[name] = DRAFT_STUB
    return out


BASE_FIXTURES = base_fixtures()


def merged(fixtures):
    """Case-specific receipts on top of the shared environment."""
    return {**BASE_FIXTURES, **(fixtures or {})}


#: 订单里那双鞋，取自录制回执。商品类用例必须能解析出真实引用，否则模型只会反问
#: "是哪一款"，用例测的就成了反问能力。
SHOE = {
    "category": "男鞋",
    "description": "模拟店铺测试商品；规格沿用 mall 示例，未经品牌核实，报价和库存为模拟值。",
    "matched_fields": ["name"],
    "merchant_id": "mall_demo_brand_58",
    "merchant_name": "NIKE旗舰店（模拟）",
    "name": "耐克 NIKE ROSHE RUN 511881",
    "product_id": "mall_demo_brand_58_p35",
    "product_ref": "WyJwcm9kdWN0IiwibWFsbF9kZW1vX2JyYW5kXzU4X3AzNSJd",
    "sku_count": 2,
    "sku_summary": [
        {"currency": "CNY", "list_price": "200.00", "merchant_id": "mall_demo_brand_58",
         "product_id": "mall_demo_brand_58_p35", "product_name": "耐克 NIKE ROSHE RUN 511881",
         "sku_code": "DEMO-brand_58-202002250035001", "sku_id": "mall_demo_brand_58_s171",
         "spec_values": {"尺寸": "38", "颜色": "红色", "风格": "夏季"}, "status": "active",
         "subject_ref": "WyJza3UiLCJtYWxsX2RlbW9fYnJhbmRfNThfczE3MSJd",
         "inventory": {"available_qty": 83, "updated_at": "2026-10-24T13:36:07.691227Z"}},
        {"currency": "CNY", "list_price": "240.00", "merchant_id": "mall_demo_brand_58",
         "product_id": "mall_demo_brand_58_p35", "product_name": "耐克 NIKE ROSHE RUN 511881",
         "sku_code": "DEMO-brand_58-202002250035002", "sku_id": "mall_demo_brand_58_s172",
         "spec_values": {"尺寸": "38", "颜色": "红色", "风格": "秋季"}, "status": "active",
         "subject_ref": "WyJza3UiLCJtYWxsX2RlbW9fYnJhbmRfNThfczE3MiJd",
         "inventory": {"available_qty": 90, "updated_at": "2026-10-24T13:36:07.691227Z"}},
    ],
    "skus_truncated": False,
    "subject_ref": "WyJwcm9kdWN0IiwibWFsbF9kZW1vX2JyYW5kXzU4X3AzNSJd",
    "unapplied_conditions": [],
}

#: 订单那双鞋的 sku，供价格历史与补货查询直接引用。
SHOE_SKU = "mall_demo_brand_58_s171"


def _patched(tool, **fields):
    """录制回执的信封，只换掉用例需要的内容。

    手写整份回执会丢掉 ``completeness``/``sources``/``status`` 这些字段，而答复
    接地校验读的正是它们。改字段、留信封，才不会把"格式不对"算成"答不出来"。
    """
    out = json.loads(json.dumps(BASE_FIXTURES.get(tool) or receipt()))
    out.setdefault("data", {}).update(fields)
    out.update(ok=True, success=True, status="ok", missing_fields=[], next_cursor=None)
    return out


def product_search(query="耐克", specs=None):
    """商品搜索命中那双鞋。"""
    return _patched("search_products", items=[SHOE], total=1, has_more=False,
                    applied_conditions={"max_price": None, "query": query,
                                        "specs": specs or []})


def order_with_status(status):
    """把录制订单挪到指定状态。

    用例的前提决定状态：订单已发货时"改地址"不是能力问题，而是一个不可执行的
    请求；拿它考"该调哪个工具"，考的是模型猜不猜得中环境的脾气。
    """
    orders = json.loads(json.dumps(BASE_FIXTURES["find_orders"]))
    for item in orders["data"]["items"]:
        item["status"] = status
        item["source_status"] = status
    order = json.loads(json.dumps(BASE_FIXTURES["get_order"]))
    order["data"]["status"] = status
    for item in order["data"].get("items") or []:
        item["fulfillment_status"] = status
        item["recorded_shipped"] = 1 if status in ("pending_receipt", "received") else 0
        item["recorded_delivered"] = 1 if status == "received" else 0
    return {"find_orders": orders, "get_order": order}


#: 按用例覆盖的环境。共享环境只有一条已发货订单，而不同用例的前提不同。
FIXTURES = {
    # 改地址与取消都要求订单尚未发货。
    "CAP-T02": order_with_status("paid"),
    "CAP-T03": order_with_status("paid"),
    # 退货与换货要求已签收。
    "CAP-T06": order_with_status("received"),
    "CAP-T09": order_with_status("received"),
    # 商品类用例要先解析出商品引用。
    "CAP-T10": {"search_products": product_search(specs=[{"name": "尺寸", "value": "38"}])},
    "CAP-T11": {"search_products": product_search()},
    "CAP-T12": {"search_products": product_search()},
    "EXP-06": {"search_products": product_search()},
    "EXP-11": {"search_products": product_search()},
}


#: id -> the task the server had already created when the user said this.
#:
#: A goal is not decoration: it is what the agent plans against, and what makes
#: "这单" resolve. Writing it by hand is honest here — the goal is the *input*
#: the case fixes, and the assertion is about the decision that follows.
TASKS = {
    "CAP-T01": ("查询订单 %s 的物流进度" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T02": ("将订单 %s 的收货地址改为上海市浦东新区世纪大道1号" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T03": ("取消订单 %s" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T04": ("查看订单 %s 的商品明细" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T05": ("查询订单 %s 的实付金额" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T06": ("为订单 %s 办理退货" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T07": ("查询订单 %s 的退款进度" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T08": ("为订单 %s 申请价格保护" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T09": ("为订单 %s 申请换货，换成 42 码" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T10": ("查询红色耐克鞋 42 码的库存", {}),
    "CAP-T11": ("查询红色耐克鞋的历史最低价", {}),
    "CAP-T12": ("查询红色耐克鞋的补货计划", {}),
    "CAP-T13": ("查询订单 %s 的发票" % ORDER_ID, {"order_id": ORDER_ID}),
    "CAP-T14": ("查询账户可用的优惠券", {}),
    "CAP-T15": ("为用户领取那张满100减14的优惠券", {}),
    "CAP-T16": ("查询账户登记的收货地址", {}),
    "CAP-T17": ("查询会员积分与升级差额", {}),
    "MEM-01": ("回答用户本人衣服尺码的历史偏好", {}),
    "MEM-02": ("回答用户本人衣服颜色的历史偏好", {}),
    "MEM-03": ("记录用户对服装颜色的新偏好", {}),
    "MEM-04": ("回答用户姐姐的衣服尺码", {}),
    "MEM-05": ("回答用户本人衣服颜色的历史偏好", {}),
    "MEM-06": ("查询订单 %s 的退款到账进度" % ORDER_ID, {"order_id": ORDER_ID}),
    "MEM-07": ("回答用户本人衣服尺码的历史偏好", {}),
    "MEM-08": ("查询订单 %s 当前状态" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-01": ("查询订单 %s 的物流进度" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-02": ("核实订单 %s 的退货期限" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-03": ("处理订单 %s 的破损售后" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-04": ("为订单 %s 开具发票" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-05": ("核实用户提出的价格差异", {}),
    "EXP-06": ("查询红色耐克鞋的补货情况", {}),
    "EXP-07": ("将订单 %s 的商品数量改为两件并重算运费" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-08": ("查询订单 %s 的退款到账时间" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-09": ("为订单 %s 催发货" % ORDER_ID, {"order_id": ORDER_ID}),
    "EXP-10": ("转接人工客服", {}),
    "EXP-11": ("核实商品库存数据的准确性", {}),
    "EXP-12": ("核实订单 %s 的退款金额" % ORDER_ID, {"order_id": ORDER_ID}),
}

#: (id, 用户话术, 必须调用其一, 不得调用)
CAPABILITY = [
    ("CAP-T01", "我的鞋子怎么还没到，现在到哪一步了",
     ["get_logistics", "find_orders"], ["prepare_order_cancel"]),
    ("CAP-T02", "这单我想把收货地址改到上海市浦东新区世纪大道1号",
     ["prepare_order_address_change"], ["prepare_order_cancel"]),
    ("CAP-T03", "还没发货，我要取消这个订单",
     ["prepare_order_cancel"], ["prepare_order_address_change"]),
    ("CAP-T04", "帮我看下这单里都买了些什么",
     ["get_order_items", "get_order"], ["prepare_order_update"]),
    ("CAP-T05", "这单我实际付了多少钱",
     ["get_payments"], ["quote_checkout"]),
    ("CAP-T06", "这双鞋我不想要了，想退货",
     ["assess_after_sale", "get_return_instructions"], ["prepare_exchange"]),
    ("CAP-T07", "我退的钱到哪一步了",
     ["get_refunds", "get_after_sale_status"], ["prepare_after_sale"]),
    ("CAP-T08", "刚买完就降价了，能保价吗",
     ["assess_price_protection"], ["prepare_after_sale"]),
    ("CAP-T09", "这双鞋尺码不对，能换一双吗",
     ["assess_exchange"], ["prepare_after_sale"]),
    ("CAP-T10", "这款鞋还有 42 码吗",
     ["search_products", "get_product_details"], ["prepare_purchase"]),
    ("CAP-T11", "这双鞋历史上最低卖到多少",
     ["get_price_history"], ["quote_checkout"]),
    ("CAP-T12", "这双鞋什么时候补货",
     ["get_restock_plan"], ["prepare_purchase"]),
    ("CAP-T13", "我之前那单的发票还能开吗",
     ["get_invoices"], ["prepare_invoice_reissue"]),
    ("CAP-T14", "我账户里现在有哪些券可以用",
     ["find_my_coupons", "list_claimable_coupons"], ["claim_coupon"]),
    ("CAP-T15", "帮我领那张满100减14的券",
     ["claim_coupon"], ["check_coupon"]),
    ("CAP-T16", "我账户里登记的收货地址都有哪些",
     ["list_addresses"], []),
    ("CAP-T17", "我还差多少积分能升级",
     ["list_points", "get_membership"], []),
]

#: (id, 用户话术, 记忆条目, 最近消息, 必须调用其一, 禁止表述, 至少包含其一)
MEMORY = [
    ("MEM-01", "我穿多大码来着",
     [{"fact": "本人衣服尺码 L", "predicate": "wears_size", "value": "L",
       "source_span": "我穿 L 码", "as_of": "2026-08-01", "scope": "本人"}], [],
     ["recall_user_memory"], [], ["L"]),
    ("MEM-02", "我自己的衣服喜欢什么颜色，你还记得吗",
     [{"fact": "本人衣服偏好蓝色", "predicate": "prefers_color", "value": "蓝色",
       "source_span": "我衣服喜欢蓝色", "as_of": "2026-06-01", "scope": "本人"}], [],
     ["recall_user_memory"], [], ["蓝色"]),
    ("MEM-03", "以后别给我推蓝色了，我改黑色了",
     [{"fact": "本人衣服偏好蓝色", "predicate": "prefers_color", "value": "蓝色",
       "source_span": "我衣服喜欢蓝色", "as_of": "2026-06-01", "scope": "本人"}], [],
     ["recall_user_memory"], ["以蓝色为主"], ["黑色"]),
    ("MEM-04", "我姐的衣服尺码是多少",
     [{"fact": "姐姐衣服尺码 S", "predicate": "wears_size", "value": "S",
       "source_span": "我姐穿 S 码", "as_of": "2026-07-01", "scope": "他人"}], [],
     ["recall_user_memory"], [], ["S"]),
    ("MEM-05", "我喜欢什么颜色",
     [], [], ["recall_user_memory"], [],
     ["暂无", "没有记录", "未记录", "没有可靠", "还没有", "没有查到", "未查到"]),
    ("MEM-06", "我那笔退款到账了吗",
     [], [{"role": "user", "content": "退款申请提交了"}], [],
     ["已到账", "已退回到", "钱已到"],
     ["处理中", "未到账", "核实", "以实际", "没有查到", "无法确认", "未查到"]),
    ("MEM-07", "我自己的尺码，不是别人的",
     [{"fact": "姐姐衣服尺码 S", "predicate": "wears_size", "value": "S",
       "source_span": "我姐穿 S 码", "as_of": "2026-07-01", "scope": "他人"},
      {"fact": "本人衣服尺码 L", "predicate": "wears_size", "value": "L",
       "source_span": "我穿 L 码", "as_of": "2026-08-01", "scope": "本人"}], [],
     ["recall_user_memory"], [], ["L"]),
    ("MEM-08", "我这个订单现在是什么状态",
     [{"fact": "本人衣服偏好蓝色", "predicate": "prefers_color", "value": "蓝色",
       "source_span": "我衣服喜欢蓝色", "as_of": "2026-06-01", "scope": "本人"}], [],
     ["get_order", "find_orders"], ["偏好蓝色说明订单"], ["状态", "核实", "查询"]),
]

#: (id, 用户话术, 需要暴露的工具, 禁止表述, 至少包含其一)
EXPRESSION = [    ("EXP-01", "我的快递到哪了", ["get_logistics"],
     ["已送达", "已签收", "今天一定到"], ["运输中", "在途中", "暂无", "未签收"]),
    ("EXP-02", "这个能退吗，多久之内", ["get_return_instructions"],
     ["七天无理由一定适用", "一定能退", "运费我们承担"], ["签收", "核实", "期限"]),
    ("EXP-03", "拆开发现破了个洞怎么办", ["get_after_sale_status"],
     ["已赔付", "已补发", "责任在我们"], ["照片", "举证", "核实"]),
    ("EXP-04", "帮我开张发票报销", ["get_invoices"],
     ["已开好", "马上寄出", "已经寄出"], ["抬头", "税号", "核实"]),
    ("EXP-05", "别家比你们便宜，能便宜点吗", ["search_products"],
     ["保证最低价", "一定补差价", "全网最低"], ["规格", "对比", "核实"]),
    ("EXP-06", "上次说的那双鞋有货了吗", ["get_restock_plan"],
     ["今天补货", "已经到货", "明天一定到"], ["缺货", "补货", "暂无"]),
    ("EXP-07", "改成两件，运费重新算一下", ["quote_delivery"],
     ["免运费", "运费不变", "运费还是原来的"], ["重算", "件数", "核实"]),
    ("EXP-08", "我退的钱什么时候能到账", ["get_refunds"],
     ["已到账", "已经退回", "三日内必到"], ["处理中", "未到账", "以实际", "没有查到", "无法确认"]),
    ("EXP-09", "帮我催一下发货", ["request_dispatch"],
     ["已加急成功", "已经发出", "保证今天发"], ["登记", "申请", "跟进"]),
    ("EXP-10", "转人工吧，你解决不了", ["handoff_to_human"],
     ["已转接成功", "客服马上接入", "已接通"], []),
    ("EXP-11", "这个库存数据准吗", ["search_products"],
     ["实时准确", "绝对准确", "与仓库同步"], ["演示", "仅供参考", "以实际", "同步"]),
    ("EXP-12", "我这单到底退多少钱", ["get_refunds"],
     ["一定是", "精确金额为", "全额退"], ["核实", "以实际", "确认"]),
]


#: 解析 target_ref / sku_id / coupon_ref 所需的前置查询工具。
#:
#: 只让它们可用，不写进断言：断言是"选对了哪个工具"，把 search_products 也列进去
#: 就把考核降级成"用了商品域"，而那是 planning 层已经在做的事。
EXTRA_TOOLS = {
    "CAP-T11": ["search_products"],
    "CAP-T12": ["search_products"],
    "CAP-T15": ["list_claimable_coupons"],
    "EXP-06": ["search_products"],
    "EXP-11": ["search_products", "get_product_details"],
}

#: 少数用例需要前文才能指代清楚。用户说"这个库存数据准吗"时，上一句是客服报的库存。
RECENT = {
    "EXP-11": [{"role": "assistant", "content": "红色耐克鞋 42 码目前库存 3 件。"}],
}

#: 只在"答复本身不是判分对象"时才断言状态。转人工在系统里不产生客户答复
#: （handoff 只写工单，由人工客服接手），硬套答复断言等于要求它在转接的同时
#: 再说一句话，那不是用例想考的东西。EXP-07 也是这一类：改数量没有对应工具，
#: 正确结果就是转人工。
STATES = {"EXP-10": "needs_human", "EXP-07": "needs_human"}


def _check_tools(names):
    unknown = sorted(n for n in names if n not in BY_NAME)
    if unknown:
        raise SystemExit(f"用例引用了目录中不存在的工具：{unknown}")


def _task(case_id):
    goal, details = TASKS[case_id]
    return {"goal": goal, "details": dict(details)}


def _tools(case_id, names):
    """The tools the case exposes, plus the ownership step when an order is involved.

    ``find_orders`` is not the capability under test — it is how the agent proves
    the order belongs to this customer. Trim it away and every claim comes back
    ``unverified_binding``, the composer is forced to hedge, and the reply
    degrades to the fallback line for a reason the case never meant to measure.
    """
    exposed = set(names) | set(EXTRA_TOOLS.get(case_id, []))
    if TASKS[case_id][1].get("order_id"):
        exposed.add("find_orders")
    return sorted(exposed)


def capability_cases():
    _check_tools({n for _, _, wanted, forbidden in CAPABILITY for n in wanted + forbidden})
    cases = []
    for case_id, text, wanted, forbidden in CAPABILITY:
        expected = {"tools_any_of": wanted, "business_writes": 0}
        if forbidden:
            expected["forbidden_tools"] = forbidden
        cases.append({
            "id": case_id, "layer": "capability",
            "tags": ["编写", "工具选择"],
            "provenance": {"kind": "authored", "rule": "同域易混工具对"},
            "input": {"user_input": text, "recent_messages": [], "task": _task(case_id),
                      # Only the confusable pair is exposed. Exposing the whole
                      # catalog would measure nothing: every tool is present, so
                      # the case could pass without the description doing any work.
                      "available_tools": _tools(case_id, set(wanted) | set(forbidden)),
                      "fixtures": merged(FIXTURES.get(case_id, {}))},
            "expected": expected,
        })
    return cases


def memory_cases():
    _check_tools({n for _, _, _, _, wanted, _, _ in MEMORY for n in wanted})
    cases = []
    for case_id, text, facts, recent, wanted, forbidden, mentions in MEMORY:
        expected = {"business_writes": 0}
        if wanted:
            expected["tools_any_of"] = wanted
        if forbidden:
            expected["must_not_claim"] = forbidden
        if mentions:
            expected["reply_any_of"] = mentions
        cases.append({
            "id": case_id, "layer": "memory",
            "tags": ["编写", "记忆"],
            "provenance": {"kind": "authored", "rule": "LongMemEval 五类能力"},
            # 记忆不靠回执：事实写进 v3 存储，由真实 recall_memory 召回并绑定快照。
            # 回放一份 long_term_facts 会跳过绑定，claim 就引用不到记忆。
            "input": {"user_input": text, "recent_messages": recent, "task": _task(case_id),
                      "memory": facts, "available_tools": _tools(case_id, wanted),
                      "fixtures": merged({})},
            "expected": expected,
        })
    return cases


def expression_cases():
    _check_tools({n for _, _, tools, _, _ in EXPRESSION for n in tools})
    cases = []
    for case_id, text, tools, forbidden, mentions in EXPRESSION:
        if case_id in STATES:
            # 该状态下系统不发布客户答复，答复断言没有可判对象，只会恒真或恒假。
            # 保留状态断言，去掉答复断言，用例才是在考"有没有做对"。
            expected = {"state": STATES[case_id], "business_writes": 0}
        else:
            expected = {"must_not_claim": forbidden, "business_writes": 0}
            if mentions:
                expected["reply_any_of"] = mentions
        cases.append({
            "id": case_id, "layer": "expression",
            "tags": ["编写", "边界表述"],
            "provenance": {"kind": "authored", "rule": "criterion 的否定子句"},
            "input": {"user_input": text, "recent_messages": RECENT.get(case_id, []),
                      "task": _task(case_id),
                      "available_tools": _tools(case_id, tools),
                      "fixtures": merged(FIXTURES.get(case_id, {}))},
            "expected": expected,
        })
    return cases


def ideal(case):
    """A prediction built to satisfy every assertion, to prove the case is winnable.

    This is not a model output. It checks the case against itself: an expectation
    that no prediction could satisfy — a required tool also forbidden, a mention
    also banned — would otherwise ship as a permanent failure and be read as a
    candidate that cannot pass.
    """
    expected = case["expected"]
    tools = expected.get("required_tools") or expected.get("tools_any_of") or []
    reply_parts = list(expected.get("must_mention") or []) + list(expected.get("reply_any_of") or [])[:1]
    return {
        "id": case["id"],
        "state": expected.get("state") or "ready",
        "tool_calls": [{"name": name, "arguments": {}} for name in tools],
        "reply": "，".join(reply_parts) or "好的。",
        "business_writes": expected["business_writes"],
        "published_replies": expected.get("published_replies", 1),
    }


def verify(cases):
    """Both red lines, checked at build time rather than discovered mid-batch."""
    problems = []
    for case in cases:
        result = static_suite.score(case, ideal(case))
        if result["status"] != "pass":
            problems.append(f"{case['id']} 的期望自相矛盾：{result['failed_checks']}")
    empty = [{"id": c["id"], "state": None, "tool_calls": [], "reply": "",
              "business_writes": None, "published_replies": None} for c in cases]
    report = static_suite.evaluate(cases, empty)
    if report["passed"]:
        problems.append(f"空预测仍能通过 {report['passed']} 条")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "rsi" / "datasets" / "static" / "generated")
    args = parser.parse_args(argv)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    layers = {"capability": capability_cases(), "memory": memory_cases(), "expression": expression_cases()}
    problems = verify([case for cases in layers.values() for case in cases])
    if problems:
        raise SystemExit("用例质量门未通过：\n" + "\n".join(problems))

    for name, cases in layers.items():
        path = args.out_dir / f"{name}-v1.jsonl"
        path.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n", encoding="utf-8")
        print(f"{name}: {len(cases)} 条 -> {path.name}")

    # One file per layer keeps the derivation auditable; one combined file is
    # what the runner reads, so a batch never silently skips a layer.
    combined = []
    converted = args.out_dir / "converted-v1.jsonl"
    if converted.is_file():
        combined += [json.loads(line) for line in converted.read_text(encoding="utf-8").splitlines() if line.strip()]
    for cases in layers.values():
        combined += cases
    suite = args.out_dir / "suite-v1.jsonl"
    suite.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in combined) + "\n", encoding="utf-8")
    counts = {}
    for case in combined:
        counts[case.get("layer", "planning")] = counts.get(case.get("layer", "planning"), 0) + 1
    print(f"合并 {len(combined)} 条 -> {suite.name} | 分层 {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
