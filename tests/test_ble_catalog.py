"""Offline administration and shared-gate lookup with synthetic branches."""
import os
import sqlite3
from contextlib import closing

import pytest

from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web, login, post


TAG='Test greenhouse · panel 01'
INVENTORY='/admin/api/ble-beacons'
BRANCH='/admin/api/branches/{}/ble'
LOCATIONS='/admin/api/ble-locations'


def set_feature(products,enabled):
    plan=products.billing.catalog.get('plan','trial')
    products.billing.catalog.save('plan',{**plan,'ble_enabled':enabled},actor='super')


def test_inventory_upgrade_preserves_existing_placements():
    from ble_schema import initialize
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory=sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE ble_beacons(id TEXT PRIMARY KEY,name TEXT NOT NULL);
            CREATE TABLE ble_bindings(beacon_id TEXT PRIMARY KEY REFERENCES ble_beacons(id) ON DELETE CASCADE,phone TEXT NOT NULL);
            CREATE TABLE ble_branch_beacons(branch_id TEXT,beacon_id TEXT REFERENCES ble_bindings(beacon_id) ON DELETE CASCADE,state TEXT);
            INSERT INTO ble_beacons VALUES('test-identifier','Старое имя');
            INSERT INTO ble_bindings VALUES('test-identifier','test-target');
            INSERT INTO ble_branch_beacons VALUES('A','test-identifier','removed');
        """)
        initialize(db)
        code=db.execute('SELECT bind_code FROM ble_beacons').fetchone()[0]
        initialize(db)
        assert len(code)==7 and code==db.execute('SELECT bind_code FROM ble_beacons').fetchone()[0]
        assert tuple(db.execute('SELECT phone,name,location_id FROM ble_bindings').fetchone())==('test-target','Старое имя','gate')
        assert db.execute('SELECT state FROM ble_branch_beacons').fetchone()[0]=='removed'
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'ble_%_old'").fetchall()
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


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
    assert admin.get(BRANCH.format(12)).json=={'enabled':False,'entitled':False,'gates':[],'locations':[],'reset_beacons':[]}
    assert 'тариф' in post(admin,csrf,BRANCH.format(12),{'action':'configure','enabled':True}).json['message']
    create={'action':'create','id':TAG,'bind_code':'GateWest'}
    assert post(admin,csrf,INVENTORY,create).status_code==403
    assert owner.post(INVENTORY,json=create).status_code==403
    assert post(owner,owner_csrf,INVENTORY,{**create,'id':'x'*81}).status_code==400
    assert post(owner,owner_csrf,INVENTORY,create).status_code==200
    assert post(owner,owner_csrf,INVENTORY,create).status_code==400
    set_feature(products,True)
    service=products.ble
    first=admin.get(BRANCH.format(12)).json['gates'][0]
    binding={'action':'bind','bind_code':'gatewest','name':'Въездная метка','location_id':'gate',
             'stable_id':first['stable_id'],'gate_id':first['gate_id']}
    assert post(admin,csrf,BRANCH.format(12),{**binding,'bind_code':'unknown'}).status_code==400
    assert post(admin,csrf,BRANCH.format(12),{**binding,'bind_code':TAG}).status_code==400
    assert post(admin,csrf,BRANCH.format(12),{**binding,'location_id':'office'}).status_code==400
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
    assert service.branch('tenant-b',123)['gates'][0]['beacons']==[
        {'bind_code':'GATEWEST','location_id':'gate','name':'Въездная метка','enabled':True}]
    gate2=web.branches.get_branch(123).buttons[0]
    service.update_branch('tenant-b',123,{**binding,'action':'edit','name':'Наш въезд','location_id':'street',
                                          'stable_id':gate2.stable_id,'gate_id':gate2.id})
    assert service.branch('tenant-a',12)['gates'][0]['beacons'][0]['name']=='Въездная метка'
    assert service.branch('tenant-b',123)['gates'][0]['beacons'][0]['location_id']=='street'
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


def test_reset_beacons_and_location_catalog(hours_web):
    web=hours_web
    products=web.module.product_services()
    products.billing.activate_trial('12')
    set_feature(products,True)
    owner=web.app.test_client()
    owner_csrf=login(owner,'super')
    admin=web.app.test_client()
    csrf=login(admin)
    assert admin.get(LOCATIONS).status_code==403
    details={'name':'У лифта','param1':'выход','param2':'','param3':''}
    assert post(admin,csrf,LOCATIONS,{'action':'create',**details}).status_code==403
    created=post(owner,owner_csrf,LOCATIONS,{'action':'create',**details})
    location=created.json['locations'][-1]
    assert location['param1']=='выход'
    assert post(owner,owner_csrf,LOCATIONS,{'action':'edit',**location,'param2':'2'}).status_code==200
    assert post(owner,owner_csrf,LOCATIONS,{'action':'delete','id':'office'}).status_code==400
    code=post(owner,owner_csrf,INVENTORY,{'action':'create','id':TAG,'bind_code':''}).json['beacons'][0]['bind_code']
    assert len(code)==7
    assert post(owner,owner_csrf,INVENTORY,{'action':'create','id':'duplicate-code','bind_code':code.lower()}).status_code==400
    branch=BRANCH.format(12)
    post(admin,csrf,branch,{'action':'configure','enabled':True})
    reset={'action':'bind_reset','bind_code':code,'name':'Стойка'}
    assert post(admin,csrf,branch,{**reset,'location_id':location['id']}).status_code==400
    result=post(admin,csrf,branch,reset).json
    assert result['reset_beacons']==[{'bind_code':code,'enabled':True,'location_id':'office','name':'Стойка'}]
    assert products.ble.resolve(TAG)==[] and products.ble.branch_ids_for(TAG)==set()
    gate=result['gates'][0]
    binding={'action':'bind','bind_code':code,'stable_id':gate['stable_id'],'gate_id':gate['gate_id'],
             'name':'Южный въезд','location_id':location['id']}
    assert post(admin,csrf,branch,binding).status_code==400
    result=post(admin,csrf,branch,{'action':'toggle_reset','bind_code':code,'enabled':False})
    assert result.json['reset_beacons'][0]['enabled'] is False
    assert post(admin,csrf,branch,{'action':'detach_reset','bind_code':code}).json['reset_beacons']==[]
    assert post(admin,csrf,branch,binding).status_code==200
    assert len(products.ble.resolve(TAG))==1
    assert post(owner,owner_csrf,LOCATIONS,{'action':'delete','id':location['id']}).status_code==400
    assert post(owner,owner_csrf,INVENTORY,{'action':'release','id':TAG}).status_code==200
    assert post(owner,owner_csrf,LOCATIONS,{'action':'delete','id':location['id']}).status_code==200
    assert not web.calls


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in Chromium')
def test_branch_beacon_editor_in_browser(hours_web,browser_ui):
    web=hours_web
    products=web.module.product_services()
    products.billing.activate_trial('12')
    page,origin,expect,errors=browser_ui
    sign_in(page,origin,'super')
    page.goto(origin+'/admin/ble-beacons')
    page.get_by_label('Beacon ID').fill(TAG)
    page.get_by_label('Код привязки').fill('WEST0001')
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
    editor=page.locator('#settingsButtons [data-ble-control]').first
    editor.locator('summary').click()
    editor.get_by_placeholder('Код привязки').fill('WEST0001')
    editor.get_by_placeholder('Имя метки').fill('Западный въезд')
    editor.get_by_label('Расположение метки').select_option('parking')
    editor.get_by_role('button',name='Привязать',exact=True).click()
    expect(editor).to_contain_text('Западный въезд · На парковке')
    enabled.uncheck()
    expect(page.locator('[data-ble-control]')).to_have_count(0)
    page.reload()
    expect(enabled).not_to_be_checked()
    expect(page.locator('[data-ble-control]')).to_have_count(0)
    enabled.check()
    expect(editor).to_contain_text('Западный въезд · На парковке')
    assert len(products.ble.resolve(TAG))==1 and not web.calls and not errors
