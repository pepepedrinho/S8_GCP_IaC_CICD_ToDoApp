"""Offline persistence, failure, race and rollback regressions; no GCP calls."""
import contextlib
import copy
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.parse

import cloud
import image_version as images
import release_record as records

A, B = 'a' * 40, 'b' * 40


def evidence(version=A):
    return {'release': dict(project=images.PROJECT, instance='todo-app', image_commit=version,
                            frontend_image=f'{images.PREFIX}-frontend:{version}',
                            backend_image=f'{images.PREFIX}-backend:{version}')}


class Store:
    """Versioned live object with compare-and-swap, including archived values."""
    def __init__(self):
        self.value = None
        self.generation = '0'
        self.history = []

    def read(self):
        return copy.deepcopy(self.value), self.generation

    def write(self, value, generation):
        if generation != self.generation:
            raise ValueError('Concurrent generation conflict')
        self.history.append(self.value)
        self.generation = str(int(self.generation) + 1)
        self.value = copy.deepcopy(value)
        return self.generation

    def install(self, version=A):
        receipt = records.begin(self, 'deploy')
        records.confirm(self, receipt, evidence(version), version)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()

    def test_first_deploy_invalid_then_confirm_exact_observed_sha(self):
        receipt = records.begin(self.store, 'deploy')
        with self.assertRaisesRegex(ValueError, 'invalid or uncertain'):
            records.read_current(self.store)
        self.assertEqual(records.confirm(self.store, receipt, evidence(A), A), A)
        self.assertEqual(records.read_current(self.store)[0], A)
        self.assertNotIn('release', self.store.history[-1])

    def test_current_after_years_needs_neither_artifacts_nor_vms(self):
        self.store.install()
        self.store.value['updated_at_utc'] = '2000-01-01T00:00:00+00:00'
        github = Mock()
        github.pages.side_effect = AssertionError('current must not consult Actions/artifacts')
        verifier = Mock()
        with patch.object(cloud, 'ssh', side_effect=AssertionError('No SSH')), \
             patch.object(cloud, 'gcloud', side_effect=AssertionError('No VM access')):
            result = images.resolve('current', '', B, github, verifier, self.store)
        self.assertEqual(result['image_commit'], A)
        self.assertIn(records.URI, result['source'])
        self.assertEqual(verifier.call_args_list, [unittest.mock.call(A), unittest.mock.call(B)])

    def test_no_record_has_clear_error(self):
        with self.assertRaisesRegex(ValueError, 'No persistent deployed version'):
            images.current(self.store)

    def test_failed_or_cancelled_operation_cannot_reuse_archived_sha(self):
        for reason in ('deploy', 'rollback', 'acceptance', 'recovery', 'start', 'health'):
            with self.subTest(reason=reason):
                self.store.install()
                records.begin(self.store, reason)
                # The process dies here. No finally/cleanup is needed for safety.
                self.assertTrue(any(value and value.get('status') == 'valid' for value in self.store.history))
                with self.assertRaisesRegex(ValueError, 'invalid or uncertain'):
                    records.read_current(self.store)

    def test_successful_rollback_records_actual_previous_version(self):
        self.store.install(B)
        receipt = records.begin(self.store, 'rollback')
        records.confirm(self.store, receipt, evidence(A))
        self.assertEqual(records.read_current(self.store)[0], A)

    def test_decommission_and_infra_apply_remain_invalid_even_on_failure(self):
        for reason in ('decommission', 'infrastructure-apply'):
            with self.subTest(reason=reason):
                self.store.install()
                receipt = records.begin(self.store, reason)
                with self.assertRaisesRegex(ValueError, 'cannot be confirmed'):
                    records.confirm(self.store, receipt, evidence())
                with self.assertRaisesRegex(ValueError, 'invalid or uncertain'):
                    records.read_current(self.store)

    def test_old_operation_cannot_confirm_after_decommission(self):
        self.store.install()
        old = records.begin(self.store, 'deploy')
        records.begin(self.store, 'decommission')
        with self.assertRaisesRegex(ValueError, 'stale release transaction'):
            records.confirm(self.store, old, evidence(B))
        self.assertEqual(self.store.value['reason'], 'decommission')
        self.assertEqual(self.store.value['status'], 'invalid')

    def test_forged_receipt_reason_cannot_override_decommission(self):
        receipt = records.begin(self.store, 'decommission')
        receipt['reason'] = 'deploy'
        with self.assertRaisesRegex(ValueError, 'stale release transaction'):
            records.confirm(self.store, receipt, evidence())

    def test_selected_and_observed_versions_must_match(self):
        receipt = records.begin(self.store, 'deploy')
        with self.assertRaisesRegex(ValueError, 'differs from the selected'):
            records.confirm(self.store, receipt, evidence(A), B)
        self.assertEqual(self.store.value['status'], 'invalid')

    def test_confirm_does_not_copy_secrets_from_evidence(self):
        receipt = records.begin(self.store, 'deploy')
        observed = evidence()
        observed['release']['accidental_secret'] = 'DO_NOT_PERSIST'
        observed['private_config'] = 'DO_NOT_PERSIST'
        records.confirm(self.store, receipt, observed)
        self.assertNotIn('DO_NOT_PERSIST', json.dumps(self.store.value))

    def test_invalid_schema_scope_sha_and_image_pair_fail_closed(self):
        self.store.install()
        good = copy.deepcopy(self.store.value)
        for key, value in [('project', 'other'), ('instance', 'other'), ('zone', 'other'),
                           ('repository', 'other/repo'), ('schema_version', 2), ('status', 'invalid')]:
            self.store.value = dict(good, **{key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                records.read_current(self.store)
        for key, value in [('image_commit', 'short'), ('frontend_image', f'{images.PREFIX}-frontend:{B}'),
                           ('backend_image', 'ghcr.io/other/backend:' + A), ('project', 'other')]:
            self.store.value = copy.deepcopy(good)
            self.store.value['release'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                records.read_current(self.store)
        for value in (None, [], 'not a release'):
            self.store.value = dict(good, release=value)
            with self.subTest(release=value), self.assertRaisesRegex(ValueError, 'Missing or invalid'):
                records.read_current(self.store)

    def test_failed_commit_write_leaves_invalid_record(self):
        receipt = records.begin(self.store, 'deploy')
        with patch.object(self.store, 'write', side_effect=ValueError('Storage unavailable')):
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                records.confirm(self.store, receipt, evidence())
        self.assertEqual(self.store.value['status'], 'invalid')

    def test_generation_race_between_read_and_confirm_write(self):
        receipt = records.begin(self.store, 'deploy')
        write = self.store.write
        def competing_write(value, generation):
            self.store.generation = '999'
            return write(value, generation)
        with patch.object(self.store, 'write', side_effect=competing_write):
            with self.assertRaisesRegex(ValueError, 'generation conflict'):
                records.confirm(self.store, receipt, evidence())
        self.assertEqual(self.store.value['status'], 'invalid')

    def test_stop_backup_logs_do_not_invalidate_record(self):
        self.store.install()
        for reason in ('stop', 'backup', 'logs'):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, 'Unsupported'):
                records.begin(self.store, reason)
        self.assertEqual(records.read_current(self.store)[0], A)

    def test_cli_receipt_survives_steps_and_is_removed_after_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            receipt_path = pathlib.Path(folder) / 'receipt.json'
            observed = pathlib.Path(folder) / 'observed.json'
            observed.write_text(json.dumps(evidence()), encoding='utf-8')
            with patch.object(records, 'GCS', return_value=self.store), patch.object(records, 'RECEIPT', receipt_path), \
                 patch('sys.argv', ['release_record.py', 'begin', '--reason', 'deploy']), contextlib.redirect_stdout(io.StringIO()):
                records.main()
                self.assertTrue(receipt_path.exists())
                with patch('sys.argv', ['release_record.py', 'confirm', '--evidence', str(observed), '--expected-commit', A]):
                    records.main()
            self.assertFalse(receipt_path.exists())
            self.assertEqual(records.read_current(self.store)[0], A)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.calls = []
        self.race = False
        self.environment = patch.dict(os.environ, GOOGLE_OAUTH_ACCESS_TOKEN='FAKE_SHORT_LIVED_TOKEN')
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = records.GCS()

    def server(self, request, timeout):
        self.assertEqual(timeout, 30)
        self.assertEqual(request.get_header('Authorization'), 'Bearer FAKE_SHORT_LIVED_TOKEN')
        url = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(url.query)
        self.assertEqual(url.netloc, 'storage.googleapis.com')
        self.assertNotIn('generation', query)  # Never request an archived generation.
        self.calls.append((request.get_method(), url, query))
        if request.get_method() == 'POST':
            self.assertEqual(query['name'], [records.OBJECT])
            self.assertEqual(query['uploadType'], ['media'])
            generation = self.store.write(json.loads(request.data), query['ifGenerationMatch'][0])
            result = {'generation': generation}
        elif 'alt' not in query:
            self.assertTrue(url.path.endswith('/o/' + urllib.parse.quote(records.OBJECT, safe='')))
            if self.store.value is None:
                raise urllib.error.HTTPError(request.full_url, 404, 'Absent', {}, None)
            result = dict(bucket=records.BUCKET, name=records.OBJECT, generation=self.store.generation)
            if self.race:
                records.begin(self.store, 'decommission')
        else:
            if query['ifGenerationMatch'] != [self.store.generation]:
                raise urllib.error.HTTPError(request.full_url, 412, 'Changed', {}, None)
            result = self.store.value
        return io.BytesIO(json.dumps(result).encode())

    def test_real_request_serialization_and_cas_without_external_network(self):
        with patch.object(records.urllib.request, 'urlopen', side_effect=self.server):
            receipt = records.begin(self.client, 'deploy')
            records.confirm(self.client, receipt, evidence(), A)
            self.assertEqual(records.read_current(self.client)[0], A)
        writes = [query for method, _, query in self.calls if method == 'POST']
        self.assertEqual([q['ifGenerationMatch'] for q in writes], [['0'], ['1']])
        self.assertFalse(records.OBJECT.startswith(('todo/main/', 'todo/bootstrap/')))
        self.assertNotIn('backups', records.URI)

    def test_live_record_race_rejects_instead_of_reading_archived_valid_record(self):
        self.store.install()
        self.race = True
        with patch.object(records.urllib.request, 'urlopen', side_effect=self.server):
            with self.assertRaisesRegex(ValueError, 'changed concurrently'):
                records.read_current(self.client)
        self.assertEqual(self.store.value['status'], 'invalid')

    def test_permission_errors_and_timeouts_do_not_fallback_or_expose_token(self):
        for error in (urllib.error.HTTPError('https://storage.googleapis.com', 403, 'Denied', {}, None),
                      urllib.error.URLError('Unavailable'), TimeoutError('Timed out')):
            with self.subTest(error=type(error)), patch.object(records.urllib.request, 'urlopen', side_effect=error):
                with self.assertRaises(ValueError) as raised:
                    records.read_current(self.client)
                self.assertNotIn('FAKE_SHORT_LIVED_TOKEN', str(raised.exception))

    def test_missing_object_is_not_a_historical_fallback(self):
        with patch.object(records.urllib.request, 'urlopen', side_effect=self.server):
            with self.assertRaisesRegex(ValueError, 'No persistent deployed version'):
                records.read_current(self.client)

    def test_missing_short_lived_token_fails_before_any_request(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(records.urllib.request, 'urlopen') as request:
            with self.assertRaisesRegex(ValueError, 'short-lived'):
                records.GCS()
            request.assert_not_called()

    def test_corrupt_or_oversized_record_is_rejected(self):
        for raw in (b'{bad json', b'x' * (1024 * 1024 + 1)):
            with self.subTest(size=len(raw)), patch.object(records.urllib.request, 'urlopen', return_value=io.BytesIO(raw)):
                with self.assertRaises(ValueError):
                    self.client.request('https://storage.googleapis.com/fixture')


class RollbackIntegrationTests(unittest.TestCase):
    def test_real_cloud_entrypoint_success_and_failure_update_persistence_safely(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as folder:
                store = Store()
                store.install(B)
                def rollback(_host, command):
                    self.assertEqual(store.value['status'], 'invalid')
                    if fail:
                        raise RuntimeError('Rollback interrupted')
                    return '{"event":"rolled_back"}'
                with patch('sys.argv', ['cloud.py', 'rollback']), patch.object(cloud, 'ROOT', pathlib.Path(folder)), \
                     patch.object(records, 'GCS', return_value=store), patch.object(cloud, 'ssh', side_effect=rollback), \
                     patch.object(cloud, 'snapshot', return_value={'todo-app': {'status': 'RUNNING'}}), \
                     patch.object(cloud, 'deployed_release', return_value=evidence(A)['release']), contextlib.redirect_stdout(io.StringIO()):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                            cloud.main()
                        self.assertEqual(store.value['status'], 'invalid')
                    else:
                        cloud.main()
                        self.assertEqual(records.read_current(store)[0], A)

    def test_cannot_run_rollback_if_invalidation_fails(self):
        store = Store()
        with patch('sys.argv', ['cloud.py', 'rollback']), patch.object(records, 'GCS', return_value=store), \
             patch.object(store, 'write', side_effect=ValueError('IAM denied')), patch.object(cloud, 'ssh') as ssh:
            with self.assertRaisesRegex(ValueError, 'IAM denied'):
                cloud.main()
            ssh.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
