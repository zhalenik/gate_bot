"""Branch selection and refresh timing for the two private bot menus."""
import hashlib
import json
import sqlite3
import time
import re
from timeutil import parse_datetime
from bot_state import CHAT_KEEP_SECONDS


def navigation(payload):
    match=re.fullmatch(r'(?:m|(b):([0-9]{1,24})):(\d{1,6})',payload)
    return (match[2] or '',int(match[3])) if match else None


def remaining_cooldown(sections):
    return max((int(s.get('retry_after') or 0) for s in sections), default=0)


def gate_menu(bot, platform, user_id, page, branch_id, gate_action, *, expanded=False):
    sections=bot.service.menu_for_identity(platform,user_id)
    active={str(s['branch_id']):s for s in sections if s.get('active')}
    checkpoint='branch:'+str(user_id)
    if branch_id is None:
        branch_id=bot.state.get_checkpoint(bot.namespace,checkpoint,'')
    else:
        bot.state.set_checkpoint(bot.namespace,checkpoint,branch_id if branch_id in active else '')
    choosing=len(active)>1 and branch_id not in active
    selected=active.get(branch_id) if len(active)>1 else next(iter(active.values()),None)
    extras=bot.workflows.actions(platform,user_id,branch_id=selected['branch_id'] if len(active)>1 and selected else None,
                                 branch_chooser=choosing,compact=not expanded) if bot.workflows else []
    compact=bool(extras and extras[0].get('callback')=='menu:more')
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
                if kind=='admin' and (compact or expanded or (bot.workflows and getattr(bot.service,'desk',None))):
                    continue
                if kind!='admin' and (kind!='gate' or not section['active']):
                    continue
                label=(button['label'] if section==selected else section['branch_name']+' · '+button['label'])[:128]
                payload=gate_action('g' if kind=='gate' else 'a',section['branch_id'],button['id'])
                if kind=='gate' and remaining:
                    continue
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
    if expanded:
        rows=[]
    rows.extend([action] for action in extras[:20])
    people=getattr(getattr(bot.service,'identity',None),'people',None)
    known_phone=people.bot_phone(platform,user_id) if people else None
    person_bots=getattr(getattr(bot.service,'identity',None),'person_bots',None)
    if not compact and person_bots and known_phone and people.is_registered(known_phone):
        rows.append([{'label':'Личный кабинет','callback':'person:web'}])
    elif not compact and person_bots and known_phone:
        rows.append([{'label':'Завершить регистрацию','callback':'person:register'}])
    need_contact=not sections and not known_phone
    if not compact and people and not known_phone and (sections or extras):
        rows.append([{'label':'Подтвердить номер для всех филиалов','callback':'contact:own'}])
    if expanded:
        rows.append([{'label':'Назад','callback':'menu:back'}])
        return 'Меню', rows, False
    if choosing:
        # Messenger clients size inline keyboards to the message. Keep the
        # full prompt on one line and give each branch its own row.
        text='Выберите филиал, чтобы открыть ворота'
    elif selected:
        text=selected['branch_name']+ (' · Выберите ворота.' if not remaining else '')
    elif compact:
        text='GateBot'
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
    return text,rows,need_contact and not extras


def fingerprint(text, keyboard):
    return hashlib.sha256(json.dumps([text, keyboard], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def is_current_menu(bot, user_id, message_id):
    previous = bot.state.get_checkpoint(bot.namespace, 'menu:' + user_id, {})
    return bool(message_id and previous.get('message_id') == message_id and not previous.get('workflow'))


def show_mini(rows):
    return not any(a.get('callback') == 'menu:more' for row in rows for a in row)


def menu_after_notification(bot, user_id):
    """Coalesce bursts. Only the quiet menu is retried, never a delivered notification."""
    try:
        bot.state.set_checkpoint(bot.namespace, 'lift:' + str(user_id), time.time() + 1)
    except sqlite3.Error as error:
        import logger
        logger.event('BOT_MENU_QUEUE_ERROR', level='WARNING',details={
            'platform':bot.namespace.partition(':')[0], 'error_type':type(error).__name__})


def due_menus(bot):
    """Prioritize messages about to expire, then notices and routine edits."""
    now = time.time()
    lifts = {key[5:]: due for key, due in bot.state.checkpoints(bot.namespace, 'lift:')}
    menus = {key[5:]: data for key, data in bot.state.checkpoints(bot.namespace, 'menu:')}
    due = []
    for user in menus.keys() | lifts.keys():
        old = menus.get(user, {})
        if old.get('retry_at', 0) > now:
            continue
        rotate = old.get('rotate_at', float('inf'))
        if rotate <= now:
            due.append((0, rotate, user, old, True))
        elif user in lifts:
            if lifts[user] <= now:
                due.append((1, lifts[user], user, old, True))
        elif old.get('message_id') and old.get('refresh_at', 0) <= now:
            due.append((2, old.get('refresh_at', 0), user, old, False))
    for _, _, user, old, fresh in sorted(due)[:10]:
        yield user, old, fresh


def save_menu(bot, platform, user, mid, content, *, workflow=False, page=0, expanded=False, previous=None):
    """Keep only message references and hashes. An edit does not reset message age."""
    sent = bot.state.message_time(bot.namespace,user,mid)
    if sent is None:
        sent = time.time()
        bot.state.track_chat_message(bot.namespace,user,mid,sent)
    metadata = {'message_id':mid, 'fingerprint':content,
                'refresh_at':time.time()+600 if (workflow or expanded) else next_refresh(bot.service,platform,user),
                'page':page, 'expanded':expanded, 'workflow':workflow}
    if platform == 'telegram':
        metadata['rotate_at'] = sent + CHAT_KEEP_SECONDS
    bot.state.set_checkpoint(bot.namespace,'menu:'+user,metadata,expected=previous)


def next_refresh(service, platform, user_id):
    stamp = time.time()
    due = stamp + 60
    for section in service.menu_for_identity(platform, user_id):
        if section.get('retry_after'):
            due = min(due, stamp + 1)
        if section.get('active') and section.get('access_expires'):
            due = min(due, max(stamp + .5, parse_datetime(section['access_expires']).timestamp() + .1))
    return due
