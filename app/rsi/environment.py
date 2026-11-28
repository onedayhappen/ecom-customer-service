# 文件说明：RSI 的可查询、只读业务快照；同一参数契约用于静态和动态评测。
"""Deterministic read-only commerce snapshots, addressed by validated arguments."""
from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timedelta

from app.services.commerce.common import BusinessError, ok, ref, unref
from app.tools.catalog import BY_NAME
from app.services.commerce.pagination import PaginationMixin
from app.services.commerce.queries import filter_specs

READ_TOOLS = frozenset({
    'find_orders', 'get_order', 'get_order_items', 'get_payments', 'get_logistics',
    'get_refunds', 'search_products', 'get_product_details',
    'get_price_history', 'get_restock_plan', 'find_my_coupons', 'list_claimable_coupons',
    'get_membership', 'list_points', 'search_policies',
})

def normalized(name, arguments):
    return BY_NAME[name].arguments.model_validate(arguments).model_dump(by_alias=True, exclude_none=True)

def page(items):
    return {'items': items, 'total': len(items), 'next_cursor': None}

def public_sku(sku):
    return {k:deepcopy(v) for k,v in sku.items() if k not in {'price_history','restock'}}

class Environment(PaginationMixin):
    def __init__(self, snapshot, user):
        self.snapshot, self.user = deepcopy(snapshot), user
        self.calls = []
        self.scope, self.secret = None, 'rsi-isolated-snapshot-pagination'
        orders = self.snapshot.get('orders', [])
        if len({o['order_id'] for o in orders}) != len(orders):
            raise ValueError('snapshot_duplicate_order')
        for o in orders:
            if not all(o.get(k) for k in ('order_id', 'user_id', 'platform_code', 'order_ref')):
                raise ValueError('snapshot_order_identity_missing')
            kind, platform, oid = unref(o['order_ref'], {'order'})
            if platform != o['platform_code'] or oid != o['order_id']:
                raise ValueError('snapshot_order_ref_mismatch')

    def _order(self, token):
        kind, platform, oid = unref(token, {'order'})
        order = next((o for o in self.snapshot.get('orders', [])
                      if o['order_id'] == oid and o['platform_code'] == platform and o['user_id'] == self.user), None)
        if order is None:
            raise BusinessError('not_found', '当前用户没有该订单')
        return order

    def _products(self, args):
        products = self.snapshot.get('products', [])
        words = (args.get('query') or '').lower().split()
        specs = args.get('specs') or []
        result=[]
        for p in products:
            if not all(w in (' '.join(str(p.get(k,'')) for k in ('name','description','category','merchant_name'))).lower() for w in words):continue
            matching,unknown=filter_specs(p.get('sku_summary',[]),specs)
            cap=args.get('max_price')
            matching=[s for s in matching if s.get('status')=='active' and
                (not cap or s['currency']==cap['currency'] and Decimal(s['list_price'])<=Decimal(cap['amount']))]
            if not matching:continue
            row=deepcopy(p)
            row.update(sku_summary=[public_sku(s) for s in matching[:5]],sku_count=len(matching),skus_truncated=len(matching)>5,unapplied_conditions=unknown)
            result.append(row)
        return result

    def read(self, name, args):
        if name == 'find_orders':
            if args.get('hints'):
                raise BusinessError('fixture_missing','本题包暂未实现不确定线索排序，请先扩展快照')
            rows = []
            for o in self.snapshot.get('orders', []):
                if o['user_id'] != self.user or (args.get('order_id') and args['order_id'] != o['order_id']):
                    continue
                if args.get('status', 'all') not in ('all', o['status']):
                    continue
                items = o.get('items', [])
                words = (args.get('query') or '').lower().split()
                matching = [i for i in items if all(w in (i['product_name'] + ' ' + o['order_id']).lower() for w in words)
                            and all(i.get('spec_values', {}).get(v['name']) == v['value'] for v in args.get('specs', []))
                            and (args.get('item_quantity') is None or i['quantity'] == args['item_quantity'])]
                if (words or args.get('specs') or args.get('item_quantity')) and not matching:
                    continue
                amount = args.get('paid_amount_range')
                if amount and (amount['currency']!=o.get('currency') or (amount.get('minimum') and Decimal(o['paid_amount']) < Decimal(amount['minimum']))
                               or (amount.get('maximum') and Decimal(o['paid_amount']) > Decimal(amount['maximum']))):
                    continue
                dates = args.get('created_range')
                if dates and not datetime.fromisoformat(dates['from']) <= datetime.fromisoformat(o['created_at']) < datetime.fromisoformat(dates['to']):
                    continue
                row = {k: deepcopy(v) for k, v in o.items() if k not in {'user_id', 'payments', 'logistics', 'refunds'}}
                row['matched_items'] = deepcopy(matching or items)
                rows.append(row)
            return page(rows)
        if name in {'get_order', 'get_order_items', 'get_payments', 'get_logistics', 'get_refunds', 'get_after_sale_status', 'get_return_instructions'}:
            o = self._order(args.get('order_ref') or args.get('target_ref'))
            if name == 'get_order':
                return {k: deepcopy(v) for k, v in o.items() if k not in {'user_id', 'payments', 'logistics', 'refunds'}}
            if name == 'get_return_instructions':
                return page([{'order_id': o['order_id'], 'signed_at': o.get('signed_at'),
                              'eligibility': 'unknown', 'basis': '需核实签收日期和适用政策，未提供退货地址'}])
            key = {'get_order_items': 'items', 'get_payments': 'payments', 'get_logistics': 'logistics',
                   'get_refunds': 'refunds', 'get_after_sale_status': 'after_sales'}[name]
            result = page(deepcopy(o.get(key, [])))
            for row in result['items']:
                if row.get('order_id')==o['order_id']:row.setdefault('platform_code',o['platform_code'])
            result['order_ref']=o['order_ref']
            if name == 'get_payments':
                currencies={r['currency'] for r in o.get('payments',[]) if r['status']=='succeeded'}
                result['recorded_success_amounts']={cur:format(sum(Decimal(r['amount']) for r in o['payments'] if r['status']=='succeeded' and r['currency']==cur),'.2f') for cur in currencies}
                result.update(order_paid_amount=o['paid_amount'],order_currency=o['currency'])
            if name == 'get_refunds':
                result['amounts_by_currency_and_status']={'CNY':{s:format(sum(Decimal(r['amount']) for r in o.get('refunds',[]) if r['status']==s),'.2f') for s in {r['status'] for r in o.get('refunds',[])}}}
            return result
        if name == 'search_products':
            return page(self._products(args))
        if name == 'get_product_details':
            token = args['target_ref']
            items = [deepcopy(p) for p in self.snapshot.get('products', []) if p['product_ref'] == token]
            if not items:
                items = [deepcopy(s) for p in self.snapshot.get('products', []) for s in p['sku_summary'] if s['subject_ref'] == token]
            if not items:
                raise BusinessError('not_found', '商品引用不存在')
            if 'product_id' in items[0] and 'sku_summary' in items[0]:
                matching,unknown=filter_specs(items[0]['sku_summary'],args.get('specs',[]))
                product={k:v for k,v in items[0].items() if k!='sku_summary'}
                return dict(page([public_sku(s) for s in matching]),product=product,unapplied_conditions=unknown)
            matching,unknown=filter_specs(items,args.get('specs',[]))
            return dict(page([public_sku(s) for s in matching]),product={'product_id':items[0]['product_id'],'name':items[0].get('product_name')},unapplied_conditions=unknown)
        if name in {'get_price_history', 'get_restock_plan'}:
            sku = next((s for p in self.snapshot.get('products', []) for s in p['sku_summary'] if s['sku_id'] == args['sku_id']), None)
            if not sku:
                raise BusinessError('not_found', 'SKU不存在')
            if name == 'get_restock_plan':
                return page(deepcopy(sku.get('restock', [])))
            end=datetime.fromisoformat(self.snapshot['business_date']+'T12:00:00+08:00')
            start=end-timedelta(days=args.get('days',30))
            rows=[]
            for r in sku.get('price_history',[]):
                at=datetime.fromisoformat(r.get('effective_from') or r['date']+'T00:00:00+08:00')
                until=datetime.fromisoformat(r['effective_until']) if r.get('effective_until') else None
                if at<end and (until>start if until else (r.get('effective_from') is not None or at>=start)):rows.append(deepcopy(r))
            minima={}
            for r in rows:
                key=r.get('price_type','list')+':'+r['currency']
                value=Decimal(r.get('amount') or r['price'])
                minima[key]=format(min(Decimal(minima[key]) if key in minima else value,value),'.2f')
            return dict(page(rows),recorded_minimum=minima,window_start=start.isoformat(),window_end=end.isoformat())
        if name in {'find_my_coupons', 'list_claimable_coupons'}:
            if args.get('subject_ref'):raise BusinessError('fixture_missing','本题包暂未实现指定范围的券资格，请先扩展快照')
            key = 'coupons' if name == 'find_my_coupons' else 'claimable_coupons'
            return page([deepcopy(c) for c in self.snapshot.get(key, []) if c.get('user_id', self.user) == self.user
                         and args.get('status','all') in ('all',c.get('status'))
                         and (args.get('query') or '').casefold() in (c.get('name','')+' '+c.get('merchant_name','')).casefold()])
        if name in {'get_membership', 'list_points'}:
            member=self.snapshot.get('membership',{'level':'普通会员','points':1200})
            return {'ledger_balance':member['points'],'membership':{'name':member['level']},'items':[],'total':0}
        if name == 'search_policies':
            return page([])
        raise BusinessError('fixture_missing', '该只读快照未实现此工具')

    def invoke(self, name, arguments):
        row = {'name': name, 'arguments': deepcopy(arguments)}
        self.calls.append(row)
        try:
            args = normalized(name, arguments)
            row['normalized_arguments'] = args
            faults = self.snapshot.get('faults', {})
            if name in faults:
                raise BusinessError(faults[name], '该场景预置查询故障')
            if name not in READ_TOOLS:
                raise BusinessError('read_only', '评测快照不接受业务写入')
            data=self.read(name,args)
            if 'items' in data and 'cursor' in BY_NAME[name].arguments.model_fields:
                rows=data.pop('items')
                data.pop('total',None);data.pop('next_cursor',None)
                result=PaginationMixin.page(self,rows,name,args,data=data,size=10 if name in {'find_orders','search_products'} else 20)
                result['sources']=['rsi_frozen_snapshot']
                result['limitations'].append('固定评测快照，不代表实时业务数据')
            else:
                result=ok(data,sources=['rsi_frozen_snapshot'],limitations=['固定评测快照，不代表实时业务数据'])
        except BusinessError as exc:
            result = {'success': False, 'ok': False, 'error_code': exc.code, 'error': str(exc)}
        except (ValueError, KeyError, TypeError) as exc:
            result = {'success': False, 'ok': False, 'error_code': 'invalid_arguments', 'error': type(exc).__name__}
        row['result'] = deepcopy(result)
        return result

def installed_business(snapshot):
    """Business class for runtime.run_inputs; the production message path is retained."""
    from app.evaluation.agent.business import Business
    class SnapshotBusiness(Business):
        def service(self, user=None, scope=None):
            from app.tools.request_context import get_current_user_id
            owner = self
            env = Environment(snapshot, user or get_current_user_id())
            class Service:
                def read(self, action, arguments):
                    result = env.invoke(action, arguments)
                    owner.journal.add('events', {'kind': 'business_read', 'tool': action, 'result': result})
                    return result
                def preview(self, *args, **kwargs):
                    raise BusinessError('read_only', '此题包不接受业务操作')
                def submit(self, *args, **kwargs):
                    raise BusinessError('read_only', '此题包不接受业务操作')
            return Service()
    return SnapshotBusiness
