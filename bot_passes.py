"""Branch administrator pass menus shared by Telegram and MAX."""
from datetime import timedelta
import hashlib
import json
import re
import time
import uuid

from identity_service import valid_phone
from link_manager import access_is_active, normalize_phone
from message_templates import pass_link
from storage import config
from timeutil import now, parse_datetime, pass_expiry, timezone


KINDS = {'once': 'Разовый', 'temp': 'Временный', 'permanent': 'Постоянный'}
PAGE_SIZE = 15
EXPIRED = 'Действие устарело. Откройте меню филиала заново.'
CHANGED = 'Данные пропуска изменились. Откройте его заново.'


def _version(token, card):
    # Bind buttons to the exact pass, including changes made outside this chat.
    fields = ('branch_id', 'phone', 'user_name', 'gate_access', 'admin_blocked',
              'admin_role_active', 'access_expires', 'is_temporary', 'access_revision',
              'pass_changed_at', 'created')
    raw = json.dumps([token, *(card.get(field) for field in fields)])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _save(flow, platform, user, dialog, phase, **fields):
    dialog.update(fields, phase=phase, expires=time.time()+300, nonce=uuid.uuid4().hex[:24])
    flow._set(platform, user, dialog)


def _consume(flow, platform, user, dialog):
    if not flow.state.discard_checkpoint('dialogs:' + platform, str(user), expected=dialog):
        raise ValueError(EXPIRED)


def _prompt(text, actions=()):
    return {'text': text, 'actions': [*actions, {'label': 'Отмена', 'callback': 'x:cancel'}]}


def _find_client(links, branch_id, phone):
    rows = [(token, card) for token, card in links.get_users_by_phone(phone)
            if str(card['branch_id']) == branch_id]
    # A guest link can coexist with the client's regular card.
    rows = [(token, card) for token, card in rows if not card.get('is_temporary')] or rows
    if len(rows) > 1:
        raise ValueError('У номера несколько записей. Выберите клиента в веб-кабинете.')
    token, card = rows[0] if rows else (None, {})
    if card.get('admin_blocked'):
        raise ValueError('Клиент заблокирован. Снимите блокировку в кабинете.')
    if card.get('admin_role_active'):
        raise ValueError('У администратора уже есть постоянный пропуск.')
    return token, card


def _name(value):
    name = ' '.join((value or '').split())
    return name if len(name) <= 200 and name.isprintable() else ''


def phone_input(flow, platform, user, dialog, phone, name=''):
    try:
        phone = valid_phone(phone)
    except ValueError:
        return _prompt('Не удалось определить один номер. Введите телефон клиента вручную.')
    token, card = _find_client(flow.access.links, dialog['branch_id'], phone)
    existing = _name(card.get('user_name'))
    if card.get('is_temporary') and (existing == 'Гость' or existing.startswith('Гость от ')):
        existing = ''
    _save(flow, platform, user, dialog, 'kind', phone=phone, name=existing or _name(name),
          version=_version(token, card) if token else None)
    return _choices(dialog)


def _choices(dialog):
    return _prompt('\n'.join(filter(None, (dialog['name'], dialog['phone'], 'Выберите тип пропуска.'))),
                   [{'label': label, 'callback': f'x:kind:{kind}:' + dialog['nonce']}
                    for kind, label in KINDS.items()])


def _advance(flow, platform, user, dialog):
    if not dialog['name']:
        _save(flow, platform, user, dialog, 'pass_name')
        return _prompt('Введите имя клиента.')
    if dialog['kind'] == 'temp' and 'days' not in dialog:
        _save(flow, platform, user, dialog, 'pass_days')
        return _prompt('На сколько дней выдать пропуск? Введите число от 1 до 365.')
    branch = flow.access.branches.get_branch(dialog['branch_id'])
    _save(flow, platform, user, dialog, 'grant_review', hours=branch.pass_duration_hours)
    return _review(branch, dialog)


def _review(branch, dialog):
    details = KINDS[dialog['kind']] + ' пропуск'
    if dialog['kind'] == 'once':
        details += ' · ' + str(dialog['hours']) + ' ч.'
    if dialog['kind'] == 'temp':
        details += ' · ' + str(dialog['days']) + ' дн.'
    label = 'Изменить пропуск' if dialog['version'] else 'Выдать пропуск'
    return _prompt('\n'.join((branch.name, dialog['name'], dialog['phone'], details)),
                   [{'label': label, 'callback': 'x:confirm:' + dialog['nonce']}])


