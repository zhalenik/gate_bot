"""Installation-owned SIM800C inventory, persisted with the private application DB."""
import json
import math
import os
import re
import sqlite3
from contextlib import closing

from storage import config
from storage.product_store import ProductStore


def default_modem():
    return {'id': 'legacy', 'name': 'SIM800C', 'port': config.SIM800_PORT, 'host_device': '',
            'baudrate': config.SIM800_BAUDRATE, 'command_timeout': config.SIM800_COMMAND_TIMEOUT,
            'call_enabled': True, 'sms_enabled': True, 'call_priority': 1, 'sms_priority': 1,
            'phone': '', 'assign_by_default': True}


def _inventory_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS sim800_inventory (id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL, payload TEXT NOT NULL)')


def _inventory(db):
    has_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sim800_inventory'").fetchone()
    row = db.execute('SELECT revision,payload FROM sim800_inventory WHERE id=1').fetchone() if has_table else None
    if not row:
        return {'revision': 0, 'modems': [default_modem()]}
    modems = [{'phone': '', 'assign_by_default': True, **item} for item in json.loads(row['payload'])]
    return {'revision': row['revision'], 'modems': modems}


def inventory(store=None):
    with (store or ProductStore()).connect() as db:
        return _inventory(db)


def read_modems(store=None):
    return inventory(store)['modems']


def default_routes(db):
    return {row['id']: [kind for kind in ('call', 'sms') if row[kind + '_enabled']]
            for row in _inventory(db)['modems'] if row['assign_by_default'] and (row['call_enabled'] or row['sms_enabled'])}


def assigned_routes(branch, rows):
    """Resolve saved assignments, including branches saved by earlier versions."""
    routes = branch.get('modem_routes')
    if routes is None:
        selected = branch.get('modem_ids')
        routes = {row['id']: ('call', 'sms') for row in rows if selected is None or row['id'] in selected}
    return {row['id']: [kind for kind in ('call', 'sms') if kind in routes[row['id']] and row[kind + '_enabled']]
            for row in rows if row['id'] in routes}


def branch_modems(branch_id):
    if branch_id is None:
        return None
    from branch_manager import BranchManager
    manager = BranchManager()
    row = manager.store.read_entry(branch_id)
    if row is None:
        return {}
    # A worker can be called while a web request still owns the billing
    # transaction. Routing is a read; never wait for a SQLite writer here.
    path = (manager.store.path.parent / 'application.sqlite3').resolve()
    pending = ProductStore.connection_for(path)
    if pending is not None:
        rows = _inventory(pending)['modems']
    elif path.is_file():
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = _inventory(db)['modems']
    else:
        rows = [default_modem()]
    return assigned_routes(row, rows)


def check_routes(routes, inventory_rows):
    if not isinstance(routes, dict) or set(routes) - {row['id'] for row in inventory_rows}:
        raise ValueError('Обновите список модемов филиала')
    for row in inventory_rows:
        kinds = routes.get(row['id'], [])
        if not isinstance(kinds, list) or any(kind not in ('call', 'sms') or not row[kind + '_enabled'] for kind in kinds) or len(set(kinds)) != len(kinds):
            raise ValueError('Выберите только разрешённые функции модема')


def check_assignment(selected, available):
    if (not isinstance(selected, list) or not selected or
            any(not isinstance(key, str) or key not in available for key in selected) or
            len(set(selected)) != len(selected)):
        raise ValueError('Выберите хотя бы один модем из текущего списка')


def check_inventory_assignments(db, ids):
    from storage.sql_documents import read_document
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone():
        for branch in read_document(db, 'branches.json').values():
            assigned = branch.get('modem_routes', branch.get('modem_ids'))
            if assigned is None and not ids or assigned is not None and not set(assigned) <= ids:
                raise ValueError('Перед удалением модема измените назначения в настройках филиалов')


def _device(value, allow_windows):
    if not isinstance(value, str) or len(value) > 256 or value.rsplit('/', 1)[-1] in {'.', '..'}:
        return False
    return bool((allow_windows and re.fullmatch(r'COM[1-9][0-9]*', value, re.I))
                or re.fullmatch(r'/dev/(?:tty(?:USB|ACM|AMA|S)[0-9]+|serial/by-(?:id|path)/[\w.:+-]+|gatebot-[\w-]+)', value))


def save_modems(store, revision, rows):
    if type(revision) is not int or not isinstance(rows, list):
        raise ValueError('Обновите страницу с настройками модемов')
    ids, ports, hosts = set(), set(), set()
    for item in rows:
        if isinstance(item, dict):
            item.setdefault('phone', '')
            item.setdefault('assign_by_default', True)
        if not isinstance(item, dict) or set(item) != set(default_modem()):
            raise ValueError('Заполните настройки каждого модема')
        if not isinstance(item['id'], str) or not re.fullmatch(r'(?:legacy|[a-f0-9]{32})', item['id']) or item['id'] in ids:
            raise ValueError('Некорректный идентификатор модема')
        if not isinstance(item['name'], str) or not 1 <= len(item['name'].strip()) <= 64 or not item['name'].isprintable():
            raise ValueError('Введите название модема (до 64 символов)')
        item['name'] = item['name'].strip()
        if type(item['assign_by_default']) is not bool or not isinstance(item['phone'], str):
            raise ValueError('Проверьте параметры модема')
        if item['phone']:
            from link_manager import normalize_phone
            number = normalize_phone(item['phone'])
            if not number or not re.fullmatch(r'\+?[0-9]{7,15}', number):
                raise ValueError('Введите номер телефона SIM-карты')
            item['phone'] = '+' + number.lstrip('+')
        if not _device(item['port'], True) or (item['host_device'] != '' and not _device(item['host_device'], False)):
            raise ValueError('Укажите COM-порт или путь к последовательному устройству в /dev')
        port = os.path.normcase(os.path.realpath(item['port'])) if os.name != 'nt' else item['port'].casefold()
        host = item['host_device'] or item['port']
        if port in ports or host in hosts:
            raise ValueError('Каждому модему нужен отдельный порт')
        ports.add(port); hosts.add(host); ids.add(item['id'])
        if type(item['baudrate']) is not int or not 1 <= item['baudrate'] <= 921600:
            raise ValueError('Проверьте скорость порта')
        if type(item['command_timeout']) not in (int, float) or not math.isfinite(item['command_timeout']) or not 0.1 <= item['command_timeout'] <= 300:
            raise ValueError('Таймаут команды должен быть от 0,1 до 300 секунд')
        for kind in ('call', 'sms'):
            if type(item[kind+'_enabled']) is not bool or type(item[kind+'_priority']) is not int or not 0 <= item[kind+'_priority'] <= 1000:
                raise ValueError('Приоритет звонков и SMS должен быть от 0 до 1000')
    with store.connect() as db:
        _inventory_table(db)
        current = db.execute('SELECT revision FROM sim800_inventory WHERE id=1').fetchone()
        if (current['revision'] if current else 0) != revision:
            raise ValueError('Список модемов изменён в другом окне. Обновите страницу')
        check_inventory_assignments(db, ids)
        db.execute('INSERT INTO sim800_inventory VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,payload=excluded.payload',
                   (revision + 1, json.dumps(rows, ensure_ascii=False)))
    return {'revision': revision + 1, 'modems': rows}
