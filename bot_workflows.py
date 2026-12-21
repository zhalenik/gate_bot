"""Shared branch-scoped administrator workflows for both messenger adapters."""
import re
import time
import uuid

import bot_passes
import desk_bot
from storage import config


class BotWorkflows:
    def __init__(self, access, state):
        self.access, self.state = access, state

    def _admin(self, platform, user_id, branch_id=None):
        identity = self.access.identity
        admin = identity.bot_admin(platform, user_id) if identity else None
        if not admin:
            raise PermissionError('Подключите бот из своего кабинета администратора')
        if branch_id is not None:
            if not admin['is_super'] and str(branch_id) not in admin['branch_ids']:
                raise PermissionError('Нет доступа к этому филиалу')
            if not self.access.branches.get_branch(branch_id):
                raise ValueError('Филиал не найден')
        return admin

    def _get(self, platform, user_id):
        value = self.state.get_checkpoint('dialogs:' + platform, str(user_id), {})
        return value if value.get('expires', 0) > time.time() else {}

    def _set(self, platform, user_id, value):
        self.state.set_checkpoint('dialogs:' + platform, str(user_id), value)

    def cancel_input(self, platform, user_id):
        self._set(platform, user_id, {})

    def restart_menu(self, platform, user_id):
        self.cancel_input(platform, user_id)
        self.access.identity.restore_admin_client_binding(platform, user_id)

    def handle_contact(self, platform, user_id, phone, name):
        dialog = self._get(platform, user_id)
        if dialog.get('phase') != 'phone':
            return None
        self._admin(platform, user_id, dialog['branch_id'])
        return bot_passes.phone_input(self, platform, user_id, dialog, phone, name)

    def actions(self, platform, user_id, *, branch_id=None, branch_chooser=False, compact=False):
        admin=self.access.identity.bot_admin(platform,user_id) if self.access.identity else None
        if compact and admin:
            return [{'label':'Меню','callback':'menu:more'}]
        actions = [] if branch_chooser else desk_bot.client_actions(self, platform, user_id, branch_id)
        if admin:
            shared = [item for item in actions if item.get('callback','').startswith('x:share:')]
            actions = [{'label': 'Администрирование', 'callback': 'x:admin:0'}]
            if getattr(self.access, 'desk', None):
                actions.append({'label': 'Переписка с клиентами', 'callback': 'x:inbox:0'})
            actions.append({'label': 'Настройки администратора', 'url': config.BASE_URL + '/admin/notification-settings'})
            if getattr(self.access,'support',None) and admin.get('is_super'):
                actions.append({'label':'Обращения в поддержку','callback':'x:support:0'})
            actions.extend(shared[:14])
        if self._get(platform, user_id):
            actions.append({'label': 'Отменить ввод', 'callback': 'x:cancel'})
        return actions

    def action(self, platform, user_id, value):
        if value == 'x:cancel':
            self._set(platform, user_id, {})
            return {'text': 'Действие отменено', 'actions': []}
        desk_view = desk_bot.handle(self, platform, user_id, value)
        if desk_view is not None:
            return desk_view
        admin = self._admin(platform, user_id)
        match=re.fullmatch(r'x:(support|ticket|reply|close):([0-9]{1,18})',value)
        if match:
            support=getattr(self.access,'support',None)
            if support is None:raise ValueError('Поддержка пока недоступна')
            actor=support.bot_actor(platform,user_id);kind,identifier=match.groups()
            if kind=='support':
                result=support.list_threads(actor['username'],before=None if identifier=='0' else identifier,limit=8)
                actions=[{'label':('● ' if item['unread'] else '')+'№'+str(item['id'])+' · '+item['title'][:45],'callback':'x:ticket:'+str(item['id'])} for item in result['items']]
                if result['next_before']:actions.append({'label':'Следующие обращения','callback':'x:support:'+str(result['next_before'])})
                if identifier!='0':actions.append({'label':'К началу списка','callback':'x:support:0'})
                return {'text':'Обращения в поддержку' if actions else 'Обращений пока нет','actions':actions}
            result=support.messages(actor['username'],identifier,limit=5);thread=result['thread']
            if kind=='reply':
                if not thread['can_reply']:raise PermissionError('Автор больше не имеет доступа к филиалу')
                self._set(platform,user_id,{'phase':'support_reply','thread_id':int(identifier),'nonce':uuid.uuid4().hex,'expires':time.time()+300})
                return {'text':'Ответ в обращение №'+identifier+' · '+thread['title']+'\nВведите текст одним сообщением (до 4000 символов).','actions':[{'label':'Отмена','callback':'x:cancel'}]}
            if kind=='close':support.set_state(actor['username'],identifier,'closed')
            lines=['Обращение №'+identifier+' · '+thread['branch_name']+'\n'+thread['owner_name']+' · '+thread['title']]
            for message in result['messages']:lines.append(('Поддержка' if message['sender_role']=='superadmin' else 'Администратор')+': '+message['text'][:500])
            actions=[{'label':'Ответить','callback':'x:reply:'+identifier}] if thread['can_reply'] else []
            actions.extend([{'label':'Закрыть обращение','callback':'x:close:'+identifier},{'label':'Все обращения','callback':'x:support:0'}])
            if result['messages']:support.mark_read(actor['username'],identifier,result['messages'][-1]['id'])
            return {'text':'\n\n'.join(lines),'actions':actions}
        if re.fullmatch(r'x:admin:[0-9]{1,6}', value):
            self.cancel_input(platform, user_id)
            page = int(value.rsplit(':', 1)[1])
            branches = [b for b in self.access.branches.get_all_branches()
                        if admin['is_super'] or str(b.branch_id) in admin['branch_ids']]
            actions = [{'label': b.name, 'callback': 'x:branch:' + str(b.branch_id)} for b in branches[page*15:(page+1)*15]]
            if page:
                actions.append({'label': '← Назад', 'callback': f'x:admin:{page-1}'})
            if (page+1)*15 < len(branches):
                actions.append({'label': 'Далее →', 'callback': f'x:admin:{page+1}'})
            return {'text': 'Выберите филиал для управления пропусками', 'actions': actions}
        match = re.fullmatch(r'x:branch:([0-9]{1,24})', value)
        if match:
            branch_id = match[1]
            self._admin(platform, user_id, branch_id)
            self.cancel_input(platform, user_id)
            return {'text': self.access.branches.get_branch(branch_id).name, 'actions': [
                {'label': 'Выдать пропуск', 'callback': 'x:issue:' + branch_id},
                {'label': 'Временные пропуска', 'callback': 'x:passes:temp:' + branch_id + ':0'},
                {'label': 'Постоянные пропуска', 'callback': 'x:passes:permanent:' + branch_id + ':0'},
                {'label': 'Выбрать филиал', 'callback': 'x:admin:0'}]}
        view = bot_passes.action(self, platform, user_id, value)
        if view is not None:
            return view
        raise ValueError('Действие устарело. Откройте меню')

    def message(self, platform, user_id, text):
        dialog = self._get(platform, user_id)
        if not dialog:
            return None
        desk_view = desk_bot.input_message(self, platform, user_id, dialog, text)
        if desk_view is not None:
            return desk_view
        self._admin(platform, user_id, dialog.get('branch_id'))
        if dialog.get('phase') == 'sms_offer':
            return bot_passes.sms_offer(dialog)
        if dialog.get('phase')=='support_reply':
            support=getattr(self.access,'support',None)
            if support is None:raise ValueError('Поддержка пока недоступна')
            actor=support.bot_actor(platform,user_id)
            if isinstance(text,str) and text.strip().lower() in {'/menu','/help','меню','помощь'}:
                self._set(platform,user_id,{})
                return {'text':'Ввод ответа отменён','actions':[{'label':'Все обращения','callback':'x:support:0'}]}
            support.send(actor['username'],text,'bot:'+platform+':'+dialog['nonce'],thread_id=dialog['thread_id'])
            if self._get(platform,user_id).get('nonce')==dialog['nonce']:self._set(platform,user_id,{})
            return {'text':'Ответ сохранён в обращении №'+str(dialog['thread_id'])+'. Администратор увидит его в кабинете.',
                    'actions':[{'label':'К обращению','callback':'x:ticket:'+str(dialog['thread_id'])},{'label':'Все обращения','callback':'x:support:0'}]}
        return bot_passes.message(self, platform, user_id, dialog, text)
