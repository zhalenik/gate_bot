"""Subscription/statistics HTTP surfaces. Every read and mutation checks current scope."""
import json
import csv
import io
import os
from functools import wraps
from urllib.parse import quote as url_quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request, session

from analytics_service import AnalyticsService
from billing_service import BillingService


def create_blueprint(admin_auth=None, branch_manager=None, link_manager=None, render_admin=None, *, provider=None):
    bp=Blueprint('product',__name__)

    def service(name):
        supplied=provider() if provider else {}
        if name in supplied:return supplied[name]
        defaults={'auth':admin_auth,'branches':branch_manager,'links':link_manager}
        if name=='billing':return BillingService()
        if name=='analytics':return AnalyticsService(service('billing').store)
        return defaults[name]

    def auth_required(function):
        @wraps(function)
        def wrapped(*args,**kwargs):return service('auth').require_auth(function)(*args,**kwargs)
        return wrapped

    def super_required(function):
        @wraps(function)
        def wrapped(*args,**kwargs):return service('auth').require_super_admin(function)(*args,**kwargs)
        return wrapped

    def admin():
        value=service('auth').get_current_admin()
        if not value:abort(401)
        return value

    def allowed():
        value=admin()
        if value.get('is_super') is True:return None
        return {str(value['branch_id'])} if value.get('branch_id') is not None else set()

    def branch(value):
        if not isinstance(value,(int,str)) or isinstance(value,bool):abort(400,description='Выберите филиал')
        value=str(value);scope=allowed()
        if scope is not None and value not in scope:abort(403)
        if service('branches').get_branch(value) is None:abort(404)
        return value

    def body():
        value=request.get_json(silent=True)
        if not isinstance(value,dict):abort(400)
        return value

    def visible_branches():
        scope=allowed()
        return [b for b in service('branches').get_all_branches() if scope is None or str(b.branch_id) in scope]

    def render(name, **context):
        if render_admin:return render_admin(name, **context)
        return render_template(name,admin_page=True,is_super=admin().get('is_super') is True,branches=visible_branches(),**context)

    @bp.errorhandler(ValueError)
    def invalid(error):return jsonify(status='error',message=str(error)),400

    @bp.errorhandler(PermissionError)
    def denied(error):return jsonify(status='error',message='Нет доступа к этой выборке'),403

    @bp.route('/admin/subscription')
    @auth_required
    def subscriptions():
        if admin().get('is_super') is True:return redirect('/admin/branch-plans')
        return render('admin/subscription.html')

    @bp.route('/admin/branch-plans')
    @super_required
    def branch_plans():return render('admin/subscription.html')

    def purchaser():
        if admin().get('is_super') is True:
            abort(403,description='Суперадминистратор управляет тарифами филиалов без оформления покупки')

    @bp.route('/admin/statistics')
    @auth_required
    def statistics():return render('admin/statistics.html')

    def statistics_catalog(*,profiles=False):
        branches=visible_branches();ids={str(b.branch_id) for b in branches}
        is_super=admin().get('is_super') is True
        profiles_by_card={}
        if profiles and ids:
            with service('analytics').store.connect() as db:
                # The billing-only store can also be used independently of the identity directory.
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='phone_people'").fetchone():
                    clause='' if is_super else ' WHERE c.branch_id=?'
                    rows=db.execute('SELECT c.legacy_token,p.id,p.first_name,p.last_name FROM branch_clients c '
                                    'JOIN phone_people p ON p.phone=c.person_phone'+clause,[] if is_super else sorted(ids))
                    profiles_by_card={row['legacy_token']:row for row in rows}
        clients={}
        for token,card in service('links').load_links().items():
            branch_id=str(card.get('branch_id'))
            if branch_id not in ids:continue
            key=str(card.get('branch_client_id') or token)
            profile=profiles_by_card.get(token)
            name=' '.join(s for s in (profile['first_name'],profile['last_name']) if s) if profile else ''
            item={'id':key,'branch_id':branch_id,'person_id':str(card.get('person_id') or key),
                  'name':name or card.get('user_name') or 'Без имени'}
            if profiles:
                item['profile']=('/admin/people/'+url_quote(profile['id'],safe='') if profile and is_super
                                 else '/admin/users#client='+url_quote(token,safe=''))
            clients[(branch_id,key)]=item
        return {'branches':{str(b.branch_id):b.name for b in branches},'clients':clients,
                'zones':{str(b.branch_id):b.timezone for b in branches},
                'gates':{(str(b.branch_id),str(getattr(g,'stable_id',None) or g.id)):g.label
                         for b in branches for g in b.buttons if g.type=='gate'}}

    @bp.route('/admin/api/product/options')
    @auth_required
    def options():
        catalog=statistics_catalog()
        return jsonify(branches=[{'id':key,'name':name,'timezone':catalog['zones'][key]} for key,name in catalog['branches'].items()],
            clients=list(catalog['clients'].values()),
            gates=[{'id':key,'branch_id':b,'name':name} for (b,key),name in catalog['gates'].items()],
            is_super=admin().get('is_super') is True)

    @bp.route('/admin/api/subscriptions')
    @auth_required
    def subscriptions_list():
        billing=service('billing')
        rows=[{'name':b.name,'operational':b.enabled,**billing.subscription_view(b.branch_id,timezone=b.timezone)} for b in visible_branches()]
        is_super=admin().get('is_super') is True
        return jsonify(branches=rows,test_activation_available=is_super and os.getenv('GATEBOT_ENV')=='development',
                       **billing.catalog.list(include_archived=is_super,include_hidden=is_super))

    @bp.route('/admin/api/subscriptions/<branch_id>')
    @auth_required
    def subscription(branch_id):
        key=branch(branch_id);billing=service('billing')
        return jsonify(subscription=billing.subscription_view(key),history=billing.history(key),
                       **billing.catalog.list(include_archived=admin().get('is_super') is True,include_hidden=admin().get('is_super') is True))

    @bp.route('/admin/api/subscriptions/export')
    @auth_required
    def subscriptions_export():
        output=io.StringIO(newline='');writer=csv.writer(output)
        writer.writerow(['Филиал','Статус','План','Действует до','Квота','Израсходовано','Резерв','Остаток'])
        for b in visible_branches():
            view=service('billing').subscription_view(b.branch_id)
            values=[b.name,view['status'],view['plan_id'] or view['source'],view['ends_at'],view['quota'],view['spent'],view['reserved'],view['remaining']]
            writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for v in values])
        return Response('\ufeff'+output.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=gatebot-subscriptions.csv'})

    @bp.route('/admin/api/subscriptions/quote',methods=['POST'])
    @auth_required
    def quote():
        purchaser()
        data=body();return jsonify(service('billing').quote(branch(data.get('branch_id')),data.get('plan_id'),mode=data.get('mode','period_end')))

    @bp.route('/admin/api/subscriptions/orders',methods=['POST'])
    @auth_required
    def order():
        purchaser()
        data=body();return jsonify(order=service('billing').create_order(branch(data.get('branch_id')),data.get('plan_id'),
            actor=session['admin_username'],idempotency_key=data.get('request_id'),mode=data.get('mode','period_end'),
            offer_version=data.get('offer_version'),accept_offer=data.get('accept_offer') is True,
            auto_renew=data.get('auto_renew') is True,confirm_burn=data.get('confirm_burn') is True)),201

    @bp.route('/admin/api/subscriptions/orders/<order_id>/checkout',methods=['POST'])
    @auth_required
    def checkout(order_id):
        purchaser()
        data=body();return jsonify(service('billing').checkout(order_id,branch_id=branch(data.get('branch_id'))))

    @bp.route('/admin/api/subscriptions/gifts',methods=['POST'])
    @bp.route('/admin/api/subscriptions/gifts/preview',methods=['POST'])
    @super_required
    def gift():
        return jsonify(status='error',message='Обновите страницу: подарки теперь оформляются из каталога тарифов и пакетов.'),410

    @bp.route('/admin/api/subscriptions/credits',methods=['POST'])
    @super_required
    def credit():
        return jsonify(status='error',message='Обновите страницу: дополнительная квота предоставляется подарком пакета.'),410

    @bp.route('/admin/api/subscriptions/suspend',methods=['POST'])
    @super_required
    def suspend():
        data=body();service('billing').suspend(branch(data.get('branch_id')),data.get('suspended'),actor=session['admin_username'],reason=str(data.get('reason',''))[:1000])
        return jsonify(status='success')

    def report_parameters(data):
        branches=visible_branches()
        scope=allowed()
        if not any(key in data for key in ('timezone','time_mode','from','to')):
            data['time_mode']='local'
        if 'time_mode' in data:
            if data['time_mode'] not in ('local','moscow'):
                raise ValueError('Неизвестный режим времени')
            if scope is not None:
                data['time_mode']='local'
        elif scope is not None:
            # Older API callers send absolute timestamps and a timezone for grouping.
            if 'timezone' in data:
                try:ZoneInfo(data['timezone'])
                except (TypeError, ValueError, ZoneInfoNotFoundError):
                    raise ValueError('Неизвестный часовой пояс') from None
            data['timezone']=branches[0].timezone if branches else 'Europe/Moscow'
        return {'allowed_branches':scope,'branch_zones':{str(b.branch_id):b.timezone for b in branches}}

    @bp.route('/admin/api/statistics/query',methods=['POST'])
    @auth_required
    def query():
        data=body()
        return jsonify(service('analytics').query(data,**report_parameters(data)))

    @bp.route('/admin/api/statistics/records',methods=['POST'])
    @auth_required
    def records():
        data=body();return jsonify(service('analytics').records(data,**report_parameters(data),page=data.get('page',1),
                                                                 catalog=statistics_catalog(profiles=True)))

    @bp.route('/admin/api/statistics/export',methods=['POST'])
    @auth_required
    def export():
        data=body();analytics=service('analytics');result=analytics.query(data,**report_parameters(data))
        return Response(analytics.csv(result),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=gatebot-statistics.csv'})

    from setup_guide import register_routes as register_guide
    register_guide(bp, service=service, auth_required=auth_required, super_required=super_required,
                   admin=admin, body=body, render=render)
    from billing_portal_web import register_routes
    register_routes(bp,service=service,auth_required=auth_required,super_required=super_required,
        admin=admin,allowed=allowed,branch=branch,body=body,visible_branches=visible_branches,
        render=render,purchaser=purchaser)
    return bp
