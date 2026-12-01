"""Telegram transport for GateBot's shared branch-scoped access service.

The module has no startup side effects. ``run_polling`` works in a supervisor
thread on Windows; no signal handler is installed by python-telegram-bot.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from bot_state import BotStateStore
from polling_lock import PollingAlreadyRunning, polling_lease
from pass_notifications import timely_grant


_RUNTIME: TelegramBot | None = None
_LOOP: asyncio.AbstractEventLoop | None = None
_READY = threading.Event()
_RUNNING = threading.Event()
CLEAR_CHAT = "Очистить чат"
REFRESH_ACCESS = "Обновить доступ"


def _audit(event: str, *, level: str = "INFO", branch_id: Any = None, **details: Any) -> None:
    import logger
    logger.event(event, branch_id=branch_id, level=level, details={"platform": "telegram", **details})


def _observed_bot(token: str, stop_event: threading.Event) -> Any:
    """Observe successful empty polls as well as errors; started != connected."""
    from telegram.ext import ExtBot
    from storage import config

    class ObservedBot(ExtBot):
        async def send_message(self, *args: Any, **kwargs: Any) -> Any:
            message = await super().send_message(*args, **kwargs)
            if _RUNTIME is not None and message.chat.type == "private":
                _RUNTIME.track_message(str(message.chat.id), message)
            return message

        async def get_updates(self, *args: Any, **kwargs: Any) -> Any:
            try:
                result = await super().get_updates(*args, **kwargs)
            except Exception as exc:
                _READY.clear()
                _audit("BOT_POLL_ERROR", level="WARNING", error_type=type(exc).__name__)
                raise
            if _RUNNING.is_set() and not stop_event.is_set():
                if not _READY.is_set():
                    _audit("BOT_POLL_READY")
                _READY.set()
            return result

    if config.TELEGRAM_PROXY_URL:
        from telegram.request import HTTPXRequest
        return ObservedBot(token=token, request=HTTPXRequest(proxy=config.TELEGRAM_PROXY_URL),
                           get_updates_request=HTTPXRequest(proxy=config.TELEGRAM_PROXY_URL, connection_pool_size=1))
    return ObservedBot(token=token)


def _private_user(update: Any) -> str | None:
    user, chat = update.effective_user, update.effective_chat
    if (user is None or chat is None or chat.type != "private"
            or user.is_bot or not isinstance(user.id, int) or isinstance(user.id, bool)):
        return None
    return str(user.id)


def _action(kind: str, branch_id: Any, button_id: Any) -> str:
    value = f"{kind}:{branch_id}:{button_id}"
    if (not re.fullmatch(r"[ga]:[A-Za-z0-9_-]{1,24}:[A-Za-z0-9_-]{1,32}", value)
            or len(value.encode("utf-8")) > 64):
        raise ValueError("Invalid Telegram branch/button identifier")
    return value


class TelegramBot:
    def __init__(self, service: Any, state: BotStateStore, *, token: str, bot: Any = None,
                 stop_event: threading.Event | None = None) -> None:
        self.service, self.state, self.bot = service, state, bot
        self.stop_event = stop_event or threading.Event()
        self.namespace = "telegram:" + hashlib.sha256(token.encode()).hexdigest()[:16]
        self.workflows = None
        if getattr(service, 'identity', None) is not None:
            from bot_workflows import BotWorkflows
            self.workflows = BotWorkflows(service, state)

    def menu(self, user_id: str, *, page: int = 0, prefix: str = "", branch_id=None) -> tuple[str, Any]:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, WebAppInfo
        from bot_menu import gate_menu
        from storage import config
        text,rows,need_contact=gate_menu(self,'telegram',user_id,page,branch_id,_action)
        mini = WebAppInfo(config.BASE_URL.rstrip('/') + '/mini/telegram') if self.workflows and config.BASE_URL.startswith('https://') else None
        if need_contact:
            buttons = [[KeyboardButton("Поделиться номером",request_contact=True)]]
            keyboard=ReplyKeyboardMarkup(buttons, resize_keyboard=True,one_time_keyboard=True)
        else:
            buttons=[[InlineKeyboardButton(action['label'],url=action.get('url'),
                        callback_data=action.get('callback')) for action in row] for row in rows]
            if mini:
                buttons.append([InlineKeyboardButton('Мини приложение GateBot', web_app=mini)])
            keyboard=InlineKeyboardMarkup(buttons)
        return ((prefix+'\n\n' if prefix else '')+text)[:4000],keyboard

    def track_message(self, user_id, message):
        mid = getattr(message, 'message_id', None)
        if type(mid) is int:
            stamp = getattr(message, 'date', None)
            try:
                self.state.track_chat_message(self.namespace, user_id, mid, stamp.timestamp() if stamp else time.time())
            except Exception as error:
                # The provider may already have delivered this message. Never retry its send for a local bookkeeping failure.
                _audit('BOT_CHAT_HISTORY_ERROR', level='WARNING', error_type=type(error).__name__)

    async def _delete_messages(self, user_id, ids):
        from telegram.error import TelegramError
        if not ids or self.bot is None:
            return
        for offset in range(0, len(ids), 100):
            batch = ids[offset:offset+100]
            try:
                await self.bot.delete_messages(chat_id=int(user_id), message_ids=batch)
            except TelegramError as error:
                _audit('BOT_CHAT_CLEANUP_ERROR', level='WARNING', error_type=type(error).__name__)
                continue
            self.state.forget_chat_messages(self.namespace, user_id, batch)

    async def _send_menu(self, message: Any, user_id: str, *, prefix: str = "", branch_id=None, fresh=False) -> None:
        text, keyboard = self.menu(user_id, prefix=prefix,branch_id=branch_id)
        previous = self.state.get_checkpoint(self.namespace, 'menu:' + user_id, {})
        inline = hasattr(keyboard,'inline_keyboard')
        controls_key = 'controls:' + user_id
        previous_controls = self.state.get_checkpoint(self.namespace, controls_key)
        controls_id = None
        if inline and self.workflows and (fresh or not previous_controls):
            from telegram import ReplyKeyboardMarkup
            controls = ReplyKeyboardMarkup([[CLEAR_CHAT, REFRESH_ACCESS]], resize_keyboard=True, is_persistent=True)
            sent_controls = await message.reply_text('Управление GateBot', reply_markup=controls)
            controls_id = getattr(sent_controls, 'message_id', None)
            if type(controls_id) is int:
                self.state.set_checkpoint(self.namespace, controls_key, controls_id)
        elif not inline and previous_controls:
            self.state.set_checkpoint(self.namespace, controls_key, None)
        if not fresh and previous.get('message_id') and self.bot is not None and inline:
            from telegram.error import BadRequest
            try:
                await self.bot.edit_message_text(chat_id=int(user_id), message_id=previous['message_id'], text=text, reply_markup=keyboard)
                self._remember_menu(user_id, previous['message_id'], text, keyboard)
                return
            except BadRequest as error:
                if 'message is not modified' in str(error).lower():
                    self._remember_menu(user_id, previous['message_id'], text, keyboard)
                    return
                if not any(hint in str(error).lower() for hint in ('message to edit not found',"message can't be edited")):
                    raise
        sent = await message.reply_text(text, reply_markup=keyboard)
        if isinstance(getattr(sent, 'message_id', None), int) and inline:
            self._remember_menu(user_id, sent.message_id, text, keyboard)
        if fresh and self.bot is not None:
            old = [mid for mid in (previous.get('message_id'), previous_controls)
                   if type(mid) is int and mid not in (getattr(sent,'message_id',None), controls_id)]
            await self._delete_messages(user_id, old)

    def _remember_menu(self, user_id, message_id, text, keyboard, *, expected=None):
        from bot_menu import fingerprint, next_refresh
        self.state.set_checkpoint(self.namespace, 'menu:' + user_id, {
            'message_id': message_id, 'fingerprint': fingerprint(text, keyboard.to_dict()),
            'refresh_at': next_refresh(self.service, 'telegram', user_id)}, expected=expected)

    async def _workflow_view(self, message, user_id, view, query=None, *, fresh=False):
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton
        rows = [[InlineKeyboardButton(a['label'], **({'url': a['url']} if a.get('url') else {'callback_data': a['callback']}))]
                for a in view.get('actions', [])]
        rows.append([InlineKeyboardButton('Главное меню', callback_data='m:0')])
        keyboard = InlineKeyboardMarkup(rows)
        if query is not None:
            await query.edit_message_text(view['text'][:4000], reply_markup=keyboard)
        else:
            previous = self.state.get_checkpoint(self.namespace, 'menu:' + user_id, {})
            edited = False
            if not fresh and self.bot is not None and previous.get('message_id'):
                from telegram.error import BadRequest
                try:
                    await self.bot.edit_message_text(chat_id=int(user_id), message_id=previous['message_id'], text=view['text'][:4000], reply_markup=keyboard)
                    edited = True
                except BadRequest as error:
                    if 'message is not modified' in str(error).lower():
                        edited = True
                    elif not any(s in str(error).lower() for s in ('message to edit not found', "message can't be edited")):
                        raise
            if not edited:
                await message.reply_text(view['text'][:4000], reply_markup=keyboard)
        previous = self.state.get_checkpoint(self.namespace, 'menu:' + user_id, {})
        if previous:
            previous['refresh_at'] = time.time() + 300
            self.state.set_checkpoint(self.namespace, 'menu:' + user_id, previous)

    async def refresh_menus(self):
        from bot_menu import fingerprint
        from telegram.error import BadRequest, Forbidden
        count = 0
        for key, previous in self.state.checkpoints(self.namespace, 'menu:'):
            if not previous.get('message_id') or previous.get('refresh_at', 0) > time.time():
                continue
            user_id = key[5:]
            text, keyboard = self.menu(user_id)
            try:
                if fingerprint(text, keyboard.to_dict()) != previous.get('fingerprint'):
                    await self.bot.edit_message_text(chat_id=int(user_id), message_id=previous['message_id'], text=text, reply_markup=keyboard)
                self._remember_menu(user_id, previous['message_id'], text, keyboard, expected=previous)
            except (BadRequest, Forbidden):
                self.state.set_checkpoint(self.namespace, key, {}, expected=previous)
            count += 1
            if count >= 10:
                break

    async def on_start(self, update: Any, context: Any) -> None:
        user_id = _private_user(update)
        if user_id is None or update.effective_message is None:
            return
        message = update.effective_message
        self.track_message(user_id, message)
        if self.workflows:
            self.workflows.restart_menu('telegram', user_id)
        args = context.args or []
        prefix = ""
        if args:
            auth = getattr(getattr(self.service, 'identity', None), 'person_bots', None)
            if auth and args[0].startswith('gbw_'):
                try:
                    view = await asyncio.to_thread(auth.start, 'telegram', user_id, args[0])
                    if view.get('request_contact'):
                        from telegram import KeyboardButton, ReplyKeyboardMarkup
                        keyboard = ReplyKeyboardMarkup([[KeyboardButton('Поделиться номером', request_contact=True)]],
                                                       resize_keyboard=True, one_time_keyboard=True)
                        await message.reply_text(view['text'], reply_markup=keyboard)
                    else:
                        await self._workflow_view(message, user_id, view, fresh=True)
                    return
                except ValueError as error:
                    prefix = str(error)
            else:
                result = await asyncio.to_thread(self.service.bind_token, "telegram", user_id, args[0])
                prefix = result.get("message", "")
        await self._send_menu(message, user_id, prefix=prefix,branch_id='',fresh=True)

    async def on_menu(self, update: Any, context: Any) -> None:
        user_id = _private_user(update)
        if user_id is not None and update.effective_message is not None:
            self.track_message(user_id, update.effective_message)
            if self.workflows:
                self.workflows.restart_menu('telegram', user_id)
            await self._send_menu(update.effective_message, user_id,branch_id='',fresh=True)

    async def on_message(self, update: Any, context: Any) -> None:
        user_id = _private_user(update)
        message = update.effective_message
        if user_id is None or message is None:
            return
        self.track_message(user_id, message)
        if message.contact is None and (message.text or '') in {CLEAR_CHAT, REFRESH_ACCESS}:
            if self.workflows:
                self.workflows.restart_menu('telegram', user_id)
            if message.text == CLEAR_CHAT:
                await self._delete_messages(user_id, self.state.recent_chat_messages(self.namespace, user_id))
            await self._send_menu(message, user_id, branch_id='', fresh=True)
            return
        if self.workflows and message.contact is None:
            try:
                view = await asyncio.to_thread(self.workflows.message, 'telegram', user_id, message.text or '')
            except (ValueError, PermissionError) as error:
                view = {'text': str(error), 'actions': []}
            if view:
                await self._workflow_view(message, user_id, view)
                return
        contact = message.contact
        if contact is not None:
            # Telegram only proves this is the sender's contact when user_id is
            # present and matches. Address-book contacts and forwards do not bind.
            forwarded = any(getattr(message, field, None) is not None for field in (
                "forward_origin", "forward_from", "forward_from_chat", "forward_date",
            ))
            if forwarded or contact.user_id is None or str(contact.user_id) != user_id:
                from telegram import KeyboardButton, ReplyKeyboardMarkup
                await message.reply_text(
                    "Нужен ваш собственный номер. Нажмите «Поделиться номером» в этом боте.",
                    reply_markup=ReplyKeyboardMarkup(
                        [[KeyboardButton("Поделиться номером", request_contact=True)]],
                        resize_keyboard=True, one_time_keyboard=True,
                    ),
                )
                return
            auth = getattr(getattr(self.service, 'identity', None), 'person_bots', None)
            try:
                result = await asyncio.to_thread(auth.own_contact if auth else self.service.bind_verified_phone,
                                                 'telegram', user_id, contact.phone_number)
            except ValueError as error:
                result = {'message': str(error)}
            if 'actions' in result:
                await self._workflow_view(message, user_id, result)
                return
            from telegram import ReplyKeyboardRemove
            await message.reply_text(result.get("message") or "Номер проверен.", reply_markup=ReplyKeyboardRemove())
            await self._send_menu(message, user_id)
            return
        await self._send_menu(
            message, user_id,
            prefix="Для управления используйте кнопки. Введённый вручную номер телефона не подтверждает владельца.",
        )

    async def on_callback(self, update: Any, context: Any) -> None:
        user_id, query = _private_user(update), update.callback_query
        if query is None:
            return
        if self.stop_event.is_set():
            return
        if user_id is None or query.message is None:
            await query.answer("Откройте личный диалог с ботом и обновите меню.")
            return
        value = query.data if isinstance(query.data, str) else ""
        if value.startswith('person:') and self.workflows:
            view = await asyncio.to_thread(self.service.identity.person_bots.callback, 'telegram', user_id, value)
            await query.answer()
            if 'actions' in view:
                await self._workflow_view(query.message, user_id, view, query)
            else:
                await self._send_menu(query.message, user_id, prefix=view['message'])
            return
        if value=='contact:own':
            from telegram import KeyboardButton, ReplyKeyboardMarkup
            await query.answer()
            await query.message.reply_text('Поделитесь своим номером, чтобы получать пропуска всех филиалов.',
                reply_markup=ReplyKeyboardMarkup([[KeyboardButton('Поделиться номером',request_contact=True)]],
                                                  resize_keyboard=True,one_time_keyboard=True))
            return
        if value.startswith('x:') and self.workflows:
            await query.answer()
            event_key = hashlib.sha256(f'admin:{query.id}'.encode()).hexdigest()
            if not self.state.claim(self.namespace, event_key):
                return
            try:
                view = await asyncio.to_thread(self.workflows.action, 'telegram', user_id, value)
            except (ValueError, PermissionError) as error:
                view = {'text': str(error), 'actions': []}
            await self._workflow_view(query.message, user_id, view, query)
            self.state.finish(self.namespace, event_key, 'handled')
            return
        from bot_menu import navigation
        destination=navigation(value)
        if destination:
            from telegram import InlineKeyboardMarkup
            text, keyboard = self.menu(user_id, branch_id=destination[0],page=destination[1])
            await query.answer()
            if isinstance(keyboard, InlineKeyboardMarkup):
                # A repeated refresh can be unchanged; Telegram's BadRequest for
                # that exact condition is harmless, other failures are reported.
                from telegram.error import BadRequest
                try:
                    await query.edit_message_text(text, reply_markup=keyboard)
                except BadRequest as exc:
                    if "message is not modified" not in str(exc).lower():
                        raise
                if type(getattr(query.message, 'message_id', None)) is int:
                    self._remember_menu(user_id, query.message.message_id, text, keyboard)
            else:
                await query.message.reply_text(text, reply_markup=keyboard)
            return
        match = re.fullmatch(r"([ga]):([A-Za-z0-9_-]{1,24}):([A-Za-z0-9_-]{1,32})", value)
        if match is None:
            # This rejects old callbacks containing a raw telephone number.
            await query.answer("Кнопка устарела. Обновите меню командой /menu.")
            return
        kind, branch_id, button_id = match.groups()
        if kind == "a":
            for section in self.service.menu_for_identity("telegram", user_id):
                if str(section["branch_id"]) == branch_id:
                    for button in section.get("buttons", []):
                        if str(button["id"]) == button_id and button.get("type") == "admin":
                            await query.answer()
                            if hasattr(self.service, '_emit'):
                                self.service._emit('admin_contact_requested', branch_id, event_id=str(query.id))
                            await query.message.reply_text(f"{section['branch_name']}\n{button['label']}: {button['phone']}")
                            return
            await query.answer("Контакт филиала недоступен. Обновите меню.")
            return
        event_key = hashlib.sha256(f"callback:{query.id}".encode()).hexdigest()
        claimed = await asyncio.to_thread(self.state.claim, self.namespace, event_key)
        if not claimed:
            await query.answer("Это нажатие уже обработано. Для новой команды нажмите кнопку снова.")
            return
        try:
            from bot_menu import remaining_cooldown
            remaining = remaining_cooldown(self.service.menu_for_identity('telegram', user_id))
            if remaining:
                await query.answer(f'Подождите {remaining} с')
                self.state.finish(self.namespace, event_key, 'handled')
                return
            await query.answer("Проверяю доступ…")
            if self.stop_event.is_set():
                self.state.finish(self.namespace, event_key, "cancelled", "stopping")
                return
            result = await asyncio.to_thread(
                self.service.open_for_identity, "telegram", user_id, branch_id, button_id,
            )
            _audit("BOT_GATE_RESULT", branch_id=branch_id, status=result.get("status", "unknown"), command_id=result.get("command_id"))
            if isinstance(getattr(query.message, 'message_id', None), int):
                text, keyboard = self.menu(user_id, prefix=result.get('message', ''))
                await query.edit_message_text(text, reply_markup=keyboard)
                self._remember_menu(user_id, query.message.message_id, text, keyboard)
                self.state.finish(self.namespace, event_key, 'handled')
                return
            await self._send_menu(
                query.message, user_id,
                prefix=result.get("message") or "Команда обработана. Проверьте состояние ворот.",
            )
        except Exception as exc:
            self.state.finish(self.namespace, event_key, "unknown", type(exc).__name__)
            _audit("BOT_UPDATE_FAILED", level="ERROR", branch_id=branch_id,
                   event_ref=event_key[:16], error_type=type(exc).__name__, outcome="unknown")
            raise
        self.state.finish(self.namespace, event_key, "handled")

    async def notify_access(self, payload: dict[str, Any]) -> bool:
        user_id = payload.get("tg_id")
        if not user_id or not timely_grant(payload.get("event"), payload):
            return False
        try:
            recipient = int(user_id)
        except (TypeError, ValueError):
            return False
        if recipient <= 0:
            return False
        if self.bot is None:
            raise RuntimeError("Telegram bot is not initialized")
        prefix = "Вам предоставлен доступ на парковку."
        text, keyboard = self.menu(str(recipient), prefix=prefix)
        await self.bot.send_message(chat_id=recipient, text=text, reply_markup=keyboard)
        return True

    async def on_error(self, update: Any, context: Any) -> None:
        _audit("BOT_HANDLER_ERROR", level="ERROR", error_type=type(context.error).__name__)
        if update is not None and _private_user(update) is not None and update.effective_message is not None:
            try:
                await update.effective_message.reply_text("Не удалось выполнить действие. Попробуйте ещё раз или свяжитесь с администратором.")
            except Exception:
                _audit("BOT_ERROR_NOTICE_FAILED", level="WARNING")


async def _drain_webhooks(application, inbox, stop_event):
    from telegram import Update
    while not stop_event.is_set() and inbox.wake.is_set():
        data = await asyncio.to_thread(inbox.take)
        if data is not None:
            try:
                update = Update.de_json(data,application.bot)
                await application.process_update(update)
            except Exception as error:
                _audit("BOT_HANDLER_ERROR",level="ERROR",error_type=type(error).__name__)


async def _run(stop_event: threading.Event, service: Any = None, inbox=None) -> None:
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters
    from storage import config
    from access_service import AccessService

    from bot_webhooks import BotInbox
    if not config.BOT_TOKEN:
        raise ValueError("BOT_TOKEN is required")
    # Vendor error strings may contain Telegram's token-bearing URL. Persist
    # safe structured events ourselves instead of raw library tracebacks.
    for name in ("httpx", "httpcore", "telegram"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    application = Application.builder().bot(_observed_bot(config.BOT_TOKEN, stop_event)).build()
    runtime = TelegramBot(
        service if service is not None else AccessService(),
        BotStateStore(Path(config.DATA_DIR) / "bot_state.sqlite3"),
        token=config.BOT_TOKEN, bot=application.bot, stop_event=stop_event,
    )
    if inbox is None:
        inbox=BotInbox.configured('telegram')
    application.add_handler(CommandHandler("start", runtime.on_start))
    application.add_handler(CommandHandler(["menu", "help"], runtime.on_menu))
    application.add_handler(CallbackQueryHandler(runtime.on_callback))
    application.add_handler(MessageHandler(filters.CONTACT | (filters.TEXT & ~filters.COMMAND), runtime.on_message))
    application.add_error_handler(runtime.on_error)

    global _RUNTIME, _LOOP
    initialized = False
    stage = 'initialize'
    _READY.clear()
    try:
        await application.initialize()
        initialized = True
        stage = 'webhook_info'
        webhook = await application.bot.get_webhook_info()
        previous=inbox.check_ownership([webhook.url] if webhook.url else [])
        _RUNTIME, _LOOP = runtime, asyncio.get_running_loop()
        await application.start()
        _RUNNING.set()
        if inbox.url:
            stage='webhook_registration'
            remote_types = getattr(webhook,'allowed_updates',None)
            if (webhook.url!=inbox.url or previous!=inbox.registration(True)
                    or (remote_types and set(remote_types)!={"message","callback_query"})):
                intent=inbox.registration(False)
                if webhook.url:
                    intent['previous_url']=webhook.url
                inbox.remember(intent)
                if not await application.bot.set_webhook(url=inbox.url,secret_token=inbox.secret,
                        allowed_updates=["message","callback_query"],max_connections=1,drop_pending_updates=False):
                    raise RuntimeError('Telegram webhook registration failed')
                inbox.remember(inbox.registration(True))
            inbox.registration_confirmed = True
            _READY.set()
            _audit("BOT_WEBHOOK_READY")
            while not stop_event.is_set():
                await _drain_webhooks(application,inbox,stop_event)
                await asyncio.sleep(0.1)
            return
        if webhook.url:
            if not await application.bot.delete_webhook(drop_pending_updates=False):
                raise RuntimeError('Telegram webhook removal failed')
        await _drain_webhooks(application,inbox,stop_event)
        stage = 'polling'
        # Preserve provider updates while switching our own delivery mode.
        # Gate callbacks acknowledge the live query before any hardware effect.
        await application.updater.start_polling(
            drop_pending_updates=not bool(previous), allowed_updates=["message", "callback_query"],
            timeout=25, bootstrap_retries=0,
        )
        if previous:
            inbox.remember({})
        _audit("BOT_POLLING_STARTED")
        while not stop_event.is_set():
            await asyncio.sleep(0.25)
    except Exception as error:
        error.diagnostic_stage = stage
        raise
    finally:
        _READY.clear()
        _RUNNING.clear()
        _RUNTIME, _LOOP = None, None
        if application.updater is not None and application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        if initialized:
            await application.shutdown()
        else:
            # getMe can time out after PTB has opened its HTTP clients but
            # before Application.initialize succeeds. Application.shutdown is
            # then a no-op; close the bot resources before asyncio closes the
            # Windows event loop. Keep the original startup error actionable.
            try:
                await application.bot.shutdown()
            except Exception as error:
                _audit('BOT_SHUTDOWN_ERROR', level='WARNING', error_type=type(error).__name__)
        _audit("BOT_WEBHOOK_STOPPED" if inbox.url else "BOT_POLLING_STOPPED")


def run_delivery(stop_event: threading.Event | None = None, *, service: Any = None, inbox=None) -> None:
    from storage import config

    if not config.BOT_ENABLED:
        raise RuntimeError("BOT_ENABLED=false: бот отключён в локальной конфигурации.")
    if not config.BOT_TOKEN:
        raise ValueError("BOT_TOKEN is required")
    try:
        with polling_lease("telegram", config.BOT_TOKEN):
            _READY.clear()
            _RUNNING.clear()
            try:
                asyncio.run(_run(stop_event or threading.Event(), service=service, inbox=inbox))
            except Exception as exc:
                _audit("BOT_RUNTIME_ERROR", level="ERROR", error_type=type(exc).__name__)
                raise
    except PollingAlreadyRunning:
        _audit("BOT_START_REFUSED", level="ERROR", reason="polling_already_running")
        raise


def run_polling(stop_event: threading.Event | None = None, *, service: Any = None) -> None:
    from storage import config
    if config.BOT_MODE!='polling':
        raise RuntimeError('Для запуска polling выберите режим polling в системных настройках')
    run_delivery(stop_event, service=service)


def notify_access(payload: dict[str, Any]) -> bool:
    """Synchronous outbox bridge; call from a worker outside the bot loop."""
    if not payload.get("tg_id"):
        return False
    runtime, loop = _RUNTIME, _LOOP
    if runtime is None or loop is None or not loop.is_running() or not _READY.is_set():
        raise RuntimeError("Telegram bot is not running")
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if current_loop is loop:
        raise RuntimeError("Await TelegramBot.notify_access from the Telegram event loop")
    future = asyncio.run_coroutine_threadsafe(runtime.notify_access(payload), loop)
    try:
        return future.result(timeout=15)
    except TimeoutError:
        future.cancel()
        _audit("BOT_NOTIFICATION_ERROR", level="ERROR", branch_id=payload.get("branch_id"), error_type="delivery_timeout")
        raise RuntimeError("Telegram delivery timed out") from None
    except Exception as exc:
        _audit("BOT_NOTIFICATION_ERROR", level="ERROR", branch_id=payload.get("branch_id"), error_type=type(exc).__name__)
        raise


def notify_text(user_id, text, *, actions=None):
    runtime, loop = _RUNTIME, _LOOP
    if runtime is None or loop is None or not loop.is_running() or not _READY.is_set():
        return False
    async def send():
        # Split by Unicode characters conservatively below Telegram's limit.
        for start in range(0, len(text), 3500):
            options = {}
            if actions and start+3500 >= len(text):
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup
                options['reply_markup'] = InlineKeyboardMarkup([[InlineKeyboardButton(a['label'],callback_data=a['callback'])] for a in actions])
            await runtime.bot.send_message(chat_id=int(user_id), text=text[start:start+3500], **options)
        return True
    future = asyncio.run_coroutine_threadsafe(send(), loop)
    try:
        return future.result(timeout=30)
    except TimeoutError:
        future.cancel()
        raise RuntimeError('Telegram delivery result unknown') from None


def refresh_menus():
    if _RUNTIME is not None and _LOOP is not None and _LOOP.is_running() and _READY.is_set():
        future = asyncio.run_coroutine_threadsafe(_RUNTIME.refresh_menus(), _LOOP)
        try:
            future.result(timeout=15)
        except TimeoutError:
            future.cancel()


def status() -> dict[str, Any]:
    from storage import config
    return {"running": _RUNNING.is_set(), "ready": _READY.is_set(), "mode": config.BOT_MODE}


def main() -> None:
    """Compatibility entry point for the application supervisor."""
    run_polling()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        main()
    except KeyboardInterrupt:
        pass
