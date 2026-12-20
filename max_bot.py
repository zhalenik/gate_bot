"""MAX parking bot. MAX updates are handled in their own native schema.

Run explicitly with ``python max_bot.py`` or ``run_polling(stop_event)``.
Imports never start a bot, modify webhook subscriptions, or contact a service.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot_state import BotStateStore
from max_api import MaxApiClient, MaxApiError
from polling_lock import PollingAlreadyRunning, polling_lease


_RUNTIME: MaxBot | None = None
_READY = threading.Event()
_RUNNING = threading.Event()
CALLBACK_MAX_AGE_SECONDS = 120


def _audit(event: str, *, level: str = "INFO", branch_id: Any = None, **details: Any) -> None:
    import logger
    logger.event(event, branch_id=branch_id, level=level, details={"platform": "max", **details})


class _Stopping(Exception):
    pass


def _id(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class IncomingUpdate:
    kind: str
    user_id: str
    chat_id: int | None
    event_key: str
    previous_key: str = ""
    timestamp_ms: int | None = None
    text: str = ""
    start_payload: str = ""
    attachments: tuple[dict[str, Any], ...] = ()
    callback_id: str = ""
    callback_payload: str = ""
    forwarded: bool = False
    has_message: bool = True
    message_id: str = ''


def normalize_update(raw: Any) -> IncomingUpdate | None:
    """Accept only private user events; nullable MAX fields remain nullable."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("update_type")
    if kind not in {"bot_started", "message_created", "message_callback"}:
        return None
    stamp = _id(raw.get("timestamp"))
    text = start_payload = callback_id = callback_payload = ""
    attachments: tuple[dict[str, Any], ...] = ()
    forwarded = False
    has_message = True
    message_id = ''
    old_identity = None

    if kind == "bot_started":
        actor = raw.get("user")
        chat_id = _id(raw.get("chat_id"))
        if isinstance(raw.get("payload"), str):
            start_payload = raw["payload"]
        identity = f"started:{stamp}:{chat_id}"
    else:
        message = raw.get("message")
        if message is not None and not isinstance(message, dict):
            return None
        if message is None:
            # MAX permits a missing callback message when it was deleted.
            # We can acknowledge this callback, but never actuate from it.
            if kind != "message_callback":
                return None
            message = {}
            has_message = False
        recipient = message.get("recipient") or {}
        if not isinstance(recipient, dict):
            return None
        if has_message and recipient.get("chat_type") != "dialog":
            return None
        chat_id = _id(recipient.get("chat_id"))
        body = message.get("body") or {}
        if not isinstance(body, dict):
            return None
        message_id = body.get('mid') if isinstance(body.get('mid'), str) else ''
        if isinstance(body.get("text"), str):
            text = body["text"]
        raw_attachments = body.get("attachments") or []
        if not isinstance(raw_attachments, list):
            return None
        attachments = tuple(a for a in raw_attachments if isinstance(a, dict))
        link = message.get("link")
        forwarded = isinstance(link, dict) and link.get("type") == "forward"
        if kind == "message_callback":
            callback = raw.get("callback")
            if not isinstance(callback, dict) or not isinstance(callback.get("callback_id"), str):
                return None
            actor = callback.get("user")
            callback_id = callback["callback_id"]
            if not callback_id.strip():
                return None
            callback_payload = callback.get("payload") or ""
            if not isinstance(callback_payload, str):
                return None
            stamp = _id(callback.get("timestamp")) or stamp
            # In MAX callback_id identifies the keyboard; the schema does not
            # promise a new ID for every tap. Include the event time and action
            # so pressing the same keyboard later remains a new command.
            identity = json.dumps(
                ["callback", callback_id, stamp, callback_payload],
                ensure_ascii=False, separators=(",", ":"),
            )
            old_identity = json.dumps(["callback",callback_id,stamp,body.get("mid"),callback_payload],
                                      ensure_ascii=False,separators=(",",":"))
        else:
            actor = message.get("sender")
            mid = body.get("mid")
            if not isinstance(mid, str) or not mid:
                mid = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            old_identity = f"message:{mid}:{stamp}"
            identity = f"message:{mid}" if message_id else old_identity

    if not isinstance(actor, dict) or actor.get("is_bot") is True:
        return None
    user_id = _id(actor.get("user_id"))
    if user_id is None or user_id <= 0:
        return None
    # Store a digest, never a contact, access token, or raw callback payload.
    event_key = hashlib.sha256(f"{user_id}:{identity}".encode()).hexdigest()
    previous_key = (hashlib.sha256(f"{user_id}:{old_identity}".encode()).hexdigest()
                    if old_identity and identity != old_identity else '')
    return IncomingUpdate(
        kind=kind, user_id=str(user_id), chat_id=chat_id, event_key=event_key, previous_key=previous_key,
        timestamp_ms=stamp, text=text, start_payload=start_payload,
        attachments=attachments, callback_id=callback_id,
        callback_payload=callback_payload, forwarded=forwarded,
        has_message=has_message, message_id=message_id,
    )


