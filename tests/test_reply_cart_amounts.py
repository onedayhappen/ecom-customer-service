"""Delivery/estimate amounts are not unit prices, actual payment or other carts."""
from copy import deepcopy
import pytest

from app.tasks.reply_grounding import check_reply,evidence_index


def delivery(quantity=1,fee='10.00'):
    items=[dict(sku_id='SKU-A',quantity=quantity)]
    return dict(tool='quote_delivery',arguments=dict(items=deepcopy(items),address_id='address-a'),
        result=dict(success=True,data=dict(currency='CNY',shipping_amount=fee,
            packages=[dict(items=deepcopy(items),rule=dict(currency='CNY',base_fee='8',step_fee='2'))])))


def check(text,receipts,details=None):
    return check_reply(text,[evidence_index(receipts,details or {})])[1]


def test_delivery_fee_base_step_and_quantity_are_supported_but_not_installation_or_payment():
    r=delivery(2)
    assert check('两件的运费10元，首重8元，续重2元。',[r])==[]
    for text in ['两件运费20元。','一件运费10元。','每件运费10元。','安装费10元。','已支付10元。']:
        assert check(text,[r]),text
    assert check('两件运费10元。',[r],dict(quantity=1))
    assert check('运费首重8元，续重2元，因此合计10元。',[r])==[]
    assert check('运费10元，安装费还未知，因此合计10元。',[r])


def test_distinct_cart_quantities_cannot_borrow_each_others_fee():
    receipts=[delivery(1,'10'),delivery(2,'20')]
    assert check('一件运费10元；两件运费20元。',receipts)==[]
    assert check('两件运费10元。',receipts)
    assert check('运费10元。',receipts)  # Ambiguous without selecting the cart.


@pytest.mark.parametrize('change',['foreign_currency','mismatched_items','missing_fee','failed','other_address'])
def test_failed_foreign_incomplete_or_mismatched_quote_cannot_authorize_amount(change):
    r=delivery();details={}
    if change=='foreign_currency':r['result']['data']['currency']='USD'
    elif change=='mismatched_items':r['result']['data']['packages'][0]['items'][0]['sku_id']='SKU-B'
    elif change=='missing_fee':r['result']['data']['shipping_amount']=None
    elif change=='failed':r['result']['success']=False
    else:details['address_id']='address-b'
    assert check('运费10元。',[r],details)


def test_goods_estimate_without_shipping_never_authorizes_final_payment():
    items=[dict(sku_id='SKU-A',quantity=1,currency='CNY')]
    r=dict(tool='estimate_purchase',arguments=dict(items=[dict(sku_id='SKU-A',quantity=1)]),
           result=dict(success=True,data=dict(items=items,currency='CNY',goods_after_discount='189',
                                             shipping_amount=None,payable_amount=None)))
    assert check('试算商品金额189元，运费和最终应付尚无法确认。',[r])==[]
    assert check('试算商品金额189元，运费10元。',[r,delivery()])==[]
    assert check('最终实付189元。',[r])
    assert check('最终应付189元。',[r])
    assert check('运费0元。',[r])
    r['result']['data'].update(shipping_amount='10',payable_amount='199')
    assert check('试算应付199元，运费10元。',[r])==[]
    assert check('已支付199元。',[r])
