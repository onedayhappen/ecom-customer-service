"""Typed monetary evidence from one exact cart/quantity/address calculation."""
from collections import Counter
from hashlib import sha256
import json


def _items(rows):
    if not isinstance(rows,list) or not rows:
        return None
    values=Counter()
    for row in rows:
        if (not isinstance(row,dict) or not isinstance(row.get('sku_id'),str)
                or type(row.get('quantity')) is not int or row['quantity']<=0):
            return None
        values[row['sku_id']]+=row['quantity']
    return values


def priced_cart(receipt,details,normalize):
    tool=receipt['tool'];args=receipt.get('arguments',{});data=receipt['result'].get('data',{})
    if not isinstance(data,dict) or data.get('currency')!='CNY':return None
    items=_items(args.get('items'))
    if not items:return None
    quantity=sum(items.values())
    if details.get('quantity') is not None and details['quantity']!=quantity:return None
    if details.get('address_id') is not None and details['address_id']!=args.get('address_id'):return None
    packages=data.get('packages',[])
    if tool=='quote_delivery':
        if not isinstance(packages,list) or any(not isinstance(p,dict) or not isinstance(p.get('items'),list) for p in packages):return None
        rows=[r for package in packages for r in package.get('items',[])]
    else:
        rows=data.get('items')
    if _items(rows)!=items:return None
    key=sha256(json.dumps(args,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    result=dict(key='cart:'+tool+':'+key,aliases=[key],states=[],amounts={},estimates=[],
        entity_type='quote',quote_type=tool,item_keys=['sku:'+sku for sku in items],quantity=quantity)
    def add(kind,value):
        amount=normalize(value)
        if amount is not None:result['amounts'].setdefault(kind,[]).append(amount)
    if tool=='quote_delivery':
        add('shipping',data.get('shipping_amount'))
        # Per-package base/step fees are one common rate only when actually equal.
        for field,kind in [('base_fee','shipping_base'),('step_fee','shipping_step')]:
            rules=[p['rule'] if isinstance(p.get('rule'),dict) else {} for p in packages]
            fees={normalize(rule.get(field)) for rule in rules if rule.get('currency')=='CNY'}
            if rules and len(fees)==1 and None not in fees and all(r.get('currency')=='CNY' for r in rules):
                add(kind,next(iter(fees)))
    else:
        if any(r.get('currency')!='CNY' for r in rows):return None
        add('goods',data.get('goods_after_discount'))
        add('estimate',data.get('payable_amount'))
        add('shipping',data.get('shipping_amount'))
    return result
