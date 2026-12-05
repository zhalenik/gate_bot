"""Generate the YCLIENTS gallery explicitly with pytest. Only synthetic local fixtures are used."""
import base64
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile, ZIP_DEFLATED
from shutil import copyfile

import legal_documents
from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui
from test_web_security import login, web


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'dist' / 'YCLIENTS'


def image_uri(data, mime='image/png'):
    return 'data:'+mime+';base64,'+base64.b64encode(data).decode('ascii')


def gallery_card(page, name, headline, caption, screen, *, lavender=False):
    """Keep the live screenshot intact inside a vector-free device frame."""
    bg = '#cec9e4' if lavender else '#eff0e8'
    logo = image_uri((ROOT/'static/images/logo.svg').read_bytes(), 'image/svg+xml')
    font = image_uri((ROOT/'static/fonts/inter-cyrillic.woff2').read_bytes(), 'font/woff2')
    page.set_content(f"""<!doctype html><meta charset="utf-8"><style>
    @font-face{{font-family:Inter;src:url('{font}');font-weight:100 900;}}
    *{{box-sizing:border-box}}html,body{{margin:0;width:1600px;height:900px;overflow:hidden}}
    body{{font-family:Inter,Arial,sans-serif;background:{bg};color:#101219}}
    main{{position:absolute;inset:0;display:grid;grid-template-columns:1fr 550px;align-items:center;padding:0 110px;gap:40px}}
    .copy{{max-width:820px}}.brand{{position:absolute;left:110px;top:66px;width:210px;height:auto}}
    h1{{margin:0 0 34px;font-size:77px;line-height:1.04;font-weight:650;letter-spacing:-.058em}}
    p{{margin:0;max-width:675px;font-size:32px;line-height:1.36;letter-spacing:-.025em;color:#3d424a}}
    .phone{{width:379px;padding:8px;margin:auto;border:2px solid #86858a;border-radius:49px;background:#141519;
      box-shadow:0 38px 65px -36px #16102278,1px 3px 4px #0f122838}}
    .screen{{background:white;border-radius:39px;overflow:hidden}}.status{{height:36px;padding:10px 24px 0;position:relative;
      display:flex;align-items:flex-start;justify-content:space-between;font:600 12px Arial;color:#121419}}
    .island{{position:absolute;left:50%;top:7px;transform:translateX(-50%);width:84px;height:20px;border-radius:20px;background:#121419}}
    .battery{{border:1px solid #424549;width:20px;height:9px;border-radius:2.5px;position:relative;padding:1px;margin-top:3px}}
    .battery::before{{content:'';display:block;width:90%;height:100%;background:#27292d}}.battery::after{{content:'';position:absolute;left:100%;top:2px;width:2px;height:3px;background:#51545b}}
    .app-screen{{display:block;width:100%;height:auto}}.home{{height:14px;display:grid;place-items:center}}
    .home::after{{content:'';width:96px;height:4px;border-radius:6px;background:#1f2022}}
    </style><main><img class="brand" src="{logo}"><div class="copy"><h1>{escape(headline)}</h1><p>{escape(caption)}</p></div>
    <div class="phone"><div class="screen"><div class="status">9:41<div class="island"></div><div class="battery"></div></div>
    <img class="app-screen" src="{image_uri(screen)}"><div class="home"></div></div></div></main>""")
    page.evaluate('document.fonts.ready')
    path = OUT / (name+'.png')
    page.screenshot(path=str(path), animations='disabled')
    assert 0 < path.stat().st_size < 12*1024*1024


