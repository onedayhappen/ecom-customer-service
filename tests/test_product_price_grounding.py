"""Multi-merchant prices remain bound to their product, SKU and currency."""
import pytest

from app.tasks.reply_grounding import check_reply,evidence_index


def products():
    rows=[]
    for shop,prices in [('NIKE旗舰店',(200,120)),('优选服饰专营店',(194,116.40))]:
        for model,price in zip(['ROSHE RUN','AIR MAX 90'],prices):
            pid=shop+model
            rows.append(dict(product_id=pid,name='耐克 NIKE '+model,merchant_name=shop+'（模拟）',
                sku_summary=[dict(sku_id=pid+'sku',list_price=str(price),currency='CNY',
                    spec_values={'颜色':'红色','尺寸':'38','风格':'夏季'})]))
    return [dict(tool='search_products',arguments=dict(query='耐克'),
        result=dict(success=True,data=dict(items=rows,total=len(rows))))]


def check(text,receipts=None):
    return check_reply(text,[evidence_index(receipts or products(),{})])


def test_heading_and_merchant_keep_separate_prices_in_the_correct_scope():
    text='ROSHE RUN：NIKE旗舰店200元，优选服饰专营店194元。AIR MAX 90：NIKE旗舰店120元，优选服饰专营店116.40元。'
    assert check(text)==(text,[])


def test_specification_header_survives_single_list_line_breaks():
    data=products()
    row=data[0]['result']['data']['items'][1]
    row['sku_summary'].append(dict(sku_id='autumn',list_price='100',currency='CNY',
        spec_values={'颜色':'红色','尺寸':'38','风格':'秋季'}))
    text='红色38码夏季款标价：\nROSHE RUN：NIKE旗舰店200元。\nAIR MAX 90：NIKE旗舰店120元。'
    assert check(text,data)==(text,[])
    assert 'amount' in check(text.replace('夏季','秋季'),data)[1]


@pytest.mark.parametrize('text',[
    'ROSHE RUN：NIKE旗舰店194元。',
    'AIR MAX 90：NIKE旗舰店200元。',
    'ROSHE RUN红色39码夏季款：NIKE旗舰店200元。',
    'ROSHE RUN绿色38码夏季款：NIKE旗舰店200元。',
    'ROSHE RUN红色38码秋季款：NIKE旗舰店200元。',
    'ROSHE RUN：NIKE旗舰店实付200元。',
])
def test_other_shop_model_size_color_season_or_paid_amount_cannot_be_borrowed(text):
    assert 'amount' in check(text)[1]


def test_skus_in_one_product_do_not_share_their_price():
    data=products();row=data[0]['result']['data']['items'][0]
    row['sku_summary'].append(dict(sku_id='other-size',list_price='210',currency='CNY',
        spec_values={'颜色':'红色','尺寸':'39','风格':'夏季'}))
    assert check('ROSHE RUN红色39码夏季款，NIKE旗舰店210元。',data)[1]==[]
    assert 'amount' in check('ROSHE RUN红色39码夏季款，NIKE旗舰店200元。',data)[1]


def test_foreign_currency_does_not_authorize_a_yuan_price():
    data=products();data[0]['result']['data']['items'][0]['sku_summary'][0]['currency']='USD'
    assert 'amount' in check('ROSHE RUN：NIKE旗舰店200元。',data)[1]


def test_price_ceiling_is_verified_and_budget_word_does_not_hide_wrong_price():
    assert check('以上标价均在220元以内。')[1]==[]
    assert 'amount' in check('以上标价均在100元以内。')[1]
    assert 'amount' in check('ROSHE RUN：NIKE旗舰店194元在预算内。')[1]
