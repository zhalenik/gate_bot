"""Branch selection and refresh timing for the two private bot menus."""
import hashlib
import json
import time
import re
from timeutil import parse_datetime


def navigation(payload):
    match=re.fullmatch(r'(?:m|(b):([0-9]{1,24})):(\d{1,6})',payload)
    return (match[2] or '',int(match[3])) if match else None


def remaining_cooldown(sections):
    return max((int(s.get('retry_after') or 0) for s in sections), default=0)


def gate_menu(bot, platform, user_id, page, branch_id, gate_action):
    sections=bot.service.menu_for_identity(platform,user_id)
    active={str(s['branch_id']):s for s in sections if s.get('active')}
    checkpoint='branch:'+str(user_id)
    if branch_id is None:
        branch_id=bot.state.get_checkpoint(bot.namespace,checkpoint,'')
    else:
        bot.state.set_checkpoint(bot.namespace,checkpoint,branch_id if branch_id in active else '')
    choosing=len(active)>1 and branch_id not in active
    selected=active.get(branch_id) if len(active)>1 else next(iter(active.values()),None)
    nav='b:'+str(selected['branch_id'])+':' if selected and len(active)>1 else 'm:'
    actions=[]
    remaining=remaining_cooldown(sections)
    if choosing:
        for key,section in sorted(active.items(),key=lambda pair:(pair[1]['branch_name'].casefold(),pair[0])):
            actions.append({'label':section['branch_name'][:128],'callback':'b:'+key+':0'})
    else:
        for section in ([selected] if len(active)>1 else sections):
            for button in section['buttons']:
                kind=button['type']
                if kind=='admin' and bot.workflows and getattr(bot.service,'desk',None):
                    continue
                if kind!='admin' and (kind!='gate' or not section['active']):
                    continue
                label=(button['label'] if section==selected else section['branch_name']+' · '+button['label'])[:128]
                payload=gate_action('g' if kind=='gate' else 'a',section['branch_id'],button['id'])
                if kind=='gate':
                    if remaining:
                        continue
                    label='🚧 '+label
                    if platform == 'telegram' and button.get('index'):
                        label = f"{label[:116]} ({button['index']})"
                actions.append({'label':label,'callback':payload})
    pages=max(1,(len(actions)+19)//20)
    page=min(max(0,page),pages-1)
    rows=[[action] for action in actions[page*20:(page+1)*20]]
    pagination=[]
    if page>0:
        pagination.append({'label':'← Назад','callback':nav+str(page-1)})
    if page+1<pages:
        pagination.append({'label':'Далее →','callback':nav+str(page+1)})
    if pagination:
        rows.append(pagination)
    if selected and len(active)>1:
        rows.append([{'label':'Все филиалы','callback':'m:0'}])
    extras=bot.workflows.actions(platform,user_id,branch_id=selected['branch_id'] if len(active)>1 and selected else None,
                                branch_chooser=choosing) if bot.workflows else []
    rows.extend([action] for action in extras[:20])
    people=getattr(getattr(bot.service,'identity',None),'people',None)
    known_phone=people.bot_phone(platform,user_id) if people else None
    person_bots=getattr(getattr(bot.service,'identity',None),'person_bots',None)
    if person_bots and known_phone and people.is_registered(known_phone):
        rows.append([{'label':'Личный кабинет','callback':'person:web'}])
    elif person_bots and known_phone:
        rows.append([{'label':'Завершить регистрацию','callback':'person:register'}])
    need_contact=not sections and not known_phone
    if people and not known_phone and (sections or extras):
        rows.append([{'label':'Подтвердить номер для всех филиалов','callback':'contact:own'}])
    if choosing:
        text='Выберите филиал.'
    elif selected:
        text=selected['branch_name']+ (' · Выберите ворота.' if not remaining else '')
    elif need_contact:
        text='Поделитесь своим номером, чтобы GateBot мог найти ваш профиль.'
    else:
        text='На данный момент у вас нет действующих пропусков ни в один филиал партнёров GateBot. Вы получите пропуск и уведомление в день визита автоматически.'
        if known_phone and sections:
            names=sorted({s['branch_name'] for s in sections}, key=str.casefold)
            text+='\nВаш номер найден в списке клиентов: '+', '.join(names)+'.'
    if remaining:
        text+=f'\n⏱ Подождите {remaining} с'
    if pages>1:
        text+=f' Страница {page+1} из {pages}.'
    if bot.workflows:
        rows.sort(key=lambda row: any(action.get('callback','').startswith(('g:', 'b:')) for action in row))
    return text,rows,need_contact and not extras


def fingerprint(text, keyboard):
    return hashlib.sha256(json.dumps([text, keyboard], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def is_current_menu(bot, user_id, message_id):
    previous = bot.state.get_checkpoint(bot.namespace, 'menu:' + user_id, {})
    return bool(message_id and previous.get('message_id') == message_id and not previous.get('workflow'))


def access_rows(bot, platform, user_id):
    """Keep the live branch selector or gate controls below the current task."""
    _, rows, _ = gate_menu(bot, platform, str(user_id), 0, None,
                           lambda kind, branch, button: f'{kind}:{branch}:{button}')
    return [row for row in rows if any(action.get('callback', '').startswith(('g:', 'b:')) for action in row)]


def next_refresh(service, platform, user_id):
    stamp = time.time()
    due = stamp + 60
    for section in service.menu_for_identity(platform, user_id):
        if section.get('retry_after'):
            due = min(due, stamp + 1)
        if section.get('active') and section.get('access_expires'):
            due = min(due, max(stamp + .5, parse_datetime(section['access_expires']).timestamp() + .1))
    return due
