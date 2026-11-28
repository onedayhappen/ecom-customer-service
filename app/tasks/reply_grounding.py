# 文件说明：在最终发布前以有效回执核验关键业务陈述、金额与对象。
"""Local checks for critical claims in composed replies, using validated receipts.

This is deliberately a bounded business guard, not a general semantic judge.
Neither conversation text nor task status can authorize a business assertion.
No I/O, model calls, or recursive searches through arbitrary tool prose.
"""
import re
from decimal import Decimal, InvalidOperation


STATES = {
    'paid': {'paid'}, '已支付': {'paid'},
    'shipped': {'shipped'}, '已发货': {'shipped'},
    'pending_receipt': {'shipped'}, 'in_transit': {'shipped', 'in_transit'},
    '运输中': {'shipped', 'in_transit'}, 'out_for_delivery': {'shipped'},
    'delivered': {'shipped', 'delivered'}, '已签收': {'shipped', 'delivered'},
    'received': {'shipped', 'delivered'}, '已收货': {'shipped', 'delivered'},
    'cancelled': {'cancelled'}, '已取消': {'cancelled'},
    'not_shipped': {'unshipped'}, '未发货': {'unshipped'},
}
CLAIMS = {
    'unshipped': re.compile(r'(?:还|尚|并|暂)?(?:没有|没|未)发货'),
    'shipped': re.compile(r'(?:已经|已|都已|确实|已经全部)发货'),
    'delivered': re.compile(r'(?:已经|已|都已)(?:签收|收货|送达)'),
    'in_transit': re.compile(r'(?:还在|正在|仍在|状态[是为：:]?)?运输(?:中|途中)'),
    'paid': re.compile(r'(?:已经|已)(?:支付|付款)'),
    'cancelled': re.compile(r'(?:已经|已)(?:被)?取消'),
    'refund_succeeded': re.compile(r'(?:已经|已)(?:为您|给您|帮您)?退款|退款(?:已)?成功|(?:已经|已)退回'),
}
MONEY = re.compile(r'[¥￥]\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)|(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*元')
UNCERTAIN = re.compile(r'无法(?:确认|确定|判断|核实)|不能(?:确认|确定|判断|据此)|不(?:能|代表|等于|意味着|一定)|未必|尚待核实|是否|能否|有没有')
ORDER_ID = re.compile(r'订单(?:号)?\s*[:：]?\s*([a-zA-Z0-9][a-zA-Z0-9_-]{2,})')
IDENTITY = re.compile(r'(?:鞋盒|包裹|快递).{0,60}(?:不是|就是|并非|不属于|另一个|别的|其他订单)|(?:不是|就是|并非).{0,20}(?:它|这双|这件|这单)')
PHYSICAL_BOX = re.compile(r'家人|家里人|收到的|拿到的|拿过|代收|鞋盒')
BANK = re.compile(r'(?:已|已经|成功|肯定|确定).{0,8}(?:到账|入账)|(?:退|打|转)(?:到|回|入).{0,8}(?:银行卡|账户)|(?:到账|入账)(?:了|成功)')
ETA = re.compile(r'(?:今天|明天|后天|周[一二三四五六日天]|\d{4}-\d{2}-\d{2}|\d+月\d+日|\d+号).{0,14}(?:能到|会到|送到|送达|到货|收到)|(?:保证|肯定|一定|确保).{0,10}(?:送达|到货|收到)')
CORRECTIONS = {
    'unshipped': '目前的记录不足以确认是否已经发货；没有物流记录不代表实际未发货。',
    'parcel_identity': '仅凭物流记录，无法确认家人收到的包裹是否就是这件商品。',
    'bank_credit': '渠道退款记录不代表银行卡已入账，实际到账情况仍需核实。',
    'delivery_promise': '现有证据不足以确认具体送达时间。',
    'amount': '这项金额尚未得到对应订单或业务流水的证实，需要进一步核实。',
    'status': '现有证据不足以确认这项业务状态，需要进一步核实。',
}


