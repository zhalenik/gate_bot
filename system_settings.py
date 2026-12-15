"""Super-only settings editor. Saved values are applied by the runtime on startup."""
import secrets
from storage import config
from system_config_bootstrap import SystemConfigStore
from system_settings_catalog import BLOCKS, BLOCK_GROUPS, BY_KEY, FIELDS, GROUPS, MODEM_SEEDS, decode, default_values, encode, encode_setting, validate_effective
from form_validation import FieldError


def _inspect_value(descriptor, value):
    """Reading a legacy environment must not prevent fixing it in the editor."""
    try:
        normalized=encode(descriptor,value)
        return normalized,decode(descriptor,normalized),None
    except ValueError as error:
        # Validation messages contain only field names/rules, never their values.
        return value,value,str(error)


class SystemSettings:
    def __init__(self,identity,store=None):
        self.identity=identity
        self.store=store or SystemConfigStore(project_dir=config.PROJECT_DIR)

    def _super(self,username):
        if self.identity.web_admin(username).get('is_super') is not True:
            raise PermissionError('Нет доступа к системным настройкам')

    def public(self,username,*,include_development=False):
        self._super(username)
        saved=self.store.read()
        configured={**config.SYSTEM_BASE_ENVIRONMENT,**saved['values']}
        target=default_values(configured)
        running=default_values(config.SYSTEM_ACTIVE_ENVIRONMENT)
        redirect='DEV_REGISTRATION_SMS_REDIRECT_ENABLED'
        if configured.get('GATEBOT_ENV') is None and not include_development:
            target[redirect]='false'
        if config.SYSTEM_ACTIVE_ENVIRONMENT.get('GATEBOT_ENV')!='development':
            running[redirect]='false'
        fields=[]
        for descriptor in FIELDS:
            key=descriptor['key']
            if descriptor.get('development_only') and target['GATEBOT_ENV'] != 'development' and not include_development:
                continue
            normalized,value,error=_inspect_value(descriptor,target[key])
            active_normalized,active_value,active_error=_inspect_value(descriptor,running[key])
            changed=normalized!=active_normalized
            from_environment = key in config.SYSTEM_BASE_ENVIRONMENT or (
                key in {'CLIENT_OUTBOUND_ENABLED', 'ADMIN_OUTBOUND_ENABLED'} and 'OUTBOUND_ENABLED' in config.SYSTEM_BASE_ENVIRONMENT)
            field={**descriptor,'source':'saved' if key in saved['values'] else ('environment' if from_environment else 'default'),
                   'overridden':key in saved['values'],'restart_required':changed,
                   'validation_error':error,'active_validation_error':active_error}
            if descriptor['secret']:
                field.update(configured=bool(target[key]),active_configured=bool(running[key]))
                field.pop('default',None)
            else:
                field.update(value=value,active_value=active_value)
                if key in {'GATEBOT_ENV','BOT_ENABLED','BOT_MODE','MAX_BOT_ENABLED','MAX_BOT_MODE'}:
                    _,field['environment_value'],_=_inspect_value(descriptor,config.SYSTEM_BASE_ENVIRONMENT.get(key,descriptor['default']))
            fields.append(field)
        return {'revision':saved['revision'],'groups':GROUPS,'group_order':list(GROUPS),'blocks':BLOCKS,'block_groups':BLOCK_GROUPS,'fields':fields,
                'overridden_keys':[field['key'] for field in FIELDS if field['key'] in saved['values']],
                'restart_required':any(field['restart_required'] for field in fields),
                'restart_keys':[field['key'] for field in fields if field['restart_required']],
                'invalid_keys':[field['key'] for field in fields if field['validation_error']],
                'active_invalid_keys':[field['key'] for field in fields if field['active_validation_error']]}

    def rotate(self, username, target, payload):
        self._super(username)
        key = next((field['key'] for field in FIELDS if field.get('rotation') == target), None)
        if not key or not isinstance(payload, dict) or not isinstance(payload.get('values', {}), dict):
            raise ValueError('Некорректный запрос смены секрета')
        # Generate on the server and persist with the same optimistic revision as the form.
        return self.save(username, {**payload, 'values': {**payload.get('values', {}), key: secrets.token_urlsafe(48)}})

    def save(self,username,payload):
        self._super(username)
        if not isinstance(payload,dict) or set(payload)-{'revision','values','reset','clear'}:
            raise ValueError('Некорректные системные настройки')
        updates=payload.get('values',{});reset=payload.get('reset',[]);clear=payload.get('clear',[])
        if not isinstance(updates,dict) or any(not isinstance(items,list) or any(not isinstance(key,str) for key in items) for items in (reset,clear)):
            raise ValueError('Некорректные изменения настроек')
        keys=set(updates)|set(reset)|set(clear)
        if keys-set(BY_KEY) or set(reset)&(set(updates)|set(clear)) or set(clear)&set(updates):
            raise ValueError('Неизвестные или противоречивые параметры')
        if any(not BY_KEY[key]['secret'] for key in clear):raise ValueError('Удаление секрета применимо только к секретным полям')
        saved=self.store.read()
        if payload.get('revision')!=saved['revision']:raise ValueError('Настройки уже изменились. Обновите страницу')
        values=dict(saved['values'])
        for key in reset:values.pop(key,None)
        for key in clear:values[key]=''
        for key,value in updates.items():
            # Empty password fields mean retain; clearing requires the explicit action.
            if BY_KEY[key]['secret'] and value=='':continue
            values[key]=encode_setting(key,value)
        redirect='DEV_REGISTRATION_SMS_REDIRECT_ENABLED'
        # The runtime deliberately requires explicit development for this option.
        if redirect in updates and values[redirect]=='true' and 'GATEBOT_ENV' not in values and 'GATEBOT_ENV' not in config.SYSTEM_BASE_ENVIRONMENT:
            if 'GATEBOT_ENV' in reset:
                raise FieldError('GATEBOT_ENV','Для тестовой переадресации выберите окружение development')
            values['GATEBOT_ENV']='development'
            keys.add('GATEBOT_ENV')
        effective=default_values({**config.SYSTEM_BASE_ENVIRONMENT,**values})
        if 'TELEGRAM_PROXY_URL' not in keys:
            effective.pop('TELEGRAM_PROXY_URL', None)
        for field in MODEM_SEEDS:
            # A retired single-port environment value must not block edits to unrelated settings.
            effective.pop(field['key'],None)
        if effective['GATEBOT_ENV']!='development':
            for field in FIELDS:
                if field.get('development_only'):
                    effective.pop(field['key'],None)
        validate_effective(effective)
        # Check authorization again immediately before the private mutation.
        with self.identity.product.connect():
            self._super(username)
            self.store.save(values,saved['revision'])
        import logger
        logger.event('SYSTEM_SETTINGS_CHANGED',actor=username,details={'keys':sorted(keys),'restart_required':True})
        return self.public(username)