def _contact_payload(update: IncomingUpdate) -> dict[str, Any]:
    contacts = [a for a in update.attachments if a.get("type") == "contact"]
    payload = contacts[0].get("payload") if len(contacts) == 1 else None
    return payload if isinstance(payload, dict) else {}


def verified_contact_phone(update: IncomingUpdate, bot_token: str) -> str | None:
    """Return only a verified sender number, never an address-book entry."""
    verified = _verified_contact(update, bot_token)
    return verified[0] if verified else None


def _verified_contact(update: IncomingUpdate, bot_token: str) -> tuple[str, str] | None:
    """Verify MAX's request_contact HMAC before parsing its exact VCF text."""
    if update.forwarded:
        return None
    payload = _contact_payload(update)
    vcf, proof = payload.get("vcf_info"), payload.get("hash")
    if (not isinstance(vcf, str) or not 1 <= len(vcf) <= 16384
            or not isinstance(proof, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", proof)):
        return None
    expected = hmac.new(bot_token.encode("utf-8"), vcf.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, proof.lower()):
        return None
    info = payload.get("max_info")
    if info is not None:
        if not isinstance(info, dict) or info.get("is_bot") is True:
            return None
        owner_id = _id(info.get("user_id"))
        if owner_id is not None and str(owner_id) != update.user_id:
            return None
    phone, name = _vcard_contact(vcf)
    return (phone, name) if phone else None


def _vcard_contact(vcf: Any) -> tuple[str, str]:
    """Read one number and display name. These fields alone never prove ownership."""
    if not isinstance(vcf, str) or not 1 <= len(vcf) <= 16384:
        return "", ""
    unfolded = re.sub(r"\r?\n[ \t]", "", vcf)
    lines = unfolded.strip().splitlines()
    if (not lines or lines[0] != "BEGIN:VCARD" or lines[-1] != "END:VCARD"
            or lines.count("BEGIN:VCARD") != 1 or lines.count("END:VCARD") != 1):
        return "", ""
    numbers: set[str] = set()
    full_name = structured_name = ""
    for line in lines:
        field, _, content = line.partition(":")
        key = field.split(";", 1)[0].upper()
        if key == "FN":
            full_name = content.strip()
        elif key == "N":
            # vCard N is family;given;additional;prefix;suffix.
            parts = content.split(";")
            structured_name = " ".join(parts[1:3] + parts[:1]).strip()
        match = re.fullmatch(r"(?:item\d+\.)?TEL(?:;[^:]*)?:(.*)", line, re.IGNORECASE)
        if not match:
            continue
        value = match.group(1).strip()
        if value.lower().startswith("tel:"):
            value = value[4:]
        if not re.fullmatch(r"\+?[0-9 ()-]{8,32}", value):
            return "", ""
        digits = re.sub(r"[^0-9]", "", value)
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        elif len(digits) == 10 and digits.startswith("9"):
            digits = "7" + digits
        if not 8 <= len(digits) <= 15:
            return "", ""
        numbers.add("+" + digits)
    if len(numbers) != 1:
        return "", ""
    name = re.sub(r"\\([\\,;])", r"\1", full_name or structured_name)
    return numbers.pop(), " ".join(name.split())


def _action(kind: str, branch_id: Any, button_id: Any) -> str:
    value = f"{kind}:{branch_id}:{button_id}"
    if not re.fullmatch(r"[ga]:[A-Za-z0-9_-]{1,24}:[A-Za-z0-9_-]{1,32}", value):
        raise ValueError("Invalid branch/button identifier")
    return value


def _keyboard(rows: list[list[dict[str, str]]]) -> list[dict[str, Any]]:
    return [{"type": "inline_keyboard", "payload": {"buttons": rows}}]


def _response_mid(response):
    message = response.get('message') if isinstance(response,dict) else None
    body = message.get('body') if isinstance(message,dict) else None
    mid = body.get('mid') if isinstance(body,dict) else None
    return mid if isinstance(mid,str) and mid else None


class MaxBot:
    def __init__(
        self, api: MaxApiClient, service: Any, state: BotStateStore, *,
        token: str, clock: Any = time.time,
    ) -> None:
        self.api, self.service, self.state = api, service, state
        self._token, self._clock = token, clock
        self.namespace = "max:" + hashlib.sha256(token.encode()).hexdigest()[:16]
        self._menu_locks = [threading.RLock() for _ in range(64)]
        self._delete_after = [0.0] * len(self._menu_locks)
        self.workflows = None
        if getattr(service, 'identity', None) is not None:
            from bot_workflows import BotWorkflows
            self.workflows = BotWorkflows(service, state)

    def _lock(self, user_id):
        return self._menu_locks[int(user_id) % len(self._menu_locks)]

    def menu(self, user_id: str, *, page: int = 0, prefix: str = "", branch_id=None, expanded=False) -> dict[str, Any]:
        from bot_menu import gate_menu, show_mini
        text,actions,need_contact=gate_menu(self,'max',user_id,page,branch_id,_action,expanded=expanded)
        rows=[[{'type':'link','text':action['label'],'url':action['url']} if action.get('url') else
               {'type':'callback','text':action['label'],'payload':action['callback']} for action in row]
              for row in actions]
        if need_contact:
            rows.append([{'type':'request_contact','text':'Поделиться номером'}])
        from storage import config
        if self.workflows and show_mini(actions) and config.BASE_URL.startswith('https://') and config.MAX_BOT_USERNAME:
            rows.insert(-1 if expanded else len(rows),[{'type':'open_app','text':'Мини приложение GateBot','web_app':config.MAX_BOT_USERNAME.lstrip('@')}])
        return {'text':((prefix+'\n\n' if prefix else '')+text)[:4000],'attachments':_keyboard(rows) if rows else []}

    def _delete_message(self, user_id, mid):
        # MAX allows two deletions/second in a private dialog. Defer, never sleep in the update thread.
        slot = int(user_id) % len(self._menu_locks)
        if self._delete_after[slot] > time.monotonic():
            self.state.reschedule_cleanup(self.namespace,user_id,[mid],1)
            return
        self._delete_after[slot] = time.monotonic() + .51
        try:
            self.api.delete_message(mid)
        except MaxApiError as error:
            if error.status_code != 404:
                _audit('BOT_CHAT_CLEANUP_ERROR',level='WARNING',api_code=error.code)
                delay = 3600 if error.status_code in {400,403,200} else 60
                self.state.reschedule_cleanup(self.namespace,user_id,[mid],delay)
                return
        self.state.forget_chat_messages(self.namespace,user_id,[mid])

    def _publish(self, user_id, menu, *, chat_id=None, workflow=False, page=0, expanded=False, quiet=False):
        from bot_menu import save_menu, fingerprint
        previous = self.state.get_checkpoint(self.namespace,'menu:'+user_id,{})
        due = self.state.get_checkpoint(self.namespace,'lift:'+user_id)
        target = {'chat_id':chat_id} if chat_id is not None else {'user_id':int(user_id)}
        if quiet:
            target['notify'] = False
        response = self.api.send_message(**target,**menu)
        mid = _response_mid(response)
        if not mid:
            raise MaxApiError('invalid_response',stage='send_message')
        save_menu(self,'max',user_id,mid,fingerprint(menu['text'],menu.get('attachments')),
                  page=page,expanded=expanded,workflow=workflow)
        if due is not None:
            self.state.discard_checkpoint(self.namespace,'lift:'+user_id,expected=due)
        old = previous.get('message_id')
        if old and old != mid and not previous.get('workflow') and hasattr(self.api,'delete_message'):
            self._delete_message(user_id,old)

    def _send(self, update: IncomingUpdate, text: str, *, attachments: Any = None):
        with self._lock(update.user_id):
            self._publish(update.user_id,{'text':text[:4000], 'attachments':attachments},
                          chat_id=update.chat_id,workflow=True)

    def _send_menu(self, update: IncomingUpdate, *, prefix="", branch_id=None, page=0):
        with self._lock(update.user_id):
            menu = self.menu(update.user_id,prefix=prefix,branch_id=branch_id,page=page)
            self._publish(update.user_id,menu,chat_id=update.chat_id,page=page)

    def _workflow_menu(self, view, user_id=None):
        rows = [[{'type': 'link', 'text': a['label'], 'url': a['url']} if a.get('url') else
                 {'type': 'callback', 'text': a['label'], 'payload': a['callback']}] for a in view.get('actions', [])]
        rows.append([{'type': 'callback', 'text': 'Главное меню', 'payload': 'm:0'}])
        return {'text': view['text'][:4000], 'attachments': _keyboard(rows)}

    def _answer_view(self, update, menu, *, workflow=True, page=0, expanded=False):
        from bot_menu import fingerprint, save_menu
        with self._lock(update.user_id):
            previous = self.state.get_checkpoint(self.namespace,'menu:'+update.user_id,{})
            mid = update.message_id
            target = {'chat_id': update.chat_id or update.user_id}
            if mid and mid == previous.get('message_id'):
                self.api.answer_callback(update.callback_id,message=menu,**target)
                save_menu(self,'max',update.user_id,mid,fingerprint(menu['text'],menu.get('attachments')),
                          workflow=workflow,page=page,expanded=expanded)
            else:
                self.api.answer_callback(update.callback_id,**target)
                self._publish(update.user_id,menu,chat_id=update.chat_id,workflow=workflow,page=page,expanded=expanded)

    def refresh_menus(self):
        from bot_menu import due_menus, fingerprint, save_menu
        for user_id, previous, fresh in due_menus(self):
            with self._lock(user_id):
                key = 'menu:'+user_id
                if self.state.get_checkpoint(self.namespace,key,{}) != previous:
                    continue
                page = previous.get('page',0)
                menu = self.menu(user_id,page=page)
                try:
                    if fresh:
                        self._publish(user_id,menu,page=page,quiet=True)
                        continue
                    digest = fingerprint(menu['text'],menu.get('attachments'))
                    if digest != previous.get('fingerprint'):
                        self.api.edit_message(previous['message_id'], **menu)
                    save_menu(self,'max',user_id,previous['message_id'],digest,page=page,previous=previous)
                except MaxApiError as error:
                    if error.status_code in {400,403,404}:
                        self.state.set_checkpoint(self.namespace,key,{})
                        self.state.discard_checkpoint(self.namespace,'lift:'+user_id)
                    else:
                        self.state.set_checkpoint(self.namespace,key,dict(previous,retry_at=time.time()+30))
                    _audit('BOT_MENU_REFRESH_ERROR',level='WARNING',api_code=error.code)
        for user_id, ids in self.state.due_cleanup(self.namespace,10).items():
            with self._lock(user_id):
                current = self.state.get_checkpoint(self.namespace,'menu:'+user_id,{}).get('message_id')
                if current in ids:
                    ids.remove(current)
                    self.state.reschedule_cleanup(self.namespace,user_id,[current],86400)
                for mid in ids:
                    self._delete_message(user_id,mid)

    def _cancel_gate_update(self, raw: Any) -> None:
        update = normalize_update(raw)
        if update and update.kind == "message_callback" and update.callback_payload.startswith("g:"):
            if self.state.claim(self.namespace, update.event_key, previous_key=update.previous_key):
                self.state.finish(self.namespace, update.event_key, "cancelled", "stopping")

    def process_update(self, raw: Any, *, stop_event: threading.Event | None = None) -> None:
        update = normalize_update(raw)
        if update is None:
            return
        if stop_event is not None and stop_event.is_set():
            self._cancel_gate_update(raw)
            return
        # Claim ALL updates before sending, acknowledging or binding. A POST
        # timeout has an ambiguous outcome and must not send a second welcome/
        # menu on replay. GET /updates failures happen before this claim.
        if not self.state.claim(self.namespace, update.event_key, previous_key=update.previous_key):
            return
        try:
            self._dispatch(update, stop_event=stop_event)
        except _Stopping:
            self.state.finish(self.namespace, update.event_key, "cancelled", "stopping")
            _audit("BOT_COMMAND_CANCELLED", reason="stopping")
            return
        except MaxApiError as exc:
            outcome = "unknown" if exc.status_code is None else "failed"
            self.state.finish(self.namespace, update.event_key, outcome, exc.code)
            _audit("BOT_UPDATE_FAILED", level="ERROR", event_kind=update.kind,
                   event_ref=update.event_key[:16], outcome=outcome,
                   api_code=exc.code, http_status=exc.status_code)
            raise
        except Exception as exc:
            self.state.finish(self.namespace, update.event_key, "unknown", type(exc).__name__)
            _audit("BOT_UPDATE_FAILED", level="ERROR", event_kind=update.kind,
                   event_ref=update.event_key[:16], outcome="unknown", error_type=type(exc).__name__)
            raise
        self.state.finish(self.namespace, update.event_key, "handled")

    def _dispatch(self, update: IncomingUpdate, *, stop_event: threading.Event | None = None) -> None:
        if stop_event is not None and stop_event.is_set():
            raise _Stopping()
        if update.kind == "message_callback":
            self._handle_callback(update, stop_event=stop_event)
            return
        if update.kind == "bot_started" or update.text.strip().split(" ", 1)[0].lower() == "/start":
            if self.workflows:
                self.workflows.restart_menu('max', update.user_id)
            token = update.start_payload
            if not token and update.text.strip().startswith("/start "):
                token = update.text.strip().split(maxsplit=1)[1]
            prefix = ""
            if token:
                auth = getattr(getattr(self.service, 'identity', None), 'person_bots', None)
                if auth and token.startswith('gbw_'):
                    try:
                        view = auth.start('max', update.user_id, token)
                        if view.get('request_contact'):
                            self._send(update, view['text'], attachments=_keyboard([
                                [{'type': 'request_contact', 'text': 'Поделиться номером'}]]))
                        else:
                            self._send(update, **self._workflow_menu(view, update.user_id))
                        return
                    except ValueError as error:
                        prefix = str(error)
                else:
                    result = self.service.bind_token("max", update.user_id, token)
                    prefix = result.get("message", "")
            self._send_menu(update, prefix=prefix, branch_id='')
        elif any(a.get("type") == "contact" for a in update.attachments):
            verified = _verified_contact(update, self._token)
            if self.workflows:
                # Address-book entries may be unsigned. Only the form may use these fields.
                number, name = verified or _vcard_contact(_contact_payload(update).get("vcf_info"))
                try:
                    view = self.workflows.handle_contact("max", update.user_id, number, name)
                except (ValueError, PermissionError) as error:
                    view = {"text": str(error), "actions": []}
                if view:
                    self._send(update, **self._workflow_menu(view, update.user_id))
                    return
            if verified is None:
                self._send(update, "Не удалось подтвердить номер. Используйте кнопку «Поделиться номером» в этом боте.", attachments=_keyboard([
                    [{"type": "request_contact", "text": "Поделиться номером"}]
                ]))
            else:
                auth = getattr(getattr(self.service, 'identity', None), 'person_bots', None)
                try:
                    result = (auth.own_contact if auth else self.service.bind_verified_phone)('max', update.user_id, verified[0])
                except ValueError as error:
                    result = {'message': str(error)}
                if 'actions' in result:
                    self._send(update, **self._workflow_menu(result, update.user_id))
                else:
                    self._send_menu(update, prefix=result.get("message", ""))
        elif update.text.strip().lower() in {'/menu', '/help', 'меню', 'помощь', 'обновить доступ'}:
            if self.workflows:
                self.workflows.restart_menu('max', update.user_id)
            self._send_menu(update, branch_id='')
        else:
            prefix = ""
            if self.workflows:
                try:
                    view = self.workflows.message('max', update.user_id, update.text)
                except (ValueError, PermissionError) as error:
                    view = {'text': str(error), 'actions': []}
                if view:
                    menu = self._workflow_menu(view, update.user_id)
                    self._send(update, **menu)
                    return
            if update.text.strip().lower() not in {"/menu", "/help", "меню", "помощь", ""}:
                prefix = "Для управления используйте кнопки. Введённый вручную номер телефона не подтверждает владельца."
            self._send_menu(update, prefix=prefix, branch_id='')

    def _handle_callback(self, update: IncomingUpdate, *, stop_event: threading.Event | None = None) -> None:
        answer = {"chat_id": update.chat_id or update.user_id}
        value = update.callback_payload
        if value.startswith('person:') and self.workflows:
            view = self.service.identity.person_bots.callback('max', update.user_id, value)
            menu = self._workflow_menu(view, update.user_id) if 'actions' in view else self.menu(update.user_id, prefix=view['message'])
            self._answer_view(update,menu,workflow='actions' in view)
            return
        if value=='contact:own':
            self.api.answer_callback(update.callback_id, **answer)
            self._send(update,'Поделитесь своим номером, чтобы получать пропуска всех филиалов.',
                       attachments=_keyboard([[{'type':'request_contact','text':'Поделиться номером'}]]))
            return
        if value.startswith('x:') and self.workflows:
            try:
                view = self.workflows.action('max', update.user_id, value)
            except (ValueError, PermissionError) as error:
                view = {'text': str(error), 'actions': []}
            self._answer_view(update, self._workflow_menu(view, update.user_id))
            return
        from bot_menu import is_current_menu, navigation
        destination=navigation(value)
        if destination or value in ('menu:more','menu:back'):
            if value == 'm:0' and getattr(self.workflows, 'cancel_input', None):
                self.workflows.cancel_input('max', update.user_id)
            expanded = value == 'menu:more'
            branch, page = destination or (None,0)
            with self._lock(update.user_id):
                menu = self.menu(update.user_id,branch_id=branch,page=page,expanded=expanded)
                self._answer_view(update,menu,workflow=False,page=page,expanded=expanded)
            return
        match = re.fullmatch(r"([ga]):([A-Za-z0-9_-]{1,24}):([A-Za-z0-9_-]{1,32})", value)
        if match is None or not update.has_message or (match.group(1) == 'g' and not update.message_id):
            self.api.answer_callback(update.callback_id, notification="Кнопка устарела. Обновите меню командой /menu.", **answer)
            return
        kind, branch_id, button_id = match.groups()
        if kind == "a":
            for section in self.service.menu_for_identity("max", update.user_id):
                if str(section["branch_id"]) == branch_id:
                    for button in section.get("buttons", []):
                        if str(button["id"]) == button_id and button.get("type") == "admin":
                            if hasattr(self.service, '_emit'):
                                self.service._emit('admin_contact_requested', branch_id, event_id=update.event_key)
                            self.api.answer_callback(update.callback_id, **answer)
                            self._send(update, f"{section['branch_name']}\n{button['label']}: {button['phone']}")
                            return
            self.api.answer_callback(update.callback_id, notification="Контакт филиала недоступен. Обновите меню.", **answer)
            return
        age = self._clock() - (update.timestamp_ms / 1000) if update.timestamp_ms is not None else None
        if age is None or age > CALLBACK_MAX_AGE_SECONDS or age < -30:
            self.api.answer_callback(update.callback_id, notification="Команда устарела. Нажмите кнопку ещё раз.", **answer)
            return
        from bot_menu import remaining_cooldown
        remaining = remaining_cooldown(self.service.menu_for_identity('max', update.user_id))
        if remaining:
            self.api.answer_callback(update.callback_id, notification=f'Подождите {remaining} с', **answer)
            return
        self.api.answer_callback(update.callback_id, notification='Проверяю доступ…', **answer)
        if stop_event is not None and stop_event.is_set():
            raise _Stopping()
        result = self.service.open_for_identity("max", update.user_id, branch_id, button_id)
        _audit("BOT_GATE_RESULT", branch_id=branch_id, status=result.get("status", "unknown"), command_id=result.get("command_id"))
        prefix = result.get('message') or 'Команда обработана'
        from bot_menu import save_menu, fingerprint
        with self._lock(update.user_id):
            menu = self.menu(update.user_id,prefix=prefix)
            if is_current_menu(self,update.user_id,update.message_id) and hasattr(self.api,'edit_message'):
                self.api.edit_message(update.message_id, **menu)
                save_menu(self,'max',update.user_id,update.message_id,fingerprint(menu['text'],menu['attachments']))
            else:
                self._publish(update.user_id,menu,chat_id=update.chat_id)

    def notify_access(self, payload: dict[str, Any]) -> bool:
        """Called by the durable outbox; failures propagate as delivery evidence."""
        from pass_notifications import timely_grant
        user_id = payload.get("max_id")
        if not user_id or not timely_grant(payload.get('event'), payload):
            return False
        try:
            recipient = int(user_id)
        except (TypeError, ValueError):
            return False
        if recipient <= 0:
            return False
        return _notify_text(self,str(recipient),'Вам предоставлен доступ на парковку.')

    def poll_once(self, *, stop_event: threading.Event | None = None) -> None:
        marker = self.state.get_checkpoint(self.namespace, "marker")
        batch = self.api.get_updates(marker=marker)
        for index, update in enumerate(batch["updates"]):
            if stop_event is not None and stop_event.is_set():
                # Cancel received physical commands, but retain non-physical
                # events for next startup by leaving the checkpoint unchanged.
                for pending in batch["updates"][index:]:
                    self._cancel_gate_update(pending)
                return
            try:
                self.process_update(update, stop_event=stop_event)
            except MaxApiError as exc:
                if exc.status_code not in {400, 403, 404}:
                    raise
                # A blocked user/deleted callback must not stall updates for all
                # branches. Retryable network/server errors retain the marker.
                _audit("BOT_DELIVERY_REJECTED", level="WARNING", http_status=exc.status_code, api_code=exc.code)
        # The marker is opaque: never add one or commit it before handlers finish.
        if batch.get("marker") is not None and not (stop_event is not None and stop_event.is_set()):
            self.state.set_checkpoint(self.namespace, "marker", batch["marker"])

    def _drain_webhooks(self, inbox, stop_event):
        while inbox.wake.is_set() and not stop_event.is_set():
            data=inbox.take()
            if data is not None:
                try:
                    self.process_update(data,stop_event=stop_event)
                except Exception as error:
                    _audit("BOT_PROCESSING_ERROR",level="ERROR",error_type=type(error).__name__)

    def run(self, stop_event: threading.Event, inbox=None) -> None:
        if stop_event.is_set():
            return
        from bot_webhooks import BotInbox
        if inbox is None:
            inbox=BotInbox('max',self._token,self.state)
        _RUNNING.clear()
        _READY.clear()
        try:
            subscriptions = self.api.get_subscriptions()
        except MaxApiError as exc:
            exc.stage = "subscriptions"
            raise
        urls=[sub.get('url') if isinstance(sub,dict) else None for sub in subscriptions]
        from bot_diagnostics import BotCheckError
        try:
            previous=inbox.check_ownership(urls)
        except BotCheckError:
            _audit("BOT_START_REFUSED",level="ERROR",reason="active_webhook")
            raise MaxApiError("active_webhook",stage="subscriptions") from None
        try:
            self.api.get_me()
        except MaxApiError as exc:
            exc.stage = "get_me"
            raise
        if inbox.url:
            from max_api import UPDATE_TYPES
            remote_types = subscriptions[0].get('update_types') if subscriptions else None
            if urls!=[inbox.url] or previous!=inbox.registration(True) or (remote_types and set(remote_types)!=set(UPDATE_TYPES)):
                # MAX's subscription identifies the URL. Re-create only a
                # checked URL when its address or secret has changed.
                for url in urls:
                    self.api.unsubscribe(url)
                inbox.remember(inbox.registration(False))
                self.api.subscribe(inbox.url,inbox.secret)
                inbox.remember(inbox.registration(True))
            inbox.registration_confirmed = True
            _RUNNING.set()
            _READY.set()
            _audit("BOT_WEBHOOK_READY")
            try:
                while not stop_event.is_set():
                    if inbox.wake.wait(0.25):
                        self._drain_webhooks(inbox,stop_event)
            finally:
                _READY.clear()
                _RUNNING.clear()
                _audit("BOT_WEBHOOK_STOPPED")
            return
        for url in urls:
            self.api.unsubscribe(url)
        if previous:
            inbox.remember({})
        self._drain_webhooks(inbox,stop_event)
        _RUNNING.set()
        _audit("BOT_POLLING_STARTED")
        failures = 0
        try:
            while not stop_event.is_set():
                started = time.monotonic()
                try:
                    self.poll_once(stop_event=stop_event)
                    failures = 0
                    if not stop_event.is_set():
                        if not _READY.is_set():
                            _audit("BOT_POLL_READY")
                        _READY.set()
                except MaxApiError as exc:
                    _READY.clear()
                    if exc.status_code in {401, 403} or exc.code in {
                        "tls_trust_failed", "ca_bundle_invalid", "token_invalid_format",
                    }:
                        raise
                    failures += 1
                    _audit("BOT_POLL_ERROR", level="WARNING", api_code=exc.code,
                           http_status=exc.status_code, stage=exc.stage)
                    stop_event.wait(min(2 ** min(failures, 5), 30))
                except Exception as exc:
                    _READY.clear()
                    failures += 1
                    # Never log raw updates, exception text or traceback local values.
                    _audit("BOT_PROCESSING_ERROR", level="ERROR", error_type=type(exc).__name__)
                    stop_event.wait(min(2 ** min(failures, 5), 30))
                stop_event.wait(max(0.0, 0.3 - (time.monotonic() - started)))
        finally:
            _READY.clear()
            _RUNNING.clear()
            _audit("BOT_POLLING_STOPPED")


def create_bot(service: Any = None) -> MaxBot:
    from storage import config
    from access_service import AccessService

    token = config.MAX_BOT_TOKEN
    api = MaxApiClient(token, base_url=config.MAX_API_BASE_URL, ca_bundle=config.MAX_CA_BUNDLE)
    state = BotStateStore(Path(config.DATA_DIR) / "bot_state.sqlite3")
    return MaxBot(api, service if service is not None else AccessService(), state, token=token)


def run_delivery(stop_event: threading.Event | None = None, *, service: Any = None, inbox=None) -> None:
    from storage import config

    if not config.MAX_BOT_ENABLED:
        raise RuntimeError("MAX_BOT_ENABLED=false: бот отключён в локальной конфигурации.")
    if not config.MAX_BOT_TOKEN:
        raise ValueError("MAX_BOT_TOKEN is required")
    global _RUNTIME
    stop_event = stop_event or threading.Event()
    try:
        with polling_lease("max", config.MAX_BOT_TOKEN):
            _READY.clear()
            _RUNNING.clear()
            runtime = create_bot(service=service)
            _RUNTIME = runtime
            try:
                from bot_webhooks import BotInbox
                runtime.run(stop_event,inbox or BotInbox.configured('max'))
            except MaxApiError as exc:
                _audit("BOT_RUNTIME_ERROR", level="ERROR", api_code=exc.code,
                       http_status=exc.status_code, stage=exc.stage)
                raise
            finally:
                _READY.clear()
                _RUNNING.clear()
                _RUNTIME = None
    except PollingAlreadyRunning:
        _audit("BOT_START_REFUSED", level="ERROR", reason="polling_already_running")
        raise


def run_polling(stop_event: threading.Event | None = None, *, service: Any = None) -> None:
    from storage import config
    if config.MAX_BOT_MODE!='polling':
        raise RuntimeError('Для запуска polling выберите режим polling в системных настройках')
    run_delivery(stop_event, service=service)


def notify_access(payload: dict[str, Any]) -> bool:
    if not payload.get("max_id"):
        return False
    if _RUNTIME is None or not _READY.is_set():
        raise RuntimeError("MAX bot is not running")
    try:
        return _RUNTIME.notify_access(payload)
    except MaxApiError as exc:
        _audit("BOT_NOTIFICATION_ERROR", level="ERROR", branch_id=payload.get("branch_id"),
               api_code=exc.code, http_status=exc.status_code)
        raise


def _notify_text(runtime, user_id, text, actions=None):
    import sqlite3
    from bot_menu import menu_after_notification
    for start in range(0,len(text),3500):
        options = {}
        if actions and start + 3500 >= len(text):
            options['attachments'] = _keyboard([[{'type':'callback','text':a['label'],'payload':a['callback']}]
                                                 for a in actions])
        result = runtime.api.send_message(user_id=int(user_id),text=text[start:start+3500],**options)
        mid = _response_mid(result)
        if mid:
            try:
                runtime.state.track_chat_message(runtime.namespace,user_id,mid,time.time())
            except sqlite3.Error as error:
                _audit('BOT_CHAT_HISTORY_ERROR',level='WARNING',error_type=type(error).__name__)
    menu_after_notification(runtime,user_id)
    return True


def notify_text(user_id, text, *, actions=None):
    runtime = _RUNTIME
    if runtime is None or not _READY.is_set():
        return False
    try:
        return _notify_text(runtime,str(user_id),text,actions)
    except MaxApiError as exc:
        # Recipient IDs and message bodies never belong in operational logs.
        _audit("BOT_NOTIFICATION_ERROR", level="ERROR", api_code=exc.code,
               http_status=exc.status_code)
        raise


def refresh_menus():
    if _RUNTIME is not None and _READY.is_set():
        _RUNTIME.refresh_menus()


def status() -> dict[str, Any]:
    from storage import config
    return {"running": _RUNNING.is_set(), "ready": _READY.is_set(), "mode": config.MAX_BOT_MODE}


def register_webhook(app: Any, bot: MaxBot, *, secret: str, enqueue: Any, path: str = "/webhook/max") -> None:
    """Register a receiver only; callers must supply a durable inbox enqueue.

    This does not subscribe the live bot or start a worker. Production activation
    and reverse-proxy delivery remain a separate, explicit deployment step.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", secret):
        raise ValueError("A valid MAX webhook secret is required")
    if not callable(enqueue):
        raise ValueError("A durable enqueue function is required")
    from bot_webhooks import HEADERS,receive
    app.add_url_rule(path, endpoint="gatebot_max_webhook", view_func=lambda:receive(secret,HEADERS['max'],enqueue), methods=["POST"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        run_polling()
    except KeyboardInterrupt:
        pass
