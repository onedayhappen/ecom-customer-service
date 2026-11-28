# 文件说明：测试侧边栏历史会话列表的标题、排序、归属隔离与接口鉴权。
"""Sidebar session list: first user sentence, owner isolation and pagination."""
import pytest

from app.config.settings import settings
from app.support.runtime import get_store
from app.support.store import SupportStore, SupportError, session_title
from tests.api_fixtures import api  # noqa: F401 - pytest fixture


@pytest.fixture
def store(tmp_path):
    return SupportStore(f'sqlite:///{tmp_path / "sessions.db"}')


def add(store, sid, user, messages, at=None, private=False):
    store.ensure(sid, user)
    with store.transaction() as tx:
        control = store._control(tx, sid, user)
        for role, content in messages:
            store._event(tx, control, 'message', user if role == 'user' else 'bot',
                         {'role': role, 'content': content}, private=private)
        if at:
            tx.execute('UPDATE support_events SET created_at=? WHERE session_id=?', (at, sid))


def test_session_title_uses_first_sentence_only():
    assert session_title('我要查一下订单物流。还想问退款') == '我要查一下订单物流。'
    assert session_title('优惠券怎么用？\n我还有别的问题') == '优惠券怎么用？'
    assert session_title('  ') == '未命名咨询'
    assert session_title('很长的咨询内容' * 10).endswith('…')
    assert len(session_title('很长的咨询内容' * 10)) == 61


def test_list_sessions_orders_by_activity_and_excludes_other_users(store):
    add(store, 's-new', 'alice', [('user', '优惠券怎么用？\n我还有别的问题'), ('assistant', '可以这样用')],
        at='2026-03-01T10:00:00+00:00')
    add(store, 's-old', 'alice', [('user', '我要查一下订单物流。还想问退款'), ('assistant', '已查询')],
        at='2026-01-01T10:00:00+00:00')
    add(store, 's-image', 'alice', [('user', '')], at='2025-01-01T10:00:00+00:00')
    store.ensure('s-empty', 'alice')
    add(store, 's-internal', 'alice', [('user', '内部备注不能成为会话标题')], private=True)
    add(store, 's-other', 'bob', [('user', '别人的第一句话')], at='2026-05-01T10:00:00+00:00')

    result = store.list_sessions('alice')
    assert [item['session_id'] for item in result['sessions']] == ['s-new', 's-old', 's-image']
    assert [item['title'] for item in result['sessions']] == [
        '优惠券怎么用？', '我要查一下订单物流。', '未命名咨询']
    assert result['sessions'][0]['message_count'] == 2
    assert result['sessions'][0]['last_activity'] == '2026-03-01T10:00:00+00:00'
    assert result['next_offset'] is None

    first = store.list_sessions('alice', limit=2)
    assert len(first['sessions']) == 2 and first['next_offset'] == 2
    assert len(store.list_sessions('alice', limit=2, offset=2)['sessions']) == 1
    assert [item['session_id'] for item in store.list_sessions('bob')['sessions']] == ['s-other']
    with pytest.raises(SupportError):
        store.list_sessions('alice', limit=0)


def test_sessions_endpoint_requires_login_and_scopes_to_current_user(api, monkeypatch):
    client, headers, *_ = api
    monkeypatch.setattr(settings, 'api_allow_legacy_jwt', True)
    assert client.get('/api/v1/sessions').status_code == 401
    store = get_store()
    for user in ('alice', 'bob'):
        add(store, f's-{user}', user, [('user', f'{user} 的第一句话。后面还有别的问题')])

    own = client.get('/api/v1/sessions', headers=headers('alice'))
    assert own.status_code == 200
    assert [item['title'] for item in own.json()['sessions']] == ['alice 的第一句话。']
    assert own.json()['sessions'][0]['session_id'] == 's-alice'
    assert client.get('/api/v1/sessions', headers=headers('bob')).json()['sessions'][0]['session_id'] == 's-bob'
    assert client.get('/api/v1/sessions?limit=0', headers=headers('alice')).status_code == 422
