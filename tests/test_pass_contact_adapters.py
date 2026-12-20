"""Address-book attachments in the administrator dialogue are never login credentials."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot_state import BotStateStore
from max_bot import MaxBot, _vcard_contact
from telegram_bot import TelegramBot
from test_max_bot import API, TOKEN, raw_callback, raw_message
from test_product_integration import product
from test_telegram_bot import incoming


def test_telegram_address_book_contact_and_return_to_menu(product, monkeypatch):
    owner = Mock()
    monkeypatch.setattr(product.services.identity.person_bots, 'own_contact', owner)
    bot = TelegramBot(product.access, BotStateStore(product.root / 'tg.sqlite3'), token='test')
    actor = ('telegram', '91')
    bot.workflows.action(*actor, 'x:issue:10')
    contact = SimpleNamespace(phone_number='9000000000', user_id=88, first_name='Яна', last_name='Иванова')
    update = incoming(contact=contact)
    update.effective_user.id = update.effective_chat.id = 91
    asyncio.run(bot.on_message(update, None))
    rows = update.effective_message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard
    assert [row[0].text for row in rows[:3]] == ['Разовый', 'Временный', 'Постоянный']
    review = bot.workflows.action(*actor, rows[2][0].callback_data)
    assert 'Яна Иванова' in review['text']
    menu = incoming(callback=rows[-1][0].callback_data)
    menu.effective_user.id = menu.effective_chat.id = 91
    asyncio.run(bot.on_callback(menu, None))
    assert bot.workflows.message(*actor, '1') is None
    asyncio.run(bot.on_message(update, None))
    owner.assert_not_called()
    assert not product.links.get_users_by_phone('+79000000000')


def test_max_unsigned_vcard_is_pass_input_only(product, monkeypatch):
    identity = product.services.identity
    identity.bind_ticket('max', '77', identity.issue_bind_ticket('branchtest', 'max'))
    owner = Mock()
    monkeypatch.setattr(identity.person_bots, 'own_contact', owner)
    bot = MaxBot(API(), product.access, BotStateStore(product.root / 'max.sqlite3'), token=TOKEN)
    bot.process_update(raw_callback('x:issue:10', callback_id='issue'))
    card = {'type': 'contact', 'payload': {
        'vcf_info': 'BEGIN:VCARD\r\nFN:Ирина Петро\r\n ва\r\nTEL;TYPE=cell:89000000000\r\nEND:VCARD\r\n'}}
    bot.process_update(raw_message('', attachments=[card, card], mid='multiple'))
    assert 'вручную' in bot.api.sent[-1]['text']
    bot.process_update(raw_message('', attachments=[card]))
    rows = bot.api.sent[-1]['attachments'][0]['payload']['buttons']
    assert [row[0]['text'] for row in rows[:3]] == ['Разовый', 'Временный', 'Постоянный']
    choose = raw_callback(rows[0][0]['payload'], callback_id='choose')
    # API.send_message returns "response" as the MID, so MAX edits this menu via POST /answers.
    choose['message']['body']['mid'] = 'response'
    bot.process_update(choose)
    callback_id, answer = bot.api.answers[-1]
    assert callback_id == 'choose' and 'Ирина Петрова' in answer['message']['text']
    menu = raw_callback(rows[-1][0]['payload'], callback_id='return')
    menu['message']['body']['mid'] = 'response'
    bot.process_update(menu)
    assert bot.workflows.message('max', '77', '1') is None
    bot.process_update(raw_message('', attachments=[card], mid='another'))
    assert 'подтвердить номер' in bot.api.sent[-1]['text']
    owner.assert_not_called()
    assert not product.links.get_users_by_phone('+79000000000')


@pytest.mark.parametrize(('fields', 'expected'), [
    ('N:Иванов;Иван;;;\nitem1.TEL:tel:+15550101001', ('+15550101001', 'Иван Иванов')),
    ('TEL:9000000000', ('+79000000000', '')),
    ('FN:Тест\nTEL:9000000000\nTEL:9000000001', ('', '')),
    ('TEL:9000000000\nEND:VCARD\nBEGIN:VCARD\nFN:Другое имя', ('', '')),
])
def test_max_single_contact_and_phone(fields, expected):
    assert _vcard_contact('BEGIN:VCARD\n' + fields + '\nEND:VCARD') == expected