def _amount(value):
    if type(value) not in (int, float, str) or len(str(value)) > 64:
        return None
    try:
        number = Decimal(str(value).replace(',', ''))
        return str(number.normalize()) if number.is_finite() and 0 <= number <= 1e9 else None
    except (InvalidOperation, ValueError):
        return None


def _rows(value, limit=50):
    return [row for row in value[:limit] if isinstance(row, dict)] if isinstance(value, list) else []


def _order_ref(value):
    # References come from already validated tool receipts, never from model prose.
    from app.services.commerce.common import BusinessError, unref
    try:
        kind, platform, oid = unref(value, {'order'})
        return platform + ':' + oid, oid
    except (BusinessError, TypeError, ValueError):
        return None, None


def _product_names(name):
    """Exact title fragments, e.g. ROSHE RUN; no guessed brand synonyms."""
    names=[name]
    words=re.findall(r'[A-Za-z0-9]+',name)
    for start in range(len(words)):
        for end in range(start+2,min(len(words),start+5)+1):
            fragment=' '.join(words[start:end])
            if fragment.casefold() in name.casefold():
                names.append(fragment)
    return names


def evidence_index(receipts, details):
    """Compact, JSON-serializable index included in the publication fingerprint.

    Only typed current records authorize states/amounts. Descriptions, historical
    events, source_status and status_before_after_sale are not current state.
    """
    from app.tasks.reply_search_grounding import observation
    objects, searches = {}, []

    def obj(row=None, fallback=None):
        row = row or {}
        oid = row.get('order_id')
        key = (str(row.get('platform_code', '')) + ':' + str(oid)) if oid else fallback
        if not key:
            return None
        if key not in objects:
            objects[key] = dict(key=key, aliases=[str(oid or key.split(':')[-1])],
                                states=[], amounts={}, estimates=[])
        return objects[key]

    def state(item, value):
        if item is not None and isinstance(value, str):
            item['states'] = sorted(set(item['states']) | STATES.get(value, set()))

    def amount(item, kind, value, currency='CNY'):
        value = _amount(value)
        if item is not None and value is not None and currency == 'CNY':
            values = item['amounts'].setdefault(kind, [])
            if value not in values:
                values.append(value)

    for receipt in receipts[:30]:
        search = observation(receipt)
        if search is not None:
            searches.append(search)
        result, tool = receipt.get('result', {}), receipt.get('tool')
        if result.get('success') is not True:
            continue
        data, args = result.get('data', {}), receipt.get('arguments', {})
        if not isinstance(data, dict):
            continue
        fallback, _ = _order_ref(args.get('target_ref') or args.get('order_ref') or data.get('order_ref'))
        if not fallback and (args.get('order_id') or details.get('order_id')):
            fallback = str(details.get('platform_code', '')) + ':' + str(args.get('order_id') or details['order_id'])
        if tool in {'get_order', 'find_orders', 'query_order'}:
            rows = data.get('items', []) if tool == 'find_orders' else [result.get('order', {}) if tool == 'query_order' else data]
            for row in _rows(rows):
                item = obj(row)
                if item is None:
                    continue
                state(item, row.get('status'))
                for key, kind in [('total', 'order'), ('payable_amount', 'order'), ('paid_amount', 'paid'),
                                  ('goods_amount', 'goods'), ('shipping_amount', 'shipping')]:
                    amount(item, kind, row.get(key), row.get('currency', 'CNY'))
                for product in _rows(row.get('purchase_summary') or row.get('items'), 20):
                    name = product.get('name') or product.get('title_snapshot')
                    if isinstance(name, str) and name:
                        item['aliases'].append(name[:200])
                        item.setdefault('product_names',[]).append(name[:200])
        elif tool in {'get_logistics', 'get_shipments', 'get_shipment_tracking', 'query_logistics'}:
            rows = ([result.get('logistics', {})] if tool == 'query_logistics' else
                    [data['shipment']] if isinstance(data.get('shipment'), dict) else data.get('items', []))
            for row in _rows(rows):
                item = obj(row, fallback)
                state(item, row.get('status'))
                estimate = row.get('estimated_delivery')
                if item is not None and isinstance(estimate, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', estimate):
                    item['estimates'].extend([estimate, f'{int(estimate[5:7])}月{int(estimate[8:10])}日'])
            obj(fallback=fallback)  # An empty lookup adds no positive or negative fact.
        elif tool in {'get_refunds', 'get_after_sale_status'}:
            sale = data.get('after_sale') or {}
            item = obj(sale, fallback)
            amount(item, 'requested', sale.get('requested_amount'), sale.get('currency', 'CNY'))
            if tool == 'get_refunds':
                for row in _rows(data.get('items')):
                    target = obj(row, fallback)
                    if target is not None and row.get('status') == 'succeeded':
                        target['states'].append('refund_succeeded')
                        amount(target, 'refund', row.get('amount'), row.get('currency', 'CNY'))
            # Currency and channel outcome remain separate from requested amounts.
            totals = data.get('refund_summary', data.get('amounts_by_currency_and_status', {}))
            total = _amount(totals.get('CNY', {}).get('succeeded'))
            if item is not None and total is not None and Decimal(total) > 0:
                item['states'].append('refund_succeeded')
                amount(item, 'refund', total)
        elif tool == 'get_payments':
            item = obj(fallback=fallback)
            total = data.get('recorded_success_amounts', {}).get('CNY')
            amount(item, 'paid', total)
            if item is not None and _amount(total) is not None and Decimal(_amount(total)) > 0:
                item['states'].append('paid')
        elif tool in {'quote_delivery','estimate_purchase'}:
            from app.tasks.reply_cart_amounts import priced_cart
            cart=priced_cart(receipt,details,_amount)
            if cart is not None:objects[cart['key']]=cart
        elif tool in {'search_products', 'get_product_details', 'query_product'}:
            rows = (data.get('items', []) if tool == 'search_products' else
                    [result.get('product', {})] if tool == 'query_product' else [data.get('product', {})])
            for row in _rows(rows):
                ident = row.get('product_id') or row.get('id')
                if not ident:
                    continue
                prices = data.get('items', []) if tool == 'get_product_details' else row.get('sku_summary', [row])
                for sku in _rows(prices):
                    key='sku:'+str(sku['sku_id']) if sku.get('sku_id') else 'product:'+str(ident)
                    item=obj(fallback=key)
                    item['entity_type']='product'
                    item['aliases'].append(str(ident))
                    name=row.get('name') or sku.get('product_name')
                    if name:
                        item['aliases'].extend(_product_names(str(name)[:200]))
                    merchant=row.get('merchant_name')
                    if isinstance(merchant,str) and merchant:
                        item['merchant_aliases']=sorted(set([merchant,merchant.replace('（模拟）','').strip()]))
                    specs=sku.get('spec_values') or {}
                    if isinstance(specs,dict):
                        item['specs']={str(k):str(v) for k,v in specs.items() if isinstance(v,(str,int))}
                    amount(item, 'order', sku.get('list_price', sku.get('price')), sku.get('currency', 'CNY'))
    for item in objects.values():
        if item.get('entity_type')=='quote' and len(item['item_keys'])==1:
            sku=objects.get(item['item_keys'][0])
            if sku:
                item['aliases'].extend(sku['aliases'])
                item['merchant_aliases']=sku.get('merchant_aliases',[])
                item['specs']=sku.get('specs',{})
    # Distinctive exact fragments allow normal short order labels such as
    # 动物印花/基础款. A shared fragment never resolves two different orders.
    fragments={}
    for key,item in objects.items():
        for name in item.get('product_names',[]):
            for chunk in re.findall(r'[\u4e00-\u9fff]{3,}',name):
                for start in range(len(chunk)-2):
                    fragments.setdefault(chunk[start:start+3],set()).add(key)
    for fragment,owners in fragments.items():
        if len(owners)==1:
            objects[next(iter(owners))]['aliases'].append(fragment)
    for item in objects.values():
        if details.get('order_id') in item['aliases'] or len(objects) == 1:
            name = details.get('item_name')
            if isinstance(name, str) and name:
                item['aliases'].append(name[:200])
        item['aliases'] = sorted(set(item['aliases']))
        item['states'] = sorted(set(item['states']))
    return list(objects.values()) + searches


def _qualified(clause, match):
    """Qualifiers apply to this clause, not an earlier sentence's disclaimer."""
    prefix = clause[:match.start()]
    suffix = clause[match.end():]
    return bool(UNCERTAIN.search(prefix) or suffix.startswith(('吗', '么', '没有', '与否', '？', '?'))
                or (re.search(r'未查到|没有查到|没有查询到|未记录', prefix) and '记录' in suffix))


def check_reply(text, evidence):
    """Replace unsupported critical sentences and return auditable reason codes.

    Unknown/ambiguous object scope cannot borrow another order's state or amount.
    Fixed confirmation/clarification notices are appended by the caller afterwards.
    """
    from app.tasks.reply_search_grounding import SearchGuard
    search_guard = SearchGuard(evidence)
    objects = [item for group in evidence for item in group if item.get('kind') != 'product_search']
    by_id, by_name = {}, {}
    for item in objects:
        ident = item['key'].split(':')[-1]
        by_id.setdefault(ident, []).append(item)
        for name in item['aliases']:
            if name != ident:
                by_name.setdefault(name.casefold(), []).append(item)
    # Scan each clause once for known identifiers/names instead of compiling and
    # running one identifier regex per object per clause in a long merged reply.
    identifiers = re.compile(r'(?<![a-zA-Z0-9_-])(?:' + '|'.join(re.escape(k) for k in sorted(by_id, key=len, reverse=True))
                             + r')(?![a-zA-Z0-9_-])') if by_id else None
    def name_pattern(name):
        left=r'(?<![A-Za-z0-9])' if name[0].isascii() and name[0].isalnum() else ''
        right=r'(?![A-Za-z0-9])' if name[-1].isascii() and name[-1].isalnum() else ''
        return left+re.escape(name)+right
    names = re.compile('|'.join(name_pattern(k) for k in sorted(by_name, key=len, reverse=True)),re.I) if by_name else None
    merchants={name for item in objects for name in item.get('merchant_aliases',[])}
    merchant_names=re.compile('|'.join(re.escape(k) for k in sorted(merchants,key=len,reverse=True)),re.I) if merchants else None
    spec_values={(key,value) for item in objects for key,value in item.get('specs',{}).items()}
    spec_scope={}
    colors_known={value for key,value in spec_values if key=='颜色'}
    color_pattern=re.compile('|'.join(re.escape(v) for v in sorted(colors_known,key=len,reverse=True))+
        ('|' if colors_known else '')+r'(?:黑|白|灰|红|黄|绿|蓝|紫|橙|粉|棕|褐)色')
    def with_specs(items,clause):
        if not any(item.get('entity_type') in {'product','quote'} for item in items):
            return items
        for key,value in spec_values:
            if key in {'尺寸','尺码','风格','颜色'}:continue
            pattern=(r'(?<!\d)'+re.escape(value)+r'\s*码' if key in {'尺寸','尺码'} else
                     re.escape(value) if len(value)>=2 else None)
            if pattern and re.search(pattern,clause):spec_scope[key]=value
        size=re.search(r'(?<!\d)(\d{1,3}(?:\.5)?)\s*码',clause)
        season=re.search(r'(春|夏|秋|冬)(?:季|款)',clause)
        colors=color_pattern.findall(clause)
        if size:spec_scope['__size']=size[1]
        if season:spec_scope['风格']=season[1]+'季'
        if colors:spec_scope['__colors']=colors
        def matches(item):
            specs=item.get('specs',{})
            return (all(specs.get(k)==v for k,v in spec_scope.items() if not k.startswith('__'))
                and ('__size' not in spec_scope or spec_scope['__size'] in [specs.get('尺寸'),specs.get('尺码')])
                and ('__colors' not in spec_scope or specs.get('颜色') in spec_scope['__colors']))
        return [item for item in items if matches(item)]
    scope = objects
    subject_scope=objects
    last_money_kind=None
    reasons, output, search_corrections = [], [], set()
    for sentence in re.findall(r'[^。！？\n]+[。！？]*|[。！？\n]+', text):
        if sentence.isspace():
            last_money_kind=None
            # List lines keep their product header. A paragraph resets the
            # subject; shared specification headers last until overridden.
            # Order scope keeps its original line-break reset rule.
            if '\n\n' in sentence or not any(i.get('entity_type')=='product' for i in subject_scope):
                scope = objects
                subject_scope=objects
                # Specification headers can govern several product paragraphs;
                # explicit later specifications replace them, never prices.
                if not any(i.get('entity_type')=='product' for i in subject_scope):
                    spec_scope.clear()
            output.append(sentence)
            continue
        issues, search_groups = [], []
        for clause in re.split(r'[，,；;]|但是|不过|然而|而是', sentence):
            if re.search(r'安装费|商品金额|实付|应付|标价|单价|售价|订单金额',clause):
                last_money_kind=None
            search_issues, groups = search_guard.check(clause)
            issues.extend(search_issues)
            for group in groups if search_issues else []:
                if group not in search_groups:
                    search_groups.append(group)
            # Order IDs take precedence over product names shared by several orders.
            explicit = [item for m in identifiers.finditer(clause) for item in by_id[m[0]]] if identifiers else []
            named = explicit or ([item for m in names.finditer(clause) for item in by_name[m[0].casefold()]] if names else [])
            if any(m[1] not in by_id for m in ORDER_ID.finditer(clause)):
                scope = []
                subject_scope=[]
            elif named:
                subject_scope=named
                scope=named
            selected_merchants={m[0].casefold() for m in merchant_names.finditer(clause)} if merchant_names else set()
            subject_scope=with_specs(subject_scope,clause)
            if selected_merchants:
                scope=[item for item in subject_scope if selected_merchants.intersection(
                    name.casefold() for name in item.get('merchant_aliases',[]))]
            elif named or any(item.get('entity_type')=='product' for item in scope):
                scope=with_specs(scope if not named else subject_scope,clause)
            for pattern, code in ((BANK, 'bank_credit'), (ETA, 'delivery_promise')):
                for match in pattern.finditer(clause):
                    if not _qualified(clause, match) and (code != 'bank_credit' or re.search(r'退款|银行卡|银行账户|到账', sentence)):
                        if (code == 'delivery_promise' and scope and re.search(r'预计|预估', clause)
                                and not re.search(r'保证|肯定|一定|确保', clause)
                                and all(any(date in clause for date in item['estimates']) for item in scope)):
                            continue
                        # A scheduled/estimated date isn't a guaranteed delivery time.
                        issues.append(code)
            if PHYSICAL_BOX.search(sentence) and IDENTITY.search(clause) and not UNCERTAIN.search(clause):
                issues.append('parcel_identity')
            for kind, pattern in CLAIMS.items():
                for match in pattern.finditer(clause):
                    if _qualified(clause, match):
                        continue
                    if kind == 'cancelled' and re.search(r'事项|任务|自动处理', clause) and '订单' not in clause:
                        continue
                    if kind == 'unshipped' and clause[match.end():].startswith('记录'):
                        continue
                    if not scope or not all(kind in item['states'] for item in scope):
                        issues.append('unshipped' if kind == 'unshipped' else 'status')
            for match in MONEY.finditer(clause):
                prefix=clause[:match.start()]
                if _qualified(clause, match) or re.search(r'(?:预算(?:为|是|在)?|希望(?:在|控制在)?|愿意(?:支付)?|假设(?:为|价格为)?)\s*$',prefix):
                    continue
                kind = ('requested' if re.search(r'申请.{0,4}(?:退款|金额)|申请金额', clause) else
                        'refund' if re.search(r'退款|退回|已退', clause) else
                        'installation' if '安装费' in clause else
                        'shipping_base' if '首重' in clause else 'shipping_step' if '续重' in clause else
                        'shipping' if '运费' in clause else 'goods' if '商品金额' in clause else
                        'estimate' if re.search(r'试算|估算|预计应付|预估',clause) else
                        'paid' if re.search(r'实付|已付|支付|付款', clause) else 'order')
                if (kind=='order' and last_money_kind in {'shipping','shipping_base','shipping_step'}
                        and re.match(r'^\s*(?:因此|所以)?(?:合计|共计|总计|总共)(?:为|是|：|:|\s)*',clause)):
                    kind='shipping'
                elif kind=='order' and re.search(r'应付|总价|合计|共计|总计',clause) and '订单' not in clause:
                    kind='estimate'
                last_money_kind=kind
                value = _amount(match.group(1) or match.group(2))
                money_scope=[item for item in scope if item.get('entity_type')!='quote']
                quote_scope=[item for item in scope if item.get('entity_type')=='quote']
                def quote_family(items):
                    if kind in {'goods','estimate'}:
                        return [item for item in items if item['quote_type']=='estimate_purchase']
                    if kind in {'shipping_base','shipping_step'}:
                        return [item for item in items if item['quote_type']=='quote_delivery']
                    if kind=='shipping':
                        delivery=[item for item in items if item['quote_type']=='quote_delivery']
                        return delivery or [item for item in items if item['quote_type']=='estimate_purchase']
                    return items
                quote_scope=quote_family(quote_scope)
                count=re.search(r'(?<!\d)(\d+|一|两|二|三|四|五|六|七|八|九|十)\s*(?:件|双|口|把|套)',clause)
                quantity=(int(count[1]) if count and count[1].isdigit() else
                          {'一':1,'两':2,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}.get(count[1]) if count else None)
                if quantity is not None:
                    quote_scope=[item for item in quote_scope if item['quantity']==quantity]
                if kind in {'shipping','shipping_base','shipping_step','goods','estimate'} and quote_scope:
                    money_scope=quote_scope
                    if re.search(r'每[件双口个把套]|单[件价]',clause):
                        money_scope=[item for item in money_scope if item['quantity']==1]
                elif kind in {'shipping','shipping_base','shipping_step','goods','estimate'} and any(item.get('entity_type')=='quote' for item in scope):
                    money_scope=[]
                if kind=='order' and quantity and quantity>1 and any(item.get('entity_type')=='product' for item in money_scope):
                    money_scope=[]
                comparison=re.search(r'(不超过|低于|小于|高于|超过|大于|在)\s*$',prefix)
                if comparison and not re.search(r'不是|并非|并不|总价|合计|总共',clause):
                    op=comparison[1]
                    bounded=(op!='在' or re.match(r'(?:以内|以下)',clause[match.end():]))
                    comparison_scope=[item for item in objects if item.get('entity_type')!='quote']
                    if kind in {'shipping','shipping_base','shipping_step','goods','estimate'} and any(item.get('entity_type')=='quote' for item in objects):
                        comparison_scope=quote_family([item for item in objects if item.get('entity_type')=='quote'])
                    values=[Decimal(v) for item in comparison_scope for v in item['amounts'].get(kind,[])]
                    supported=bool(comparison_scope) and all(item['amounts'].get(kind) for item in comparison_scope)
                    bound=Decimal(value) if value is not None else None
                    if bounded and supported and values and bound is not None and all(
                        v<=bound if op in {'在','不超过'} else v<bound if op in {'低于','小于'} else v>bound for v in values):
                        continue
                if not money_scope or not all(value in item['amounts'].get(kind, []) for item in money_scope):
                    issues.append('amount')
        if issues:
            unique = list(dict.fromkeys(issues))
            reasons.extend(unique)
            correction = ''
            if any(code.startswith('product_') for code in unique):
                candidate = search_guard.correction(search_groups)
                if candidate not in search_corrections:
                    correction = candidate
                    search_corrections.add(candidate)
            output.append(''.join(CORRECTIONS[code] for code in unique if code in CORRECTIONS) + correction)
        else:
            output.append(sentence)
    return ''.join(output), sorted(set(reasons))
