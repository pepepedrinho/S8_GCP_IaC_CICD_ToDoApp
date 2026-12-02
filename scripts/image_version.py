"""Resolve immutable GHCR versions using successful main publications or a persistent GCS release record."""
import json
import os
import pathlib
import re
import subprocess

REPOSITORY = 'pepepedrinho/S8_GCP_IaC_CICD_ToDoApp'
PREFIX = 'ghcr.io/pepepedrinho/s8_gcp_iac_cicd_todoapp'
PROJECT = 'triodelicia-mensal4-2026'


def sha(value, name='image_commit'):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{40}', value):
        raise ValueError(f'{name} must be a full lowercase 40-character commit SHA')
    return value


class GitHub:
    def api(self, path):
        result = subprocess.run(['gh', 'api', f'repos/{REPOSITORY}/{path}'],
                                capture_output=True, timeout=90)
        if result.returncode:
            raise ValueError(f'Cannot read GitHub Actions records ({path}); check actions: read permission')
        return json.loads(result.stdout)

    def pages(self, path, key):
        separator = '&' if '?' in path else '?'
        for page in range(1, 11):
            items = self.api(f'{path}{separator}per_page=100&page={page}')[key]
            yield from items
            if len(items) < 100:
                return
        raise ValueError('Actions history exceeds 1000 records; narrow the lookup before deployment')

    def jobs(self, run):
        return list(self.pages(f'actions/runs/{run["id"]}/jobs?filter=latest', 'jobs'))


def latest(github):
    publications = []
    runs = github.pages('actions/workflows/ci.yml/runs?branch=main&event=push&status=success', 'workflow_runs')
    for run in runs:
        if run['head_branch'] != 'main' or run['event'] != 'push' or run['conclusion'] != 'success':
            continue
        jobs = {job['name']: job for job in github.jobs(run)}
        pair = [jobs.get(f'images / publish ({component})') for component in ('frontend', 'backend')]
        if all(job and job['conclusion'] == 'success' for job in pair):
            published_at = max(job['completed_at'] for job in pair)
            publications.append((published_at, run))
    if not publications:
        raise ValueError('No successful main publication of both frontend and backend was found')
    run = max(publications, key=lambda item: item[0])[1]
    return sha(run['head_sha']), f'https://github.com/{REPOSITORY}/actions/runs/{run["id"]}'


def release_sha(record):
    if not isinstance(record, dict) or not isinstance(record.get('release'), dict):
        raise ValueError('Missing or invalid observed release identifiers')
    release = record.get('release', {})
    version = sha(release.get('image_commit'), 'recorded image_commit')
    if release.get('project') != PROJECT or release.get('instance') != 'todo-app':
        raise ValueError('Recorded release is outside the approved infrastructure')
    if any(release.get(component + '_image') != f'{PREFIX}-{component}:{version}'
           for component in ('frontend', 'backend')):
        raise ValueError('Recorded frontend and backend do not identify the same SHA')
    return version


def current(store=None):
    from release_record import GCS, read_current
    return read_current(store if store is not None else GCS())


def verify_images(version):
    for component in ('frontend', 'backend'):
        image = f'{PREFIX}-{component}:{version}'
        result = subprocess.run(['docker', 'manifest', 'inspect', image],
                                capture_output=True, timeout=90)
        if result.returncode:
            raise ValueError(f'GHCR image is unavailable or access was denied: {image}')
        manifest = json.loads(result.stdout)
        if manifest.get('schemaVersion') != 2 or not (manifest.get('manifests') or manifest.get('layers')):
            raise ValueError(f'Invalid GHCR image manifest: {image}')


def resolve(option, custom, comparison, github, verify=verify_images, store=None):
    if comparison:
        sha(comparison, 'comparison_commit')
    if option == 'custom':
        version, source = sha(custom), 'manual image_commit'
    elif option == 'latest':
        version, source = latest(github)
    elif option == 'current':
        version, source = current(store)
    else:
        raise ValueError('image_version must be latest, current or custom')
    verify(version)
    if comparison and comparison != version:
        verify(comparison)
    return {'image_version': option, 'image_commit': version,
            'comparison_commit': comparison, 'source': source}


def main():
    try:
        result = resolve(os.environ.get('IMAGE_VERSION', 'latest'), os.environ.get('IMAGE_COMMIT', ''),
                         os.environ.get('COMPARISON_COMMIT', ''), GitHub())
        print(f'Image option: {result["image_version"]}\nResolved image SHA: {result["image_commit"]}\nSource: {result["source"]}')
        if os.environ.get('GITHUB_ENV'):
            with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as output:
                output.write('IMAGE_COMMIT=' + result['image_commit'] + '\n')
        target = pathlib.Path('docs/evidencias/image-selection.json')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        context_path = target.with_name('deploy-context.json')
        if os.environ.get('GITHUB_ACTIONS') == 'true' and context_path.exists():
            context = json.loads(context_path.read_text(encoding='utf-8'))
            context.update(image_version=result['image_version'], image_commit=result['image_commit'])
            context_path.write_text(json.dumps(context, indent=2) + '\n', encoding='utf-8')
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f'Image selection failed before VM startup: {error}') from None


if __name__ == '__main__':
    main()
