"""Plain-text service messages. Only the documented placeholder is expanded."""
import os
import re

PASS_TEMPLATE = 'Ваш пропуск GateBot: {link}'
CODE_TEMPLATE = 'GateBot: {code}. Код действует 5 минут. Никому не сообщайте.'


def validate_template(value, placeholder):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 1024:
        raise ValueError('Введите текст шаблона длиной до 1024 символов')
    marker = '{' + placeholder + '}'
    remainder = value.replace(marker, '')
    if marker not in value or '{' in remainder or '}' in remainder:
        raise ValueError('Допустим только обязательный параметр ' + marker)
    if any(ord(ch) < 32 and ch != '\n' or ord(ch) == 127 for ch in value):
        raise ValueError('Недопустимые символы в шаблоне')
    return value.strip()


def verification_code(code):
    return validate_template(os.getenv('VERIFICATION_CODE_TEMPLATE', CODE_TEMPLATE), 'code').replace('{code}', str(code))


def api_code_message(code, template, branch_name='GateBot'):
    """Render only known literal tokens, without interpreting braces in branch names."""
    if not isinstance(template, str) or len(template) > 1024:
        raise ValueError('invalid_template')
    if not template.strip():
        return verification_code(code)
    validate_template(template.replace('{branch_name}', ''), 'code')
    values = {'branch_name': branch_name, 'code': code}
    text = MARKER.sub(lambda tag: values[tag[1]], template.strip())
    if len(text) > 1024 or any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        raise ValueError('invalid_template')
    return text


def pass_link(url):
    return validate_template(os.getenv('PASS_LINK_TEMPLATE', PASS_TEMPLATE), 'link').replace('{link}', url)


CHANNELS = {'telegram':'Telegram Bot', 'max':'MAX Bot', 'sms':'СМС', 'email':'Email',
            'chatpush':'ChatPush', 'yclients':'Рассылка YCLIENTS', 'push':'Push'}
TAGS = {'link':'Ссылка на пропуск', 'client_name':'Имя клиента', 'branch_name':'Название филиала',
        'notice_hours':'За сколько часов до услуги открывается доступ', 'expires_at':'Истекает',
        'pass_hours':'Срок пропуска по записи в часах', 'message':'Ответ администратора или результат команды'}
MARKER = re.compile(r'\{([a-z_]+)\}')


def validate_pass_template(value, channel, event='access_granted'):
    if not isinstance(value, str) or len(value) > 1024 or any(ord(c) < 32 and c != '\n' or ord(c) == 127 for c in value):
        raise ValueError('Укажите текст длиной до 1024 символов')
    value = value.strip()
    if not value:
        return ''
    remainder = MARKER.sub('', value)
    if set(MARKER.findall(value)) - TAGS.keys() - {'pass_until'} or '{' in remainder or '}' in remainder:
        raise ValueError('Используйте теги из списка под полем сообщения')
    if event in ('desk_reply', 'ble_result') and '{message}' not in value:
        raise ValueError('Добавьте тег {message} для текста события')
    if event in ('manual_pass','access_granted') and '{message}' in value:
        raise ValueError('Тег {message} доступен для ответа в чате и результата BLE')
    if event in ('manual_pass','access_granted') and channel != 'push' and '{link}' not in value:
        raise ValueError('Добавьте тег {link} для ссылки на пропуск')
    return value


def branch_message(branch, channel, card, url, *, event='access_granted', message=''):
    from storage import config
    from timeutil import parse_datetime, timezone
    template = branch.get('notice_templates', {}).get(event, {}).get(channel)
    if not template:
        if channel == 'push' and event != 'ble_result':
            from pwa_service import client_push_text
            return client_push_text(event)
        return message or pass_link(url)
    expiry = None if card.get('admin_role_active') else card.get('access_expires')
    until = parse_datetime(expiry).astimezone(timezone(branch.get('timezone'))).strftime('%d.%m.%Y %H:%M') if expiry else 'бессрочно'
    values = {'link': 'Открыть GateBot' if channel == 'push' else url,
              'client_name': card.get('user_name') or 'Клиент', 'branch_name': branch.get('name', ''),
              'notice_hours': str(max(2, config.ACCESS_BEFORE_VISIT_HOURS)), 'expires_at': until, 'pass_until': until,
              'pass_hours': str(branch.get('pass_duration_hours',8)), 'message': message}
    return MARKER.sub(lambda match: values[match[1]], template)
