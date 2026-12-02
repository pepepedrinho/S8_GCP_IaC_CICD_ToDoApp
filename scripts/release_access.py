"""Verify the automation's GCS access without deploying or attesting a release."""
import json
import os
import pathlib
import urllib.error
import urllib.parse
import urllib.request
import uuid

from release_record import BUCKET, GCS, PROJECT, URI, base_record

AUTOMATION = f'todo-automation@{PROJECT}.iam.gserviceaccount.com'


def deny_bootstrap(client):
    name = urllib.parse.quote('todo/bootstrap/default.tfstate', safe='')
    url = f'https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{name}?fields=name'
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + client.token})
    try:
        with urllib.request.urlopen(request, timeout=30):
            pass
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        if code == 403:
            return
        raise ValueError(f'Cannot verify bootstrap state isolation (HTTP {code})') from None
    raise ValueError('Automation unexpectedly has read access to bootstrap state')


def validate_access(client, verify_isolation):
    verify_isolation(client)
    previous, generation = client.read()
    absent = generation == '0'
    if absent:
        value = base_record('permission-validation', uuid.uuid4().hex)
        value['status'] = 'invalid'
    else:
        value = previous
    # Preserve any existing record. A new object is explicitly invalid and has
    # no image SHA: permission validation cannot claim that a deploy happened.
    first = client.write(value, generation)
    observed, observed_generation = client.read()
    if observed != value or observed_generation != first:
        raise ValueError('Release record changed during permission validation')
    second = client.write(value, first)
    observed, observed_generation = client.read()
    if observed != value or observed_generation != second:
        raise ValueError('Release record changed during replacement validation')
    return dict(passed=True, automation_identity=AUTOMATION, object=URI,
                read_verified=True, create_or_replace_verified=True,
                replacement_verified=True, bootstrap_state_read_denied=True,
                preexisting_record_preserved=not absent,
                absent_record_initialized_invalid=absent,
                generation=second, deployment_performed=False, vms_started=False)


def main():
    try:
        result = validate_access(GCS(), deny_bootstrap)
        path = pathlib.Path('docs/evidencias/registro-versao-acesso.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(result, indent=2))
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
                summary.write(f'Automation GCS access verified for `{URI}`. Bootstrap state access denied. No deploy or VM startup.\n')
    except (ValueError, OSError) as error:
        raise SystemExit(f'Release access validation failed: {error}') from None


if __name__ == '__main__':
    main()
