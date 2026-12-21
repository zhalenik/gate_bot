"""Mobile Chromium layout at 320 CSS pixels, including standalone app windows."""
import os

import pytest

from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web


pytestmark=pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in Chromium')


def mobile(cdp, height=568):
    # A portrait device keeps the same orientation even when the keyboard
    # shrinks its viewport. CDP otherwise reports the host's landscape screen.
    cdp.send('Emulation.setDeviceMetricsOverride',{'width':320,'height':height,'deviceScaleFactor':2,'mobile':True,
             'screenOrientation':{'type':'portraitPrimary','angle':0}})


def test_statistics_filters_at_320(hours_web,browser_ui):
    web=hours_web
    page,origin,expect,errors=browser_ui
    sign_in(page,origin)
    cdp=page.context.new_cdp_session(page)
    mobile(cdp)
    page.goto(origin+'/admin/statistics?view=desktop')
    expect(page.locator('#statisticsSummary .stat-card')).to_have_count(4)
    filters=page.locator('#statisticsFilters')
    assert page.evaluate('document.documentElement.clientWidth===320')
    for picker in filters.locator('.multi-select').all():
        picker.locator('summary').click()
        search=picker.locator('[type=search]')
        search.fill('поиск')
        assert filters.evaluate("""form => {
          const rect=form.getBoundingClientRect();
          return Array.from(form.querySelectorAll('input,select,summary,.multi-options,button')).filter(el=>el.getClientRects().length).every(el=>{
            const box=el.getBoundingClientRect();
            return box.left>=rect.left-1 && box.right<=rect.right+1 && box.left>=-1 && box.right<=321;
          }) && document.documentElement.scrollWidth<=320;
        }""")
        search.fill('')
        picker.locator('summary').click()
    with page.expect_response('**/admin/api/statistics/query') as report:
        page.get_by_role('button',name='Построить отчёт').click()
    assert report.value.status==200 and not web.calls and not errors


def test_statistics_today_and_previous_command_open_the_same_interval(hours_web,browser_ui):
    web=hours_web
    page,origin,expect,errors=browser_ui
    web.branches.update_settings(123,{'timezone':'Asia/Vladivostok'})
    web.branches.update_settings(12,{'timezone':'Europe/Moscow'})
    billing=web.module.product_services().billing
    for branch in ('12','123'):
        billing.activate_trial(branch,at='2026-12-01T10:00:00Z')
        receipt=billing.admit('demo-'+branch,branch,'client','gate',at='2026-12-05T15:10:00Z',coalesce=False)
        assert receipt['admitted']
    sign_in(page,origin)
    page.clock.set_fixed_time('2026-12-05T18:00:00Z')
    page.goto(origin+'/admin/statistics?view=desktop')
    expect(page.locator('#statisticsSummary .stat-card')).to_have_count(4)
    page.locator('[name=compare_previous]').check()
    with page.expect_response('**/admin/api/statistics/query') as report:
        page.locator('[data-period=today]').click()
    assert report.value.json()['summary']['commands']==2
    expect(page.locator('.stats-delta')).to_have_count(2)
    expect(page.locator('.stats-delta').first).to_have_text('+1')
    def previous_window(response):
        return (response.url.endswith('/admin/api/statistics/records') and
                list(response.request.post_data_json.get('clock_windows',{}))==['Asia/Vladivostok'])
    with page.expect_response(previous_window) as detail:
        page.locator('.stats-delta').last.click()
    assert detail.value.json()['total']==0
    bounds=detail.value.request.post_data_json['clock_windows']
    assert list(bounds)==['Asia/Vladivostok']
    expect(page.locator('#chartScroll')).to_be_hidden()
    with page.expect_response('**/admin/api/statistics/query') as report:
        page.get_by_role('switch',name='Местное время').uncheck()
    assert report.value.request.post_data_json['time_mode']=='moscow' and 'clock_windows' not in report.value.request.post_data_json
    assert not errors and not web.calls


