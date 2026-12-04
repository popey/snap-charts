import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import signal
import sys
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from pymacaroons import Macaroon

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import collect
from store_api import StoreClient, StoreError


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def needs_refresh():
    return HTTPError('https://dashboard.snapcraft.io', 401, 'Unauthorized',
                     {'WWW-Authenticate': 'Macaroon needs_refresh=1'}, None)


class StoreClientTests(unittest.TestCase):
    def setUp(self):
        self.root = Macaroon(location='store', identifier='root', key='test-root').serialize()
        self.old = Macaroon(location='login', identifier='old', key='test-old').serialize()
        self.new = Macaroon(location='login', identifier='new', key='test-new').serialize()
        self.credentials = base64.b64encode(json.dumps({'v': {'r': self.root, 'd': self.old}}).encode()).decode()
        self.client = StoreClient(self.credentials)
        self.account = {'snaps': {'16': {'app': {'snap-id': 'app-id'}}}}

    def test_first_account_lookup_renews_and_preserves_null_metrics(self):
        metric = {'status': 'OK', 'metric_name': 'installed_base_by_architecture',
                  'buckets': ['2026-01-01', '2026-01-02'],
                  'series': [{'name': 'amd64', 'values': [10, None]}]}

        def timeout(*args):
            raise TimeoutError('Credential renewal deadlocked')

        previous = signal.signal(signal.SIGALRM, timeout)
        try:
            signal.alarm(5)
            with patch('store_api.urlopen', side_effect=[needs_refresh(),
                    response({'discharge_macaroon': self.new}), response(self.account),
                    response({'metrics': [metric]})]) as request:
                result = self.client.metrics('app', metric['metric_name'], '2026-01-01', '2026-01-02')
            self.assertEqual(result, metric)
            calls = [call.args[0] for call in request.call_args_list]
            self.assertEqual(calls[1].full_url, 'https://login.ubuntu.com/api/v2/tokens/refresh')
            self.assertEqual(json.loads(calls[1].data), {'discharge_macaroon': self.old})
            self.assertNotEqual(calls[0].get_header('Authorization'), calls[2].get_header('Authorization'))
            self.assertEqual(json.loads(calls[3].data)['filters'][0]['snap_id'], 'app-id')
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_concurrent_expired_requests_only_renew_once(self):
        self.client._snap_ids = self.account['snaps']['16']
        old_header = self.client._header()
        barrier = Barrier(4, timeout=5)
        renewals = []

        def request(req, **kwargs):
            if req.full_url.endswith('/tokens/refresh'):
                renewals.append(req)
                return response({'discharge_macaroon': self.new})
            if req.get_header('Authorization') == old_header:
                barrier.wait()
                raise needs_refresh()
            return response({'metrics': [{'status': 'OK'}]})

        with patch('store_api.urlopen', side_effect=request), ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.client.metrics, 'app', 'metric', '2026-01-01', '2026-01-02') for _ in range(4)]
            self.assertEqual([f.result(timeout=10) for f in futures], [{'status': 'OK'}] * 4)
        self.assertEqual(len(renewals), 1)

    def test_failed_renewal_is_retryable_without_leaking_diagnostics(self):
        for error in (OSError('secret diagnostic'), HTTPError('url', 500, 'secret', {}, None)):
            with self.subTest(error=type(error).__name__), patch('store_api.urlopen', side_effect=[needs_refresh(), error]):
                with self.assertRaisesRegex(StoreError, '^Store credential renewal failed: (OSError|HTTPError)$'):
                    self.client.snap_id('app')
        with patch('store_api.urlopen', return_value=response(self.account)):
            self.assertEqual(self.client.snap_id('app'), 'app-id')

    def test_collector_workers_share_one_client(self):
        with patch.object(collect, '_CLIENT', None), patch('store_api.StoreClient') as constructor, \
                ThreadPoolExecutor(max_workers=4) as pool:
            clients = list(pool.map(lambda _: collect.store_client(), range(8)))
            constructor.assert_called_once()
            self.assertTrue(all(client is clients[0] for client in clients))

    def test_revoked_registration_resolves_public_id_once_across_workers(self):
        self.client._snap_ids = {'ladybird': {'status': 'Revoked', 'snap-id': None}}
        lookups = []

        def request(req, **kwargs):
            if req.full_url == 'https://api.snapcraft.io/v2/snaps/info/ladybird':
                self.assertIsNone(req.get_header('Authorization'))
                self.assertEqual(req.get_header('Snap-device-series'), '16')
                lookups.append(req)
                return response({'name': 'ladybird', 'snap-id': 'published-id'})
            self.assertEqual(req.full_url, 'https://dashboard.snapcraft.io/dev/api/snaps/metrics')
            self.assertIsNotNone(req.get_header('Authorization'))
            self.assertEqual(json.loads(req.data)['filters'][0]['snap_id'], 'published-id')
            return response({'metrics': [{'status': 'OK'}]})

        with patch('store_api.urlopen', side_effect=request), ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.client.metrics, 'ladybird', 'metric', '2026-12-01', '2026-12-03')
                       for _ in range(4)]
            self.assertEqual([f.result(timeout=10) for f in futures], [{'status': 'OK'}] * 4)
        self.assertEqual(len(lookups), 1)

    def test_public_id_lookup_failure_is_retryable_and_sanitized(self):
        self.client._snap_ids = {'ladybird': {'snap-id': None}}
        error = HTTPError('url', 404, 'secret diagnostic', {}, None)
        with patch('store_api.urlopen', side_effect=[error,
                response({'name': 'ladybird', 'snap-id': 'published-id'})]):
            with self.assertRaisesRegex(StoreError, '^Public snap ID lookup failed: HTTPError$'):
                self.client.snap_id('ladybird')
            self.assertIsNone(self.client._snap_ids['ladybird']['snap-id'])
            self.assertEqual(self.client.snap_id('ladybird'), 'published-id')

    def test_invalid_public_id_response_never_reaches_metrics_endpoint(self):
        for payload in (None, {}, {'name': 'other', 'snap-id': 'other-id'},
                        {'name': 'ladybird', 'snap-id': None}, {'name': 'ladybird', 'snap-id': ''},
                        {'name': 'ladybird', 'snap-id': 42}):
            self.client._snap_ids = {'ladybird': {'snap-id': None}}
            with self.subTest(payload=payload), patch('store_api.urlopen', return_value=response(payload)) as request:
                with self.assertRaisesRegex(StoreError, 'invalid snap ID response'):
                    self.client.metrics('ladybird', 'metric', '2026-12-01', '2026-12-03')
                self.assertEqual(request.call_count, 1)
                self.assertIsNone(self.client._snap_ids['ladybird']['snap-id'])

    def test_unlisted_snap_does_not_trigger_public_lookup(self):
        self.client._snap_ids = self.account['snaps']['16']
        with patch('store_api.urlopen') as request:
            with self.assertRaisesRegex(StoreError, 'not accessible with these credentials'):
                self.client.snap_id('unknown')
            request.assert_not_called()

    def test_resolved_public_id_does_not_bypass_metrics_authorization(self):
        self.client._snap_ids = {'ladybird': {'snap-id': None}}
        with patch('store_api.urlopen', side_effect=[response({'name': 'ladybird', 'snap-id': 'published-id'}),
                HTTPError('url', 403, 'secret diagnostic', {}, None)]):
            with self.assertRaisesRegex(StoreError, '^Store request failed with HTTP 403$'):
                self.client.metrics('ladybird', 'metric', '2026-12-01', '2026-12-03')


if __name__ == '__main__':
    unittest.main()
