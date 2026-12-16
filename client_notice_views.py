"""Client mailing preferences and delivery journal for the two admin layouts."""
from datetime import datetime

from flask import abort, redirect, render_template, request, session, url_for

import message_templates as templates
from notification_policy import CLIENT_EVENTS, QUEUE_POLICY, expire_waiting, queue_policy
from storage import config
from storage.sql_documents import read_document, write_document
from timeutil import timezone


PAGE_SIZE = 50
FILTERS = {
    'all': ('Все', ()),
    'waiting': ('В очереди', ('pending', 'queued')),
    'errors': ('Ошибки', ('failed', 'error', 'unknown', 'expired')),
}


def _url(section, office, branch_id, **params):
    if office:
        return url_for('office.page', section=section, **params)
    endpoint = 'client_delivery_page' if section == 'client-delivery' else 'client_notices_page'
    return url_for(endpoint, branch_id=branch_id, **params)


def _scope(db, identity, office, section):
    username = session['admin_username']
    actor = identity._admin(db, username)
    is_super = actor.get('is_super') is True
    branches = read_document(db, 'branches.json')
    choices = {key: branch.get('name', key) for key, branch in branches.items()
               if is_super or key == str(actor.get('branch_id'))}
    fields = request.form if request.method == 'POST' else request.args
    branch_id = fields.get('branch_id') or next(iter(choices), None)
    if branch_id:
        if branch_id not in choices:
            abort(403)
        identity._checked_scope(actor, branch_id, branches)
    elif not is_super:
        abort(403)
    context = dict(office=office, office_section=section, is_super=is_super,
                   admin_branch_id=None if is_super else int(branch_id),
                   admin_branch_name=None if is_super else choices[branch_id],
                   branch_id=branch_id, choices=choices, system_enabled=config.outbound_enabled('client'),
                   enabled=branches.get(branch_id, {}).get('client_notifications_enabled', True),
                   settings_url=_url('client-notices', office, branch_id),
                   delivery_url=_url('client-delivery', office, branch_id))
    return branches, context


def _save(db, branches, context):
    branch_id = context['branch_id']
    action = request.form.get('action', 'toggle')
    if action in ('queue_policy', 'clear_queue') and not context['is_super']:
        abort(403)
    selected = list(dict.fromkeys(request.form.getlist('events')))
    if any(event not in CLIENT_EVENTS for event in selected):
        abort(400)
    if action == 'queue_policy':
        minutes = request.form.get('minutes', type=int)
        if minutes is None or not 1 <= minutes <= 525600:
            abort(400)
        write_document(db, QUEUE_POLICY, {**queue_policy(db), 'minutes': minutes, 'events': selected})
        expire_waiting(db)
        return redirect(_url('client-notices', context['office'], branch_id, saved='policy'))
    if not request.form.get('branch_id'):
        abort(400)
    branch = branches[branch_id]
    saved = action
    if action == 'templates':
        saved = request.form.get('template_event')
        if saved not in CLIENT_EVENTS:
            abort(400)
        try:
            contents = {key: templates.validate_pass_template(request.form['tpl_' + key], key, saved)
                        for key in templates.CHANNELS}
        except ValueError as error:
            abort(400, description=str(error))
        branch.setdefault('notice_templates', {})[saved] = {k: v for k, v in contents.items() if v}
    elif action == 'events':
        branch['client_notice_events'] = selected
    elif action == 'toggle' and request.form.get('enabled') in ('1', '0'):
        branch['client_notifications_enabled'] = request.form['enabled'] == '1'
    else:
        abort(400)
    write_document(db, 'branches.json', branches)
    anchor = 'notice-' + saved if action == 'templates' else None
    return redirect(_url('client-notices', context['office'], branch_id, saved=saved, _anchor=anchor))


