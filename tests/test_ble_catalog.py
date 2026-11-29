"""Offline administration and shared-gate lookup with synthetic branches."""
import os

import pytest

from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web, login, post


TAG='Test greenhouse · panel 01'
INVENTORY='/admin/api/ble-beacons'
BRANCH='/admin/api/branches/{}/ble'


def set_feature(products,enabled):
    plan=products.billing.catalog.get('plan','trial')
    products.billing.catalog.save('plan',{**plan,'ble_enabled':enabled},actor='super')


def test_scoped_catalog_inheritance_and_tariff(hours_web):
    web=hours_web
    products=web.module.product_services()
    for branch in ('12','123'):
        products.billing.activate_trial(branch)
    owner=web.app.test_client()
    owner_csrf=login(owner,'super')
    admin=web.app.test_client()
    csrf=login(admin)
    assert admin.get(INVENTORY).status_code==403 and admin.get('/admin/ble-beacons').status_code==403
    assert admin.get(BRANCH.format(123)).status_code==403
    assert post(admin,csrf,BRANCH.format(123),{'action':'configure','enabled':True}).status_code==403
    assert admin.get(BRANCH.format(12)).json=={'enabled':False,'entitled':False,'gates':[]}
    assert 'тариф' in post(admin,csrf,BRANCH.format(12),{'action':'configure','enabled':True}).json['message']
    create={'action':'create','id':TAG,'name':'Въездная метка'}
    assert post(admin,csrf,INVENTORY,create).status_code==403
    assert owner.post(INVENTORY,json=create).status_code==403
    assert post(owner,owner_csrf,INVENTORY,{**create,'id':'x'*81}).status_code==400
    assert post(owner,owner_csrf,INVENTORY,create).status_code==200
    assert post(owner,owner_csrf,INVENTORY,create).status_code==400
    set_feature(products,True)
    service=products.ble
    first=admin.get(BRANCH.format(12)).json['gates'][0]
    binding={'action':'bind','id':TAG,'stable_id':first['stable_id'],'gate_id':first['gate_id']}
    assert post(admin,csrf,BRANCH.format(12),{**binding,'id':'unregistered'}).status_code==400
    assert post(admin,csrf,BRANCH.format(12),{**binding,'gate_id':'stale'}).status_code==400
    assert post(admin,csrf,BRANCH.format(12),{**binding,'phone':'000'}).status_code==400
    assert post(admin,csrf,BRANCH.format(12),binding).status_code==200
    assert service.resolve(TAG)==[]
    configure={'action':'configure','enabled':True}
    post(admin,csrf,BRANCH.format(12),configure)
    assert [row['branch_id'] for row in service.resolve(TAG)]==['12']
    gate2=web.branches.get_branch(123).buttons[0]
    with pytest.raises(ValueError,match='другим воротам'):
        service.update_branch('tenant-b',123,{**binding,'stable_id':gate2.stable_id,'gate_id':gate2.id})
    with web.branches.store.transaction() as branches:
        phone=branches['12']['buttons'][0]['phone']
        branches['123']['buttons'][0]['phone']='8'+phone[2:]
    service.update_branch('tenant-b',123,configure)
    assert {r['branch_id'] for r in service.resolve(TAG)}=={'12','123'}
    assert service.branch('tenant-b',123)['gates'][0]['beacons']==[{'id':TAG,'name':'Въездная метка','enabled':True}]
    service.update_branch('tenant-a',12,{**binding,'action':'toggle','enabled':False})
    assert [r['branch_id'] for r in service.resolve(TAG)]==['123']
    service.update_branch('tenant-a',12,{**binding,'action':'detach'})
    assert service.branch('tenant-a',12)['gates'][0]['beacons']==[]
    assert [r['branch_id'] for r in service.resolve(TAG)]==['123']
    service.update_branch('tenant-a',12,binding)
    set_feature(products,False)
    assert service.resolve(TAG)==[] and service.branch('tenant-a',12)['gates']==[]
    set_feature(products,True)
    products.billing.cancel_subscription('12',actor='super',immediate=True,confirm_burn=True)
    assert [r['branch_id'] for r in service.resolve(TAG)]==['123']
    with web.branches.store.transaction() as branches:
        branches['123']['enabled']=False
    assert service.resolve(TAG)==[]
    service.update_inventory('super','release',TAG)
    assert service.inventory('super')[0]['phone'] is None and not web.calls


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in Chromium')
def test_branch_beacon_editor_in_browser(hours_web,browser_ui):
    web=hours_web
    products=web.module.product_services()
    products.billing.activate_trial('12')
    page,origin,expect,errors=browser_ui
    sign_in(page,origin,'super')
    page.goto(origin+'/admin/ble-beacons')
    page.get_by_label('Beacon ID').fill(TAG)
    page.get_by_label('Имя метки').fill('Западный въезд')
    page.get_by_role('button',name='Добавить метку').click()
    expect(page.locator('#bleInventory')).to_contain_text(TAG)
    sign_in(page,origin,'tenant-a')
    page.goto(origin+'/admin/settings#gates')
    page.get_by_role('tab',name='Ворота и QR').click()
    enabled=page.get_by_label('Использовать BLE-метки в филиале')
    enabled.check()
    expect(page.locator('#bleNotice')).to_contain_text('тариф')
    expect(page.locator('[data-ble-control]')).to_have_count(0)
    set_feature(products,True)
    page.reload()
    enabled.check()
    expect(page.locator('#bleNotice')).to_contain_text('сохранены')
    page.locator('[data-ble-control] summary').click()
    page.get_by_placeholder('Beacon ID').fill(TAG)
    page.get_by_role('button',name='Привязать',exact=True).click()
    expect(page.locator('[data-ble-control]')).to_contain_text('Западный въезд')
    assert len(products.ble.resolve(TAG))==1 and not web.calls and not errors