def test_generate_marketplace_gallery(hours_web,browser_ui):
    from playwright.sync_api import expect
    site=hours_web
    products=site.module.product_services()
    site.branches.update_settings(12,{'name':'Студия Линия · Центр'})
    site.branches.update_settings(123,{'name':'Студия Линия · Парк'})
    phone=site.links.get_link(site.token_a)['phone']
    for token in (site.token_a,site.token_b):
        site.links.update_user(token,{'user_name':'Анна','phone':phone})
        site.links.set_access_expires(token,1)
    identity=products.identity
    identity.attach_console_account('tenant-a','+15550100910')
    with identity.product.connect() as db:
        versions={d['kind']:d['version'] for d in legal_documents.current(db,legal_documents.PERSON_DOCS)}
    identity.people.register_contact('telegram','8201',phone,versions,discover=False)
    identity.people.update_profile(phone,first_name='Анна',last_name='Смирнова',email='')
    now=datetime.now(timezone.utc)
    products.billing.activate_trial('12',at=now-timedelta(days=8))
    gate=site.branches.get_branch(12).buttons[0].stable_id
    # Seed command receipts directly in the demo database. This touches no hardware.
    for day,volume in enumerate([2,4,3,7,5,4,6]):
        for n in range(volume):
            at=now-timedelta(days=day,minutes=n+1)
            receipt=products.billing.admit(f'gallery-{day}-{n}','12',f'demo-{day}-{n}',gate,at=at,coalesce=False,
                branch_client_id=site.token_a,source='web')
            assert receipt['admitted']
            products.billing.finalize(receipt['command_id'],'command_sent',at=at)
    page,origin,_,_=browser_ui
    browser=page.context.browser
    context=browser.new_context(viewport={'width':390,'height':844},screen={'width':390,'height':844},
                device_scale_factor=3,is_mobile=True,has_touch=True,locale='ru-RU',timezone_id='Europe/Moscow',
                user_agent='Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
    context.route('**/*',lambda route:route.continue_() if urlsplit(route.request.url).hostname=='127.0.0.1' else route.abort())
    mobile=context.new_page()
    composite=browser.new_page(viewport={'width':1600,'height':900})
    OUT.mkdir(parents=True,exist_ok=True)
    def capture(name,title,description,lavender=False):
        mobile.evaluate('document.fonts.ready')
        screen=mobile.screenshot(animations='disabled')
        gallery_card(composite,name,title,description,screen,lavender=lavender)
    try:
        response=mobile.goto(origin+'/opn/'+site.token_a)
        assert response.status==200
        expect(mobile.get_by_role('button',name='Въезд',exact=True)).to_be_visible()
        capture('01-pass','Пропуск готов к визиту','Клиент открывает ссылку и нажимает кнопку въезда. Доступ действует в часы, которые задал филиал.',True)
        ticket=identity.person_bots.handoff('telegram','8201').split('#')[1]
        mobile.goto(origin+'/person/bot/enter#'+ticket)
        mobile.get_by_role('button',name='Продолжить').click()
        expect(mobile.get_by_text('Мои салоны')).to_be_visible()
        expect(mobile.locator('.person-branch')).to_have_count(2)
        capture('02-account','Все филиалы в одном кабинете','Посетитель видит свои пропуска и выбирает, куда приехать. Кабинет можно добавить на экран «Домой».')
        client=site.app.test_client()
        login(client,'tenant-a')
        cookie=client.get_cookie(site.app.config['SESSION_COOKIE_NAME'])
        context.add_cookies([{'name':cookie.key,'value':cookie.value,'url':origin}])
        mobile.goto(origin+'/office/guest')
        expect(mobile.locator('#tempPhone')).to_be_visible()
        capture('03-guest','Гостевой доступ со смартфона','Администратор может выдать разовый пропуск вручную и передать его гостю.',True)
        mobile.goto(origin+'/admin/statistics?view=desktop')
        expect(mobile.locator('#statisticsSummary .stat-card')).to_have_count(4)
        with mobile.expect_response(lambda response: response.url.endswith('/api/statistics/query') and response.ok):
            mobile.locator('[data-period=week]').click()
        expect(mobile.locator('.stats-column')).to_have_count(7)
        expect(mobile.locator('.stats-current').first).to_be_visible()
        expect(mobile.locator('#chartScroll')).to_be_hidden()
        mobile.locator('#statisticsSummary').evaluate("e => e.scrollIntoView({block:'start'})")
        capture('04-analytics','Открытия за неделю','На графике видны команды открытия по дням. Нажмите на день, чтобы посмотреть отдельные команды.')
        logo=mobile.request.get(origin+'/ui/branding/default/icon-512.png')
        assert logo.ok and logo.body().startswith(b'\x89PNG')
        (OUT/'gatebot.png').write_bytes(logo.body())
        copyfile(ROOT/'docs/YCLIENTS_LISTING.md', OUT/'YCLIENTS_LISTING.md')
        with ZipFile(OUT.parent/'GateBot-YCLIENTS.zip','w',compression=ZIP_DEFLATED) as archive:
            for name in ('01-pass.png','02-account.png','03-guest.png','04-analytics.png','gatebot.png','YCLIENTS_LISTING.md'):
                archive.write(OUT/name,name)
    finally:
        composite.close();context.close()
    assert not site.calls