def settings(services, office=False):
    identity = services['service']
    with identity.product.connect() as db:
        branches, context = _scope(db, identity, office, 'client-notices')
        if request.method == 'POST':
            return _save(db, branches, context)
        policy = queue_policy(db)
        branch = branches.get(context['branch_id'], {})
    return render_template('admin/client-notices.html', **context, policy=policy,
                           event_labels=CLIENT_EVENTS, template_channels=templates.CHANNELS,
                           template_tags=templates.TAGS, saved_event=request.args.get('saved'),
                           notice_templates=branch.get('notice_templates', {}),
                           branch_events=branch.get('client_notice_events', CLIENT_EVENTS))


def _waiting(db, branch=None):
    outbox = """SELECT count(*) FROM message_outbox WHERE audience IN ('client','desk_reply')
                AND state IN ('pending','queued')"""
    direct = """SELECT count(*) FROM client_direct_notices n JOIN message_effects e ON e.id=n.id
                WHERE e.state='queued'"""
    if branch is not None:
        return (db.execute(outbox + ' AND branch_id=?', (branch,)).fetchone()[0] +
                db.execute(direct + ' AND n.branch_id=?', (branch,)).fetchone()[0])
    return db.execute(outbox).fetchone()[0] + db.execute(direct).fetchone()[0]


def _history(db, notices, branch_id, zone, states, page):
    # Filter both sources before pagination. Never decrypt another branch's messages.
    marks = ','.join('?' for _ in states)
    queued_filter = ' AND state IN (' + marks + ')' if states else ''
    direct_filter = ' AND e.state IN (' + marks + ')' if states else ''
    rows = db.execute("""
        SELECT channel,payload,created,state,id,event FROM message_outbox
        WHERE branch_id=? AND audience IN ('client','desk_reply')""" + queued_filter + """
        UNION ALL SELECT n.channel,n.payload,n.created,e.state,n.id,NULL FROM client_direct_notices n
        JOIN message_effects e ON e.id=n.id WHERE n.branch_id=?""" + direct_filter + """
        ORDER BY created DESC,id DESC LIMIT ? OFFSET ?""",
        (branch_id, *states, branch_id, *states, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
    clients = read_document(db, 'links.json') if rows else {}
    items = []
    for row in rows[:PAGE_SIZE]:
        detail = notices._decrypt(row['payload'])
        card = clients.get(detail.get('token')) or {}
        recipient = card.get('user_name') if str(card.get('branch_id')) == branch_id else None
        if not recipient and row['channel'] != 'push':
            recipient = detail.get('target')
        items.append({'channel': row['channel'], 'text': detail['text'], 'state': row['state'],
                      'event': CLIENT_EVENTS.get(row['event']), 'recipient': recipient,
                      'time': datetime.fromtimestamp(row['created'], zone).strftime('%d.%m.%Y %H:%M:%S')})
    return items, len(rows) > PAGE_SIZE


def delivery(services, office=False):
    identity = services['service']
    page = request.args.get('page', 1, type=int)
    selected = request.args.get('status', 'all')
    if not 1 <= page <= 1000000 or selected not in FILTERS:
        abort(400)
    with identity.product.connect() as db:
        branches, context = _scope(db, identity, office, 'client-delivery')
        branch_id = context['branch_id']
        if request.method == 'POST':
            if not context['is_super']:
                abort(403)
            if request.form.get('action') != 'clear_queue' or request.form.get('confirm') != 'all':
                abort(400)
            expire_waiting(db, clear=True)
            return redirect(context['delivery_url'])
        total_waiting = _waiting(db) if context['is_super'] else None
        waiting = _waiting(db, branch_id) if branch_id else 0
        zone = timezone(branches.get(branch_id, {}).get('timezone', 'Europe/Moscow'))
        items, has_next = _history(db, services['notifications'], branch_id, zone, FILTERS[selected][1], page)
    return render_template('admin/client-delivery.html', **context, items=items, page=page,
                           waiting=waiting, total_waiting=total_waiting, filters=FILTERS,
                           selected=selected, has_next=has_next)
