"""Runtime-owned read-only network probes. Admin requests only read the last sample."""
from threading import Lock, Thread
from time import monotonic
from uuid import uuid4

from storage import config

_lock = Lock()
_sample = {}


def _enabled(key):
    from telegram_proxies import effective_proxy
    return {'telegram':config.BOT_ENABLED, 'max':config.MAX_BOT_ENABLED, 'proxy':effective_proxy()}[key]


def _proxy():
    from telegram_proxies import effective_proxy, latency
    route = effective_proxy()
    if not route:
        return {'state':'off'}
    ms = latency(route)
    return {'state':'ok','ms':ms} if ms is not None else {'state':'error'}


def _watch(key, stop, event_sink=None):
    from bot_diagnostics import check_bots
    import max_bot
    import telegram_bot
    last_pending = 0
    backlog_since = None
    alert_delay = config.TELEGRAM_OUTAGE_DELAY_MINUTES * 60 if key in ('telegram', 'proxy') else 0
    outage_since = None
    outage_id = None
    reported = False
    while not stop.is_set():
        try:
            if not _enabled(key):
                result = {'state':'off'}
            elif key == 'proxy':
                result = _proxy()
            else:
                module = telegram_bot if key == 'telegram' else max_bot
                check = check_bots(key)['bots'][key]
                ready = check['status']=='ok' and module.status()['ready']
                pending = check.get('pending_update_count', 0)
                if not pending or pending < last_pending:
                    backlog_since = None
                if pending and backlog_since is None:
                    backlog_since = monotonic()
                last_pending = pending
                state = 'ok'
                if not ready:
                    state = 'error'
                elif check.get('delivery_delayed'):
                    state = 'delayed'
                elif backlog_since is not None and monotonic()-backlog_since >= 120:
                    state = 'queued'
                result = {'state':state}
        except Exception:
            result = {'state':'error'}
        if stop.is_set():
            return
        now = monotonic()
        with _lock:
            _sample[key] = (now, result)

        # The live status is immediate. Only a fresh failed probe at or after
        # the deadline can trigger an alert, never a timer using stale data.
        state = result['state']
        event = None
        wait = 60
        if state in ('ok', 'off'):
            if reported and state == 'ok':
                event = 'transport_recovered'
            outage_since = None
            reported = False
        elif not reported:
            if outage_since is None:
                outage_since = now
                # Keep separate outages distinct in the dispatcher's 10-minute
                # deduplication window, including retries of the same outage.
                outage_id = uuid4().hex
            remaining = alert_delay - (now - outage_since)
            if remaining > 0:
                wait = min(wait, remaining)
            else:
                event = 'transport_lost'
        if event_sink and event:
            try:
                event_sink(event, None, {'event_id':outage_id,
                                        'text':{'telegram':'Telegram Bot','max':'MAX Bot','proxy':'Прокси Telegram'}[key]})
                reported = event == 'transport_lost'
            except Exception:
                import logger
                logger.event('BOT_HEALTH_NOTICE_ERROR',level='WARNING',details={'platform':key})
        stop.wait(wait)


def monitor(stop, event_sink=None):
    # DNS resolution can outlive an HTTP timeout. Each source owns at most one
    # read-only probe; a stalled source cannot delay another source or shutdown.
    with _lock:
        _sample.clear()
    for key in ('telegram','max','proxy'):
        Thread(target=_watch, args=(key,stop,event_sink), name='gatebot-probe-'+key, daemon=True).start()
    stop.wait()


def snapshot():
    now = monotonic()
    with _lock:
        result = {}
        for key in ('telegram','max','proxy'):
            timestamp, sample = _sample.get(key, (0, {}))
            if not _enabled(key):
                result[key] = {'state':'off'}
            elif sample and sample['state'] != 'off' and now-timestamp < 150:
                result[key] = dict(sample)
            else:
                result[key] = {'state':'unknown'}
        return result
