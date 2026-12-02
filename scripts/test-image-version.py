"""Offline regressions: Actions/GHCR fixtures only; never starts VMs or deploys."""
import contextlib
import io
import json
import os
import pathlib
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import cloud
import image_version as images

A, B = 'a' * 40, 'b' * 40


def run(identifier=1, workflow='deploy', conclusion='success', date='2026-11-25T10:00:00Z'):
    return dict(id=identifier, path=f'.github/workflows/{workflow}.yml', head_sha=A,
                head_branch='main', event='workflow_dispatch', conclusion=conclusion,
                status='completed', run_started_at=date, created_at=date)


def release(version=A):
    return dict(project=images.PROJECT, instance='todo-app', image_commit=version,
                frontend_image=f'{images.PREFIX}-frontend:{version}',
                backend_image=f'{images.PREFIX}-backend:{version}')


def step(name, conclusion='success'):
    return {'name': name, 'conclusion': conclusion}


class Fixtures:
    def __init__(self):
        self.runs = []
        self.job_data = {}

    def pages(self, path, key):
        return iter(self.runs)

    def jobs(self, item):
        return self.job_data.get(item['id'], [])


    def publication(self, identifier=1, version=A, date='2026-11-25T10:00:00Z', published=True):
        item = run(identifier, 'ci', date=date)
        item.update(head_sha=version, event='push')
        self.runs.append(item)
        self.job_data[identifier] = [dict(name=f'images / publish ({component})',
                                         conclusion='success' if published else 'skipped', completed_at=date)
                                     for component in ('frontend', 'backend')]


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.github = Fixtures()
        self.verify = Mock()

    def resolve(self, option, custom='', comparison='', **kwargs):
        return images.resolve(option, custom, comparison, self.github, self.verify, **kwargs)

    def test_latest_uses_published_pair_not_main_head(self):
        self.github.publication()
        self.github.publication(2, B, '2026-11-26T10:00:00Z', published=False)
        result = self.resolve('latest', custom='ignored input')
        self.assertEqual(result['image_commit'], A)
        self.verify.assert_called_once_with(A)

    def test_latest_uses_publication_time_including_rerun(self):
        self.github.publication(1, A, '2026-11-27T10:00:00Z')
        self.github.publication(2, B, '2026-11-26T10:00:00Z')
        self.assertEqual(self.resolve('latest')['image_commit'], A)

    def test_latest_ignores_pr_and_other_branches(self):
        self.github.publication()
        for field, value in [('event', 'pull_request'), ('head_branch', 'feature'), ('conclusion', 'failure')]:
            with self.subTest(field=field):
                self.github.runs[0][field] = value
                with self.assertRaisesRegex(ValueError, 'No successful main publication'):
                    self.resolve('latest')
                self.github.runs[0][field] = {'event': 'push', 'head_branch': 'main', 'conclusion': 'success'}[field]

    def test_latest_requires_both_publish_jobs(self):
        self.github.publication()
        self.github.job_data[1].pop()
        with self.assertRaisesRegex(ValueError, 'No successful main publication'):
            self.resolve('latest')

    def test_no_publication(self):
        with self.assertRaisesRegex(ValueError, 'No successful main publication'):
            self.resolve('latest')

    def test_custom_does_not_consult_actions(self):
        with patch.object(self.github, 'pages', side_effect=AssertionError('Unexpected Actions request')):
            self.assertEqual(self.resolve('custom', B)['image_commit'], B)

    def test_custom_rejects_missing_short_uppercase_and_injection(self):
        for value in ('', 'a' * 7, 'A' * 40, 'a' * 41, A + '\nIMAGE_COMMIT=bad', '$(whoami)'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '40-character'):
                self.resolve('custom', value)
        self.verify.assert_not_called()

    def test_invalid_option(self):
        with self.assertRaisesRegex(ValueError, 'image_version'):
            self.resolve('unknown')

    def test_comparison_is_verified_and_deduplicated(self):
        self.resolve('custom', A, B)
        self.assertEqual(self.verify.call_args_list, [unittest.mock.call(A), unittest.mock.call(B)])
        self.verify.reset_mock()
        self.resolve('custom', A, A)
        self.verify.assert_called_once_with(A)

    def test_bad_comparison_rejected_for_every_option(self):
        for option in ('latest', 'current', 'custom'):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, 'comparison_commit'):
                self.resolve(option, A, 'short')
        self.verify.assert_not_called()

    def test_missing_image_blocks_all_options_and_no_fallback(self):
        self.github.publication()
        store = Mock()
        store.read.return_value = ({'status': 'valid', 'schema_version': 1,
                                    'project': images.PROJECT, 'instance': 'todo-app',
                                    'zone': 'us-central1-a', 'repository': images.REPOSITORY,
                                    'release': release()}, '1')
        self.verify.side_effect = ValueError('GHCR image is unavailable')
        for option in ('latest', 'current', 'custom'):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, 'GHCR'):
                self.resolve(option, A, store=store)

    def test_missing_comparison_image_blocks_deployment(self):
        self.verify.side_effect = [None, ValueError('comparison GHCR unavailable')]
        with self.assertRaisesRegex(ValueError, 'comparison GHCR'):
            self.resolve('custom', A, B)


