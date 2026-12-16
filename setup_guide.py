"""Published guide for new branch administrators. Only cabinet pages may be targets."""
import json
import re

from flask import jsonify


PAGES = {
    '/admin/settings#general': 'Филиал · Общие данные',
    '/admin/settings#gates': 'Филиал · Ворота и QR',
    '/admin/settings#phones': 'Филиал · Номера телефонов',
    '/admin/settings#access': 'Филиал · Доступ по пропускам',
    '/admin/settings#notifications': 'Филиал · Уведомления и запросы',
    '/admin/settings#appearance': 'Филиал · Персонализация',
    '/admin/users': 'Клиенты',
    '/admin/add-user': 'Добавить клиента',
    '/admin/temp-link': 'Разовый пропуск',
    '/admin/client-messages': 'Переписка с клиентами',
    '/admin/client-notices': 'Рассылка клиентам',
    '/admin/client-delivery': 'Отправки клиентам',
    '/admin/invitations': 'Администраторы',
    '/admin/notifications': 'Мои события',
    '/admin/notification-settings': 'Мои уведомления',
    '/admin/integrations': 'Интеграции',
    '/admin/statistics': 'Статистика',
    '/admin/subscription': 'Подписка',
    '/admin/tariffs': 'Тарифы',
    '/admin/packages': 'Пакеты',
    '/admin/billing-rules': 'Правила тарификации',
    '/admin/change-password': 'Сменить пароль',
    '/admin/help': 'Помощь',
    '/admin/support': 'Поддержка',
}
ARROWS = {'none', 'top-left', 'top-right', 'bottom-left', 'bottom-right'}


def defaults():
    steps = [
        ('phones', 'Разрешите звонки от GateBot',
         'Передайте номера с пометкой «Звонки на ворота» управляющей компании или добавьте их в список доверенных номеров контроллера.'),
        ('gates', 'Добавьте ворота',
         'Для каждой точки въезда добавьте кнопку, укажите её название и номер контроллера. Стрелками выберите порядок кнопок и сохраните настройки.'),
        ('access', 'Укажите время доступа', 'Выберите срок временного пропуска и рабочие часы филиала.'),
        ('notifications', 'Настройте выдачу и уведомления',
         'Выберите, как сообщать клиентам о пропусках и нужно ли автоматически одобрять их запросы.'),
    ]
    return {
        'intro': {'title': 'Настроить въезд в филиал',
                  'text': 'Гид покажет номера для управляющей компании, кнопки ворот и часы работы пропусков.'},
        'steps': [dict(endpoint='/admin/settings#' + tab, title=title, text=text, x=96, y=94, arrow='none')
                  for tab, title, text in steps],
    }


def _copy(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} — заполните заголовок и текст')
    result = {}
    for field, name, limit in [('title', 'заголовок', 120), ('text', 'текст', 2000)]:
        content = value.get(field)
        if (not isinstance(content, str) or not content.strip() or len(content) > limit
                or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]', content)):
            raise ValueError(f'{label} — введите {name} до {limit} символов')
        result[field] = content.strip()
    return result


def validate(value):
    if not isinstance(value.get('steps'), list):
        raise ValueError('Передайте список шагов')
    result = {'intro': _copy(value.get('intro'), 'Приветствие'), 'steps': []}
    for index, step in enumerate(value['steps'], 1):
        item = _copy(step, f'Шаг {index}')
        if not isinstance(step.get('endpoint'), str) or step['endpoint'] not in PAGES:
            raise ValueError(f'Шаг {index} — выберите страницу кабинета')
        if not isinstance(step.get('arrow'), str) or step['arrow'] not in ARROWS:
            raise ValueError(f'Шаг {index} — выберите направление стрелки')
        if any(type(step.get(key)) is not int or not 0 <= step[key] <= 100 for key in ('x', 'y')):
            raise ValueError(f'Шаг {index} — укажите положение от 0 до 100')
        item.update({key: step[key] for key in ('endpoint', 'arrow', 'x', 'y')})
        result['steps'].append(item)
    return result


def read(db):
    db.execute('CREATE TABLE IF NOT EXISTS branch_setup_guide ('
               'id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, document TEXT NOT NULL)')
    row = db.execute('SELECT revision, document FROM branch_setup_guide WHERE id=1').fetchone()
    if row:
        return dict(json.loads(row['document']), revision=row['revision'])
    return dict(defaults(), revision=0)


def register_routes(bp, *, service, auth_required, super_required, admin, body, render):
    @bp.get('/admin/setup-guide')
    @super_required
    def setup_guide_editor():
        with service('billing').store.connect() as db:
            guide = read(db)
        return render('admin/setup-guide.html', pages=PAGES, guide=guide, defaults=defaults())

    @bp.get('/admin/api/setup-guide')
    @auth_required
    def setup_guide():
        account = admin()
        with service('billing').store.connect() as db:
            guide = read(db)
            if not account.get('is_super'):
                branch = service('branches').get_branch(account['branch_id'])
                if not branch:
                    raise PermissionError
                unavailable = set()
                if not (branch.yclients_enabled or branch.sms_notifications_enabled):
                    unavailable.add('/admin/integrations')
                if any(step['endpoint'] == '/admin/settings#appearance' for step in guide['steps']):
                    if not service('appearance').enabled(branch.branch_id, db):
                        unavailable.add('/admin/settings#appearance')
                guide['steps'] = [step for step in guide['steps'] if step['endpoint'] not in unavailable]
        return jsonify(guide)

    @bp.post('/admin/api/setup-guide')
    @super_required
    def publish_setup_guide():
        data = body()
        document = json.dumps(validate(data), ensure_ascii=False)
        with service('billing').store.connect() as db:
            revision = read(db)['revision']
            if type(data.get('revision')) is not int or data['revision'] != revision:
                return jsonify(message='Гид уже изменён. Обновите страницу перед сохранением.'), 409
            db.execute('INSERT OR REPLACE INTO branch_setup_guide VALUES (1,?,?)', (revision+1, document))
        return jsonify(revision=revision+1)
