from threading import Event

from message_templates import CHANNELS
from storage import config
from storage.sql_documents import read_document
from test_branch_hours_web import hours_web
from test_system_settings_web import system_web
from test_web_security import login, post, web


def test_expiry_tag_uses_pass_end_in_branch_zone():
    from message_templates import branch_message, validate_pass_template
    template = validate_pass_template('{link} · {expires_at} · {pass_until}', 'email')
    branch = {'timezone':'Asia/Vladivostok','notice_templates':{'access_granted':{'email':template}}}
    card = {'access_expires':'2026-12-01T22:42:00+00:00'}
    assert branch_message(branch,'email',card,'url') == 'url · 02.12.2026 08:42 · 02.12.2026 08:42'
    assert branch_message(branch,'email',{},'url').endswith('бессрочно')


def test_branch_template_reaches_only_selected_channel_and_branch(hours_web):
    site = hours_web
    notices = site.module.product_services().notifications
    browser = site.app.test_client()
    csrf = login(browser,'tenant-a')
    form = {'csrf_token':csrf, 'action':'templates','template_event':'access_granted',
            **{'tpl_'+channel:'' for channel in CHANNELS}, 'tpl_email':'{client_name} · {branch_name} · {link}'}
    path = '/admin/client-notices'
    assert browser.post(path, data={**form,'branch_id':'123'}).status_code == 403
    assert browser.post(path, data={**form,'branch_id':'12','tpl_email':'{unknown}'}).status_code == 400
    assert browser.post(path, data={**form,'branch_id':'12'}).status_code == 302
    with notices.store.connect() as db:
        for channel in ('email','max'):
            receipt = notices._enqueue('template-'+channel,'client','access_granted','12',channel,'test',
                                       {'token':site.token_a,'text':'Original'},db)
            row = db.execute('SELECT payload FROM message_outbox WHERE id=?',(receipt,)).fetchone()
            message = notices._decrypt(row[0])['text']
            if channel == 'email':
                assert 'Client A · Branch 12' in message and site.token_a in message
            else:
                assert message == 'Original'


def test_trusted_proxy_profiles_are_scoped_private_and_switch_transport(system_web,monkeypatch):
    import telegram_proxies as proxy
    site, _ = system_web
    monkeypatch.setattr(config,'TELEGRAM_PROXY_URL','')
    monkeypatch.setattr(proxy,'_route',None)
    monkeypatch.setattr(proxy,'_generation',0)
    browser = site.app.test_client()
    path = '/admin/api/system-settings/proxies'
    csrf = login(browser,'tenant-a')
    assert browser.get(path).status_code == 403
    csrf = login(browser,'super')
    result = post(browser,csrf,path,{'action':'add','scheme':'socks5','lines':'first.invalid:80\nsecond.invalid:443'})
    assert result.status_code == 200
    old, new = [row['id'] for row in result.json['profiles']]
    signal = proxy.TransportStop(Event())
    profiles = proxy.Profiles(site.module.product_services().identity)
    profiles.mutate('apply_results',({old:None,new:30}, True),source=old)
    assert signal.is_set() and proxy.effective_proxy() == 'socks5://second.invalid:443'
    assert profiles.public() == [{'id':new,'active':True,'address':'socks5://second.invalid:443'}]
    with profiles.identity.product.connect() as db:
        assert 'second.invalid' not in str(read_document(db,proxy.DOCUMENT))
    monkeypatch.setattr(config,'TELEGRAM_PROXY_ENABLED',False)
    assert proxy.effective_proxy() == ''


def test_person_app_uses_stable_manifest_and_private_scoped_worker(hours_web):
    browser = hours_web.app.test_client()
    manifest = browser.get('/person/manifest.webmanifest')
    assert manifest.status_code == 200 and manifest.mimetype == 'application/manifest+json'
    assert manifest.json['id'] == manifest.json['start_url'] == '/person/home'
    assert browser.get('/person/home').location.endswith('/person/login')
    assert browser.get('/person/sw.js').headers['Service-Worker-Allowed'] == '/person'


def test_max_channel_lifecycle_without_actor():
    from max_bot import normalize_update
    for kind in ('bot_added', 'bot_removed'):
        assert normalize_update({'update_type':kind, 'chat_id':321,'timestamp':234}) is None