def _grant(flow, platform, user, dialog):
    branch_id, phone, kind = dialog['branch_id'], dialog['phone'], dialog['kind']
    links = flow.access.links
    # Match the web writer's lock order. Re-read scope, phone, role and pass
    # inside the same SQLite transaction as creation or modification.
    with links.store.lock, flow.access.identity.product.connect():
        flow._admin(platform, user, branch_id)
        branch = flow.access.branches.get_branch(branch_id)
        token, card = _find_client(links, branch_id, phone)
        if (_version(token, card) if token else None) != dialog['version']:
            raise ValueError(CHANGED)
        if kind == 'once' and branch.pass_duration_hours != dialog['hours']:
            raise ValueError('Срок разового пропуска изменился. Повторите выдачу.')
        _consume(flow, platform, user, dialog)
        expiry = None
        if kind == 'once':
            expiry = pass_expiry(branch)
        elif kind == 'temp':
            expiry = now(branch.timezone) + timedelta(days=dialog['days'])
        promote_guest = card.get('is_temporary') and kind != 'once'
        if token and not promote_guest:
            if dialog['name'] != card.get('user_name'):
                links.update_user(token, {'user_name': dialog['name']})
            links.set_expiry_at(token, expiry)
        else:
            # A new card can inherit paid SMS by default. As in the web form,
            # send its initial link only on the administrator's explicit request.
            if token:
                token = links.promote_guest(token, name=dialog['name'], expiry=expiry)
            else:
                guest = kind == 'once'
                token = links.create_link({'branch_id': branch_id, 'phone': phone,
                                           'user_name': dialog['name'], 'is_temporary': guest,
                                           'access_source': 'guest' if guest else 'manual'}, expires_at=expiry)
            flow.access._emit('access_changed', branch_id, client_name=dialog['name'],
                              message='Пропуск выдан', event_id=dialog['nonce'])
    actions = [{'label': 'К филиалу', 'callback': 'x:branch:' + branch_id}]
    if branch.sms_notifications_enabled:
        offer = {'branch_id': branch_id, 'token': token, 'phone': phone}
        _save(flow, platform, user, offer, 'sms_offer')
        actions.insert(0, {'label': 'Отправить ссылку по СМС', 'callback': 'x:sms:' + offer['nonce']})
    duration = 'до ' + expiry.strftime('%d.%m.%Y %H:%M') if expiry else 'без ограничения срока'
    return {'text': f'Пропуск выдан {duration}.\n' + config.BASE_URL + '/opn/' + token,
            'actions': actions}


def sms_offer(dialog):
    return _prompt('Для отправки СМС нажмите кнопку. Расходуется лимит филиала.\n'
                   + config.BASE_URL + '/opn/' + dialog['token'],
                   [{'label': 'Отправить ссылку по СМС', 'callback': 'x:sms:' + dialog['nonce']}])


def _send_sms(flow, platform, user, dialog):
    branch_id, token = dialog['branch_id'], dialog['token']
    client = flow.access.links.get_link(token)
    if (not client or str(client['branch_id']) != branch_id or not access_is_active(client)
            or normalize_phone(client.get('phone')) != dialog.get('phone')):
        raise ValueError(CHANGED)
    _consume(flow, platform, user, dialog)
    url = config.BASE_URL + '/opn/' + token
    status = 'СМС отключены в настройках филиала.'
    if flow.access.branches.get_branch(branch_id).sms_notifications_enabled:
        result = flow.access.identity._send('sms', client['phone'], pass_link(url), {
            'branch_id': branch_id, 'client_token': token, 'preference_channel': 'sms',
            'event': 'manual_pass', 'idempotency_key': f'bot-pass-sms:{platform}:{user}:' + dialog['nonce']})
        accepted = (result.get('status') in {'success', 'accepted', 'sent', 'queued', 'network_accepted'}
                    and result.get('delivery') != 'simulated')
        status = ('Ссылка принята в очередь СМС.' if accepted else
                  result.get('message') or 'Отправку СМС не удалось подтвердить. Проверьте остаток СМС и связь.')
    return {'text': str(status)[:500] + '\n' + url,
            'actions': [{'label': 'К филиалу', 'callback': 'x:branch:' + branch_id}]}


def _temporary(card):
    return bool(card.get('access_expires') and not card.get('admin_role_active'))


