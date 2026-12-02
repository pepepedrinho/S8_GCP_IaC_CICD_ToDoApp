"""Persistent release identity in one GCS object, separate from state and backups.

Invalidate before mutation; confirm only an observed healthy release. Generation
preconditions prevent a stale job from confirming over a later invalidation.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

from image_version import PROJECT, REPOSITORY, release_sha

BUCKET = PROJECT + '-todo-state'
OBJECT = 'deployments/todo-app/current.json'
URI = f'gs://{BUCKET}/{OBJECT}'
ZONE = 'us-central1-a'
RECEIPT = pathlib.Path('.local/release-transaction.json')
REASONS = ('deploy', 'rollback', 'start', 'health', 'acceptance', 'recovery',
           'decommission', 'infrastructure-apply')


class GCS:
    def __init__(self):
        self.token = os.environ.get('GOOGLE_OAUTH_ACCESS_TOKEN') or os.environ.get('CLOUDSDK_AUTH_ACCESS_TOKEN')
        if not self.token:
            raise ValueError('Persistent release record requires a short-lived GCP access token')

    def request(self, url, data=None, absent_ok=False):
        request = urllib.request.Request(url, data=data, headers={
            'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json',
            'Cache-Control': 'no-cache',
        })
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError('Persistent release record is too large')
                return json.loads(raw)
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code == 404 and absent_ok:
                return None
            if code == 412:
                raise ValueError('Persistent release record changed concurrently; refusing a stale write/read') from None
            raise ValueError(f'Cannot access persistent release record (HTTP {code}); check object-scoped IAM') from None
        except (urllib.error.URLError, TimeoutError):
            raise ValueError('Cannot reach persistent release record; no fallback to historical records') from None

    def read(self):
        url = f'https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{urllib.parse.quote(OBJECT, safe="")}'
        metadata = self.request(url + '?fields=bucket,name,generation', absent_ok=True)
        if metadata is None:
            return None, '0'
        if metadata.get('bucket') != BUCKET or metadata.get('name') != OBJECT:
            raise ValueError('Unexpected persistent release object')
        generation = str(metadata.get('generation', ''))
        if not re.fullmatch(r'[1-9][0-9]*', generation):
            raise ValueError('Invalid persistent release generation')
        # ifGenerationMatch checks the LIVE object. A generation= query would
        # allow reading an archived valid record after a newer invalidation.
        record = self.request(url + '?alt=media&ifGenerationMatch=' + generation)
        return record, generation

    def write(self, record, generation):
        query = urllib.parse.urlencode({'uploadType': 'media', 'name': OBJECT,
                                        'ifGenerationMatch': generation})
        metadata = self.request(f'https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o?{query}',
                                json.dumps(record, separators=(',', ':')).encode('utf-8'))
        result = str(metadata.get('generation', ''))
        if not re.fullmatch(r'[1-9][0-9]*', result):
            raise ValueError('Persistent release write did not return a generation')
        return result


def base_record(reason, transaction_id):
    repository = os.environ.get('GITHUB_REPOSITORY', REPOSITORY)
    if repository != REPOSITORY:
        raise ValueError('Persistent release record is restricted to the approved repository')
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    return dict(schema_version=1, project=PROJECT, instance='todo-app', zone=ZONE,
                repository=REPOSITORY, transaction_id=transaction_id, reason=reason,
                updated_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                source_commit=os.environ.get('GITHUB_SHA'),
                run_url=f'https://github.com/{REPOSITORY}/actions/runs/{run_id}' if run_id else None,
                run_attempt=os.environ.get('GITHUB_RUN_ATTEMPT'))


def begin(store, reason):
    if reason not in REASONS:
        raise ValueError('Unsupported persistent release operation')
    _, generation = store.read()
    record = base_record(reason, uuid.uuid4().hex)
    record['status'] = 'invalid'
    generation = store.write(record, generation)
    return dict(generation=generation, transaction_id=record['transaction_id'], reason=reason)


def confirm(store, receipt, evidence, expected_commit=''):
    version = release_sha(evidence)
    if expected_commit and version != expected_commit:
        raise ValueError('Observed deployed SHA differs from the selected image SHA; record remains invalid')
    record, generation = store.read()
    if (not isinstance(record, dict) or record.get('status') != 'invalid'
            or generation != receipt.get('generation')
            or record.get('transaction_id') != receipt.get('transaction_id')
            or record.get('reason') != receipt.get('reason')):
        raise ValueError('Cannot confirm a stale release transaction')
    if receipt.get('reason') in ('decommission', 'infrastructure-apply'):
        raise ValueError('Decommission/infrastructure invalidation cannot be confirmed as a deployment')
    result = base_record(receipt['reason'], receipt['transaction_id'])
    # Copy only public identifiers, never arbitrary host/runner configuration.
    result.update(status='valid', release={key: evidence['release'][key] for key in
                  ('project', 'instance', 'image_commit', 'frontend_image', 'backend_image')})
    store.write(result, generation)
    return version


def read_current(store):
    record, generation = store.read()
    if record is None:
        raise ValueError('No persistent deployed version exists; use latest or custom for the first deployment')
    if not isinstance(record, dict) or record.get('status') != 'valid':
        raise ValueError('Persistent deployed version is invalid or uncertain; use latest or custom after verification')
    if any(record.get(key) != value for key, value in
           dict(schema_version=1, project=PROJECT, instance='todo-app', zone=ZONE, repository=REPOSITORY).items()):
        raise ValueError('Persistent release scope/schema is invalid')
    return release_sha(record), f'{URI} (generation {generation})'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    invalid = sub.add_parser('begin', help='Persist invalid status BEFORE a version-changing operation')
    invalid.add_argument('--reason', choices=REASONS, required=True)
    valid = sub.add_parser('confirm', help='Confirm an observed healthy release in the active transaction')
    valid.add_argument('--evidence', type=pathlib.Path, required=True)
    valid.add_argument('--expected-commit', default='')
    args = parser.parse_args()
    try:
        store = GCS()
        if args.operation == 'begin':
            receipt = begin(store, args.reason)
            RECEIPT.parent.mkdir(parents=True, exist_ok=True)
            RECEIPT.write_text(json.dumps(receipt), encoding='utf-8')
            print(f'Persistent release invalidated before {args.reason}: {URI}')
        else:
            version = confirm(store, json.loads(RECEIPT.read_text(encoding='utf-8')),
                              json.loads(args.evidence.read_text(encoding='utf-8')), args.expected_commit)
            RECEIPT.unlink()
            print(f'Persistent deployed SHA confirmed: {version} ({URI})')
    except (ValueError, KeyError, OSError) as error:
        raise SystemExit(f'Persistent release record failed: {error}') from None


if __name__ == '__main__':
    main()