class TransportTests(unittest.TestCase):
    def test_registry_checks_both_exact_tags_without_pull(self):
        with patch.object(images.subprocess, 'run', return_value=Mock(returncode=0, stdout=b'{"schemaVersion":2,"layers":[{}]}')) as command:
            images.verify_images(A)
            self.assertEqual([c.args[0] for c in command.call_args_list],
                             [['docker', 'manifest', 'inspect', f'{images.PREFIX}-{c}:{A}'] for c in ('frontend', 'backend')])

    def test_registry_failure_missing_backend_invalid_manifest_and_timeout(self):
        success = Mock(returncode=0, stdout=b'{"schemaVersion":2,"manifests":[{}]}')
        for responses in ([success, Mock(returncode=1)], [Mock(returncode=0, stdout=b'{}')],
                          [subprocess.TimeoutExpired('docker', 90)]):
            with self.subTest(responses=responses), patch.object(images.subprocess, 'run', side_effect=responses):
                with self.assertRaises((ValueError, subprocess.TimeoutExpired)):
                    images.verify_images(A)

    def test_actions_pagination_and_permission_errors(self):
        client = images.GitHub()
        with patch.object(client, 'api', side_effect=[{'workflow_runs': [run()] * 100}, {'workflow_runs': [run(2)]}]):
            self.assertEqual(len(list(client.pages('actions/runs', 'workflow_runs'))), 101)
        with patch.object(images.subprocess, 'run', return_value=Mock(returncode=1)):
            with self.assertRaisesRegex(ValueError, 'actions: read'):
                client.api('actions/runs')


    def test_main_outputs_exact_env_log_and_resolved_context(self):
        result = dict(image_version='latest', image_commit=A, comparison_commit='', source='test fixture')
        with tempfile.TemporaryDirectory() as folder:
            previous = pathlib.Path.cwd()
            try:
                os.chdir(folder)
                context = pathlib.Path('docs/evidencias/deploy-context.json')
                context.parent.mkdir(parents=True)
                context.write_text('{"image_commit": "", "source_commit": "source"}', encoding='utf-8')
                envfile = pathlib.Path(folder) / 'runner-env'
                output = io.StringIO()
                with patch.dict(os.environ, GITHUB_ENV=str(envfile), GITHUB_ACTIONS='true'), \
                     patch.object(images, 'resolve', return_value=result), contextlib.redirect_stdout(output):
                    images.main()
                self.assertEqual(envfile.read_text().strip(), 'IMAGE_COMMIT=' + A)
                self.assertIn('Image option: latest', output.getvalue())
                self.assertIn('Resolved image SHA: ' + A, output.getvalue())
                self.assertEqual(json.loads(context.read_text())['image_commit'], A)
                self.assertEqual(json.loads(context.with_name('image-selection.json').read_text()), result)
            finally:
                os.chdir(previous)

    def test_main_error_never_exports_sha(self):
        with tempfile.TemporaryDirectory() as folder:
            envfile = pathlib.Path(folder) / 'env'
            with patch.dict(os.environ, GITHUB_ENV=str(envfile)), patch.object(images, 'resolve', side_effect=ValueError('missing custom SHA')):
                with self.assertRaisesRegex(SystemExit, 'before VM startup'):
                    images.main()
            self.assertFalse(envfile.exists())

    def test_observed_release_is_verified_and_only_identifiers_are_returned(self):
        payload = {key: value for key, value in release().items() if key not in ('instance', 'project')}
        def ssh(_host, command):
            code = shlex.split(command)[3]
            contents = f'APP_VERSION={A}\nFRONTEND_IMAGE={payload["frontend_image"]}\nBACKEND_IMAGE={payload["backend_image"]}\n'
            def docker(args, **_):
                if args[1] == 'compose':
                    return args[-1]
                component = args[-1]
                return json.dumps([{'State': {'Running': True}, 'Config': {
                    'Image': payload[component + '_image'], 'Env': ['PASSWORD=DO_NOT_RECORD']}}])
            with patch.object(pathlib.Path, 'read_text', return_value=contents), \
                 patch.object(subprocess, 'check_output', side_effect=docker), \
                 patch('urllib.request.urlopen') as request, contextlib.redirect_stdout(io.StringIO()) as output:
                request.return_value.__enter__.return_value = io.StringIO(json.dumps({'database': 'ok', 'version': A}))
                exec(compile(code, '<remote-observation-fixture>', 'exec'), {})
                self.assertNotIn('DO_NOT_RECORD', output.getvalue())
                return output.getvalue()
        with patch.object(cloud, 'ssh', side_effect=ssh):
            self.assertEqual(cloud.deployed_release(), release())

    def test_recording_stopped_vm_never_starts_it(self):
        with patch('sys.argv', ['cloud.py', 'status', '--record-release']), \
             patch.object(cloud, 'snapshot', return_value={'todo-app': {'status': 'TERMINATED'}}), \
             patch.object(cloud, 'gcloud') as gcloud, patch.object(cloud, 'ssh') as ssh:
            with self.assertRaisesRegex(RuntimeError, 'no VM was started'):
                cloud.main()
            gcloud.assert_not_called()
            ssh.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