def _pass_list(flow, platform, user, category, branch_id, page):
    flow._admin(platform, user, branch_id)
    flow.cancel_input(platform, user)
    rows = [(token, card) for token, card in flow.access.links.load_links().items()
            if str(card['branch_id']) == branch_id and access_is_active(card)
            and _temporary(card) == (category == 'temp')]
    rows.sort(key=lambda item: ((item[1].get('user_name') or '').casefold(), item[0]))
    page = min(page, max(0, (len(rows)-1)//PAGE_SIZE))
    title = 'Временные пропуска' if category == 'temp' else 'Постоянные пропуска'
    title += ' · ' + str(len(rows)) if rows else '\nДействующих пропусков нет.'
    actions = []
    for token, card in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
        name = (_name(card.get('user_name')) or 'Клиент')[:42]
        phone = '' if card.get('system_phone') else card.get('phone')
        actions.append({'label': name + (' · ' + phone if phone else ''),
                        'callback': f'x:pass:{branch_id}:{page}:' + _version(token, card)})
    if page:
        actions.append({'label': '← Назад', 'callback': f'x:passes:{category}:{branch_id}:{page-1}'})
    if (page+1)*PAGE_SIZE < len(rows):
        actions.append({'label': 'Далее →', 'callback': f'x:passes:{category}:{branch_id}:{page+1}'})
    actions.append({'label': 'К филиалу', 'callback': 'x:branch:' + branch_id})
    return {'text': title, 'actions': actions}


def _card(flow, platform, user, branch_id, page, version):
    flow._admin(platform, user, branch_id)
    for token, card in flow.access.links.load_links().items():
        if str(card['branch_id']) == branch_id and _version(token, card) == version:
            break
    else:
        raise ValueError(CHANGED)
    if not access_is_active(card):
        raise ValueError(CHANGED)
    branch = flow.access.branches.get_branch(branch_id)
    category = 'temp' if _temporary(card) else 'permanent'
    back = f'x:passes:{category}:{branch_id}:{page}'
    lines = [branch.name, card.get('user_name') or 'Клиент']
    if card.get('phone') and not card.get('system_phone'):
        lines.append(card['phone'])
    if _temporary(card):
        expires = parse_datetime(card['access_expires']).astimezone(timezone(branch.timezone))
        lines.append('Действует до ' + expires.strftime('%d.%m.%Y %H:%M'))
    else:
        lines.append('Постоянный пропуск')
    actions = []
    if card.get('admin_role_active'):
        lines.append('Доступ предоставлен по роли администратора.')
        flow.cancel_input(platform, user)
    else:
        dialog = {'branch_id': branch_id, 'token': token, 'version': version, 'back': back}
        _save(flow, platform, user, dialog, 'revoke')
        actions.append({'label': 'Отозвать пропуск', 'callback': 'x:revoke:' + dialog['nonce']})
    actions.append({'label': 'К списку', 'callback': back})
    return {'text': '\n'.join(lines), 'actions': actions}


def _revoke(flow, platform, user, dialog):
    links, branch_id, token = flow.access.links, dialog['branch_id'], dialog['token']
    with links.store.lock, flow.access.identity.product.connect():
        flow._admin(platform, user, branch_id)
        card = links.get_link(token)
        if (not card or str(card['branch_id']) != branch_id or card.get('admin_role_active')
                or not access_is_active(card) or _version(token, card) != dialog['version']):
            raise ValueError(CHANGED)
        _consume(flow, platform, user, dialog)
        links.toggle_user_access(token, False, block=False)
    return {'text': 'Пропуск отозван.', 'actions': [{'label': 'К списку', 'callback': dialog['back']}]}


def action(flow, platform, user, value):
    match = re.fullmatch(r'x:issue:([0-9]{1,24})', value)
    if match:
        flow._admin(platform, user, match[1])
        _save(flow, platform, user, {'branch_id': match[1]}, 'phone')
        return _prompt('Введите телефон клиента или отправьте контакт через меню вложений.')
    match = re.fullmatch(r'x:passes:(temp|permanent):([0-9]{1,24}):([0-9]{1,6})', value)
    if match:
        return _pass_list(flow, platform, user, match[1], match[2], int(match[3]))
    match = re.fullmatch(r'x:pass:([0-9]{1,24}):([0-9]{1,6}):([a-f0-9]{24})', value)
    if match:
        return _card(flow, platform, user, *match.groups())
    match = re.fullmatch(r'x:(kind:(?:once|temp|permanent)|confirm|revoke|sms):([a-f0-9]{24})', value)
    if not match:
        return None
    command, nonce = match.groups()
    dialog = flow._get(platform, user)
    phase = {'confirm': 'grant_review', 'revoke': 'revoke', 'sms': 'sms_offer'}.get(command, 'kind')
    if dialog.get('phase') != phase or dialog.get('nonce') != nonce:
        raise ValueError(EXPIRED)
    flow._admin(platform, user, dialog['branch_id'])
    if command == 'confirm':
        return _grant(flow, platform, user, dialog)
    if command == 'revoke':
        return _revoke(flow, platform, user, dialog)
    if command == 'sms':
        return _send_sms(flow, platform, user, dialog)
    dialog['kind'] = command.split(':')[1]
    return _advance(flow, platform, user, dialog)


def message(flow, platform, user, dialog, text):
    phase = dialog['phase']
    if phase == 'phone':
        return phone_input(flow, platform, user, dialog, text)
    if phase == 'kind':
        return _choices(dialog)
    if phase == 'pass_name':
        name = _name(text)
        if not name or text.strip().startswith('/'):
            return _prompt('Введите имя клиента до 200 символов.')
        dialog['name'] = name
    elif phase == 'pass_days':
        days = text.strip()
        if not re.fullmatch('[0-9]{1,3}', days) or not 1 <= int(days) <= 365:
            return _prompt('Введите целое число от 1 до 365.')
        dialog['days'] = int(days)
    elif phase == 'grant_review':
        return _review(flow.access.branches.get_branch(dialog['branch_id']), dialog)
    elif phase == 'revoke':
        return _prompt('Выберите действие с пропуском.', [{'label': 'К списку', 'callback': dialog['back']}])
    else:
        raise ValueError(EXPIRED)
    return _advance(flow, platform, user, dialog)
