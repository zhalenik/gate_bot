"""HTTP restart acceptance probe for the disposable, network-isolated release container."""
import os
import re
import secrets
import time

import requests


def main():
    if os.environ.get('GATEBOT_CI_RESTART_CHECK') != '1':
        raise SystemExit('This check requires the disposable release container.')
    from admin import _auth, add_admin
    from storage import config
    if _auth().load_admins():
        raise SystemExit('This check requires an empty admin store.')

    username = 'release-check'
    password = 'Aa1!' + secrets.token_urlsafe(24)
    add_admin(username, password, is_super=True)
    origin = 'http://127.0.0.1:' + str(config.PORT)
    route = origin + '/admin/api/system-settings'
    with requests.Session() as session, requests.Session() as second_tab:
        # This test reaches only the loopback socket inside the isolated container.
        session.trust_env = False
        second_tab.trust_env = False
        page = session.get(origin + '/admin/login', timeout=5)
        page.raise_for_status()
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', page.text)[1]
        login = session.post(origin + '/admin/login', data={
            'username':username, 'password':password, 'csrf_token':csrf,
        }, timeout=5, allow_redirects=False)
        assert login.status_code == 302, 'Login failed'
        page = session.get(origin + '/admin/system-settings', timeout=5)
        page.raise_for_status()
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', page.text)[1]
        session.headers['X-CSRF-Token'] = csrf
        for expected in (23, 24):
            second_tab.get(origin + '/healthz', timeout=5).raise_for_status()
            initial = session.get(route, timeout=5).json()['settings']
            original_instance = initial['instance_id']
            assert original_instance
            updated = session.post(route, json={'revision':initial['revision'],
                                   'values':{'GATE_COOLDOWN_SECONDS':expected}}, timeout=10)
            updated.raise_for_status()
            revision = updated.json()['settings']['revision']
            result = session.post(route + '/restart', json={'revision':revision}, timeout=10)
            assert result.status_code == 202, 'The running supervisor did not accept the restart'
            assert result.json()['instance_id'] == original_instance

            deadline = time.monotonic() + 70
            while time.monotonic() < deadline:
                time.sleep(.5)
                try:
                    status = session.get(route, timeout=3, allow_redirects=False)
                except (requests.ConnectionError, requests.Timeout):
                    continue
                assert status.status_code == 200, 'The authenticated session did not survive the restart'
                current = status.json()['settings']
                if current['instance_id'] == original_instance:
                    continue
                cooldown = next(f for f in current['fields'] if f['key'] == 'GATE_COOLDOWN_SECONDS')
                assert current['revision'] == revision and cooldown['active_value'] == expected
                assert not cooldown['restart_required']
                break
            else:
                raise SystemExit('The supervisor did not start a new runtime before the deadline.')
        print('Two consecutive HTTP restarts verified: original admin session and both saved settings.')


if __name__ == '__main__':
    main()
