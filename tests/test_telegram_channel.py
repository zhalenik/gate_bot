import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import telegram_channel as channel
from storage.sql_documents import read_document
from test_system_settings_web import system_web
from test_web_security import web, login, post


def test_source_rejects_non_channel_names_and_non_public_endpoints():
    assert channel.channel_name('https://t.me/FreeProxySock5') == 'freeproxysock5'
    for bad in ('https://example.invalid/test','t.me/a/1','@group?start=1','+123456789',''):
        with pytest.raises(ValueError):
            channel.channel_name(bad)
    for bad in (
        '127.0.0.1:8080', 'localhost:1080', '10.20.30.40:80', '169.254.169.254:80',
        '1.1.1.1:65536', 'https://1.1.1.1:443',
        '[::ffff:127.0.0.1]:80', '1.1.1.1:80@other',
    ):
        assert channel.endpoint(bad) is None


def test_only_approved_channel_addresses_are_probed_and_cursor_survives_restart(system_web, monkeypatch):
    web,_ = system_web
    reader = channel.ChannelReader(web.module.product_services().identity)
    client = web.app.test_client()
    path = '/admin/api/system-settings/telegram-channel'
    assert client.get(path).status_code == 401
    csrf = login(client,'tenant-a')
    assert client.get(path).status_code == post(client,csrf,path,{'action':'begin'}).status_code == 403
    csrf = login(client,'super')
    body = {'action':'save','revision':0,'channel':'@GateBotSource','enabled':True,'use_proxy':False,
            'api_id':451,'api_hash':'e'*32,'phone':'+15550100951','trusted':'1.1.1.1:9150\n1.0.0.1:9150'}
    assert client.post(path,json=body).status_code == 403
    response = post(client,csrf,path,body)
    assert response.status_code == 200 and response.json['configured']
    assert 'api_hash' not in response.json and body['phone'] not in response.text
    actions = []
    def fake_remote(data, action, credential=None):
        actions.append((action,data['cursor']))
        if action=='begin': return {'step':'code','token':'synthetic-login-session','challenge':'client-hash'}
        if action=='code':
            assert credential=='synthetic-code' and data['challenge']=='client-hash'
            return {'step':'password'}
        if action=='password':
            assert credential=='synthetic-second-factor'
            return {'step':'connected','token':'synthetic-auth-session','retry':0,'challenge':''}
        if action=='read':
            return {'channel_id':111,'messages':[(10 if data['cursor'] is None else 11,
                'heading\n1.1.1.1:9150\n1.1.1.1:9150\n9.9.9.9:9150\n127.0.0.1:8888\n1.0.0.1:9150')]}
        return {}
    monkeypatch.setattr(channel,'call',fake_remote)
    monkeypatch.setattr(channel.Profiles,'activate',lambda _:None)
    ping = Mock(side_effect=lambda url: 8 if '1.1.1.1:' in url else None)
    monkeypatch.setattr(channel,'latency',ping)
    assert post(client,csrf,path,{'action':'begin'}).json['step']=='code'
    assert post(client,csrf,path,{'action':'begin'}).status_code==400
    assert post(client,csrf,path,{'action':'code','credential':'synthetic-code'}).json['step']=='password'
    assert post(client,csrf,path,{'action':'password','credential':'synthetic-second-factor'}).json['step']=='connected'
    reader.sync(threading.Event())
    assert {args.args[0] for args in ping.call_args_list}=={'socks5://1.1.1.1:9150','socks5://1.0.0.1:9150'}
    assert ping.call_count==2 and reader.read()['cursor']==10
    post(client,csrf,path,{'action':'sync'})
    channel.ChannelReader(reader.identity).sync(threading.Event())
    assert ping.call_count==3 and actions[-1]==('read',10) and reader.read()['cursor']==11
    for info in (client.get(path).text, json.dumps(reader.public())):
        assert all(secret not in info for secret in (body['phone'],body['api_hash'],'synthetic-auth-session','synthetic-second-factor'))
    with reader.identity.product.connect() as db:
        document = read_document(db, channel.DOCUMENT)
        assert set(document)=={'cipher'}
        assert all(value not in str(document) for value in (body['api_hash'],body['phone'],'synthetic-auth-session'))
    assert 'synthetic-second-factor' not in str(reader.read()) and 'synthetic-code' not in str(reader.read())
    assert post(client,csrf,path,{'action':'logout'}).json['step']=='disconnected'


def test_reader_uses_latest_then_new_messages_from_public_broadcast_only(monkeypatch):
    from telethon import types
    class Fake:
        async def connect(self): pass
        async def disconnect(self): pass
        async def get_entity(self,name): return entity
        async def iter_messages(self, found, **options):
            calls.append(options)
            yield SimpleNamespace(id=100,raw_text='synthetic post')
    calls = []
    entity = types.Channel(id=9,title='Test',photo=types.ChatPhotoEmpty(),date=None,broadcast=True,username='gatebotsource')
    monkeypatch.setattr(channel,'make_client',lambda data:Fake())
    state={'channel':'gatebotsource','cursor':None}
    assert asyncio.run(channel.remote(state,'read'))['messages']==[(100,'synthetic post')]
    state['cursor']=100
    asyncio.run(channel.remote(state,'read'))
    assert calls==[{'limit':1,'min_id':0,'reverse':False},{'limit':channel.BATCH,'min_id':100,'reverse':True}]
    entity.broadcast=False
    with pytest.raises(ValueError,match='публичным каналом'):
        asyncio.run(channel.remote(state,'read'))


def test_disabled_reader_stops_without_contacting_telegram_and_refreshes_proxy_per_request(system_web,monkeypatch):
    web,_ = system_web
    reader = channel.ChannelReader(web.module.product_services().identity)
    outbound = Mock(return_value={})
    monkeypatch.setattr(channel,'call',outbound)
    class StopAfterOneCycle(threading.Event):
        def wait(self, timeout=None):
            self.set()
            return True
    stop=StopAfterOneCycle()
    reader.monitor(stop)
    assert stop.is_set() and not outbound.called
    monkeypatch.setattr(channel.config,'TELEGRAM_PROXY_ENABLED',True)
    profiles = {'urls':{'a':'socks5://vpn-a:7890','b':'socks5://vpn-b:7890'}, 'active':'a'}
    monkeypatch.setattr(reader.profiles,'read', lambda:profiles)
    data={'use_proxy':True}
    reader.invoke(data,'read')
    profiles['active'] = 'b'
    reader.invoke(data,'read')
    assert [args.args[0]['proxy_route'] for args in outbound.call_args_list] == list(profiles['urls'].values())
    assert 'proxy_route' not in data