def test_standalone_scrolling_keyboard_and_navigation(hours_web,browser_ui):
    web=hours_web
    page,origin,expect,errors=browser_ui
    web.module.product_services().identity.attach_console_account('tenant-a','+15550100901')
    sign_in(page,origin,'tenant-a')
    cdp=page.context.new_cdp_session(page)
    mobile(cdp)
    scoped='/pwa/'+web.token_a+'/gate'
    cdp.send('Emulation.setTouchEmulationEnabled',{'enabled':True,'maxTouchPoints':5})
    def pinch():
        def points(distance):
            return [{'id':1,'x':150-distance,'y':230},{'id':2,'x':150+distance,'y':230}]
        cdp.send('Input.dispatchTouchEvent',{'type':'touchStart','touchPoints':points(25)})
        for distance in range(30,96,5):
            cdp.send('Input.dispatchTouchEvent',{'type':'touchMove','touchPoints':points(distance)})
        cdp.send('Input.dispatchTouchEvent',{'type':'touchEnd','touchPoints':[]})
        page.evaluate('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)))')
        return page.evaluate('visualViewport.scale')
    for route in (scoped,'/office/clients'):
        page.goto(origin+route)
        assert 'maximum-scale' not in page.locator('meta[name=viewport]').get_attribute('content')
        assert not page.locator('html').evaluate("el=>el.classList.contains('installed-viewport')")
        assert pinch()>1.1
        cdp.send('Emulation.setPageScaleFactor',{'pageScaleFactor':1})
    # Chromium overrides the display-mode media feature only in installed windows.
    cdp.send('Emulation.setEmulatedMedia',{'features':[{'name':'display-mode','value':'standalone'}]})
    if not page.evaluate("matchMedia('(display-mode: standalone)').matches"):
        # Desktop Chromium builds which ignore this emulation setting still
        # support exercising the standalone detection used by iOS home screens.
        page.add_init_script("Object.defineProperty(navigator,'standalone',{get:()=>true});")
    for route,nav,editor in ((scoped,'body.client-pwa-installed','dialog[open] textarea'),('/office/clients','.office-nav','#searchInput')):
        page.goto(origin+route)
        expect(page.locator('.client-pwa-tabs')).to_have_count(0)
        bar=page.locator(nav)
        expect(bar).to_be_visible()
        assert 'maximum-scale=1' in page.locator('meta[name=viewport]').get_attribute('content')
        assert page.locator('html').evaluate("el=>getComputedStyle(el).touchAction==='pan-x pan-y'")
        keyboard_prompt=page.get_by_role('button',name='Не сейчас')
        if keyboard_prompt.is_visible():keyboard_prompt.click()
        assert abs(pinch()-1)<.01
        box=bar.bounding_box()
        assert abs(box['y']+box['height']-568)<=1,route
        scroller=page.locator('body > :is(main,.admin-container)')
        assert scroller.evaluate('el=>el.scrollHeight>el.clientHeight')
        scroller.evaluate('el=>{el.scrollTop=el.scrollHeight}')
        assert scroller.evaluate('el=>el.scrollTop>0')
        assert abs(bar.bounding_box()['y']-box['y'])<=1
        if route==scoped:
            page.get_by_role('button',name='Пожелания и отзывы').click()
        control=page.locator(editor)
        control.focus()
        assert control.evaluate('el=>parseFloat(getComputedStyle(el).fontSize)>=16')
        mobile(cdp,360)
        control.fill('тест поиска')
        page.wait_for_function("selector=>Math.abs(document.querySelector(selector).getBoundingClientRect().bottom-360)<=1",arg=nav)
        control.blur()
        mobile(cdp)
        if route==scoped:
            page.keyboard.press('Escape')
        page.wait_for_function("selector=>Math.abs(document.querySelector(selector).getBoundingClientRect().bottom-568)<=1",arg=nav)
        assert page.evaluate('scrollX===0 && scrollY===0 && document.documentElement.scrollWidth<=320')
        link=page.locator('#preferencesLink') if route==scoped else bar.get_by_role('link',name='События')
        link.click()
        expect(page).to_have_url(origin+('/pwa/'+web.token_a+'/preferences' if route==scoped else '/office/notifications'))
    assert not errors and not web.calls
