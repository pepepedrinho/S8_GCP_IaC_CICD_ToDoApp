#!/usr/bin/env python3
"""Operations restricted to the new academic project; never evaluates user shell input."""
import argparse
import json
import os
import pathlib
import secrets
import shlex
import shutil
import subprocess
import time
import ipaddress
import socket
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRIVATE = ROOT / '.local'
PROJECT = 'triodelicia-mensal4-2026'
ZONE = 'us-central1-a'
GCLOUD = shutil.which('gcloud') or 'gcloud'
os.environ.update(CLOUDSDK_CORE_DISABLE_PROMPTS='1', CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK='1', CLOUDSDK_CORE_DISABLE_FILE_LOGGING='1')

def gcloud(*args, json_output=False, timeout=240):
    command = [GCLOUD, *args, '--project=' + PROJECT, '--quiet']
    if json_output: command.append('--format=json')
    for attempt in range(4):
        r = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
        if r.returncode and args[:2] == ('compute', 'ssh') and 'ABORTED: Multiple concurrent mutations were attempted.' in r.stderr and attempt < 3:
            time.sleep(2 ** (attempt + 1))
            continue
        break
    if r.returncode: raise RuntimeError('gcloud failed: ' + ' '.join(args[:3]) + '\n' + r.stderr[:1800])
    return json.loads(r.stdout) if json_output else r.stdout.strip()

def instances(allow_missing=False):
    found = {}
    for name in ('todo-app', 'todo-db'):
        try:
            found[name] = gcloud('compute', 'instances', 'describe', name, '--zone=' + ZONE, json_output=True)
        except RuntimeError as error:
            if not allow_missing or 'was not found' not in str(error): raise
    return found

def ssh(name, command, timeout=240):
    key = PRIVATE / 'ssh' / 'id_ed25519'
    key.parent.mkdir(parents=True, exist_ok=True)
    if not key.exists(): subprocess.run(['ssh-keygen', '-t', 'ed25519', '-f', str(key), '-N', ''], check=True, capture_output=True)
    return gcloud('compute', 'ssh', name, '--zone=' + ZONE, '--tunnel-through-iap', '--ssh-key-file=' + str(key), '--ssh-key-expire-after=1h', '--command=' + command, timeout=timeout)

def snapshot(allow_missing=False):
    data = instances(allow_missing)
    summary = {}
    for name in ('todo-app', 'todo-db'):
        if name not in data: summary[name] = {'status': 'NOT_CREATED', 'public_ip': None}
    for name, vm in data.items():
        scheduling = vm['scheduling']
        assert vm['machineType'].endswith('/e2-micro')
        assert int(scheduling['maxRunDuration']['seconds']) <= 21600
        assert scheduling['instanceTerminationAction'] == 'STOP'
        assert not scheduling['automaticRestart']
        configs = vm['networkInterfaces'][0].get('accessConfigs', [])
        if name == 'todo-db': assert not configs
        summary[name] = {'status': vm['status'], 'machine_type': 'e2-micro', 'max_run_seconds': int(scheduling['maxRunDuration']['seconds']), 'termination_action': scheduling['instanceTerminationAction'], 'termination_timestamp': scheduling.get('terminationTimestamp'), 'public_ip': configs[0].get('natIP') if configs else None}
    app_ip = summary['todo-app']['public_ip']
    summary['url'] = 'https://' + duckdns_domain() if app_ip else None
    return summary

def duckdns_domain():
    domain = os.environ.get('DUCKDNS_DOMAIN') or 'triodelicia.duckdns.org'
    if domain != 'triodelicia.duckdns.org':
        raise RuntimeError('Unexpected DuckDNS domain')
    return domain


def update_duckdns(state):
    domain = duckdns_domain()
    token = os.environ.get('DUCKDNS_TOKEN', '')
    if not token:
        raise RuntimeError('DUCKDNS_TOKEN is missing')

    app = state['todo-app']
    if app['status'] != 'RUNNING' or not app['public_ip']:
        raise RuntimeError('Application VM has no active public IP')

    ip = str(ipaddress.IPv4Address(app['public_ip']))

    query = urllib.parse.urlencode({
        'domains': domain.removesuffix('.duckdns.org'),
        'token': token,
        'ip': ip,
    })

    try:
        with urllib.request.urlopen(
            'https://www.duckdns.org/update?' + query,
            timeout=20,
        ) as response:
            result = response.read().decode('ascii').strip()
    except Exception:
        raise RuntimeError('DuckDNS update request failed') from None

    if result != 'OK':
        raise RuntimeError('DuckDNS rejected the update')

    for attempt in range(36):
        try:
            addresses = {
                item[4][0]
                for item in socket.getaddrinfo(
                    domain, None, socket.AF_INET, socket.SOCK_STREAM
                )
            }
            if addresses == {ip}:
                print(f'DuckDNS confirmed: {domain} -> {ip}')
                return
        except OSError:
            pass
        if attempt < 35:
            time.sleep(5)

    raise RuntimeError('DuckDNS propagation was not confirmed')


def prepare():
    PRIVATE.mkdir(exist_ok=True)
    for name in ('todo-app', 'todo-db'):
        for attempt in range(30):
            try: ssh(name, 'true'); break
            except RuntimeError:
                if attempt == 29: raise
                time.sleep(5)
    profile = gcloud('compute', 'os-login', 'describe-profile', json_output=True)
    user = profile['posixAccounts'][0]['username']
    hosts = {}
    for name in ('todo-app', 'todo-db'):
        hosts[name] = {
            'ansible_user': user, 'ansible_host': name,
            'ansible_ssh_private_key_file': str(PRIVATE / 'ssh' / 'id_ed25519'),
            'ansible_ssh_executable': str(ROOT / 'infra/ansible/gcloud-ssh.py'),
            'ansible_ssh_transfer_method': 'piped',
        }
    inventory = {'all': {'children': {'app': {'hosts': {'todo-app': hosts['todo-app']}}, 'database': {'hosts': {'todo-db': hosts['todo-db']}}}}}
    (PRIVATE / 'inventory.yml').write_text(json.dumps(inventory, indent=2))
    private_config = PRIVATE / 'cloud-secrets.json'
    if not private_config.exists():
        values = {k: os.environ.get(k.upper()) or secrets.token_hex(24) for k in ('mongo_root_password', 'mongo_app_password')}
        private_config.write_text(json.dumps(values)); private_config.chmod(0o600)
    state = snapshot()
    config = {'todo_domain': state['url'].removeprefix('https://')}
    (PRIVATE / 'runtime.json').write_text(json.dumps(config))
    print(json.dumps({'inventory': 'ready', 'url': state['url']}))

def deployed_release():
    """Observe only the release identifiers, never container credentials/config."""
    command = r'''
import json, pathlib, subprocess, urllib.request
release = dict(line.split('=', 1) for line in pathlib.Path('/opt/todo/release.env').read_text().splitlines() if '=' in line)
for component in ('frontend', 'backend'):
    ids = subprocess.check_output(['docker', 'compose', '--env-file', '/opt/todo/release.env', '-f', '/opt/todo/compose.yml', 'ps', '-q', component], text=True).split()
    assert len(ids) == 1, 'Expected exactly one running container per component'
    info = json.loads(subprocess.check_output(['docker', 'inspect', ids[0]], text=True))[0]
    assert info['State']['Running'] and info['Config']['Image'] == release[component.upper() + '_IMAGE'], 'Running image differs from release.env'
with urllib.request.urlopen('http://127.0.0.1:8080/health/ready', timeout=15) as response:
    health = json.load(response)
assert health['database'] == 'ok' and health['version'] == release['APP_VERSION'], 'Active version differs from release.env'
print(json.dumps({'image_commit': release['APP_VERSION'], 'frontend_image': release['FRONTEND_IMAGE'], 'backend_image': release['BACKEND_IMAGE']}))
'''
    release = json.loads(ssh('todo-app', 'sudo python3 -c ' + shlex.quote(command)))
    release.update(project=PROJECT, instance='todo-app')
    from image_version import release_sha
    release_sha({'release': release})
    return release


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['status', 'prepare', 'boot', 'start', 'stop', 'backup', 'restore', 'rollback', 'logs', 'dns'])
    parser.add_argument('--object', default='')
    parser.add_argument('--record-release', action='store_true', help='Observe the healthy deployed SHA in the existing evidence')
    args = parser.parse_args()
    rollback_transaction = None
    if args.operation in ('boot', 'start'):
        for name in ('todo-db', 'todo-app'):
            if gcloud('compute', 'instances', 'describe', name, '--zone=' + ZONE, json_output=True)['status'] != 'RUNNING':
                gcloud('compute', 'instances', 'start', name, '--zone=' + ZONE)
        prepare()
        # A graceful stop deliberately stops containers; unless-stopped does not
        # bring those containers back after a VM reboot.
        if args.operation == 'start':
            ssh('todo-db', 'sudo flock --exclusive --timeout 600 /run/lock/todo-mongo-maintenance.lock docker compose -f /opt/todo/compose.yml up -d --pull never --wait --wait-timeout 120', timeout=780)
            ssh('todo-app', 'sudo docker compose --env-file /opt/todo/release.env -f /opt/todo/compose.yml up -d --pull never --wait --wait-timeout 120')
    elif args.operation == 'stop':
        existing = instances(allow_missing=True)
        for name, vm in existing.items():
            if vm['status'] != 'RUNNING': continue
            release = '--env-file /opt/todo/release.env ' if name == 'todo-app' else ''
            try: ssh(name, f'sudo docker compose {release}-f /opt/todo/compose.yml stop')
            except RuntimeError: pass
        # Attempt both stops even if graceful shutdown failed.
        failures = []
        for name in existing:
            try: gcloud('compute', 'instances', 'stop', name, '--zone=' + ZONE)
            except RuntimeError as error: failures.append(str(error))
        state = snapshot(allow_missing=True)
        assert all(state[n]['status'] in ('TERMINATED', 'NOT_CREATED') for n in ('todo-app', 'todo-db')), failures
    elif args.operation == 'dns': update_duckdns(snapshot())
    elif args.operation == 'prepare': prepare()
    elif args.operation == 'backup':
        command = "sudo systemctl start todo-backup.service && sudo python3 -c \"import pathlib; print(max(pathlib.Path('/opt/todo/backups').glob('todo-*.archive.gz.json')).read_text())\""
        print(ssh('todo-db', command, timeout=660))
    elif args.operation == 'rollback':
        from release_record import GCS, begin
        release_store = GCS()
        rollback_transaction = begin(release_store, 'rollback')
        print(ssh('todo-app', 'sudo /opt/todo/bin/deploy-images.sh rollback'))
    elif args.operation == 'logs':
        diagnostics = {}
        command = "free -m; sudo docker ps -a --format '{{.Names}} {{.Status}}'; for id in $(sudo docker ps -aq); do sudo docker inspect \"$id\" --format '{{.Name}} OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}} Restarts={{.RestartCount}}'; sudo docker logs --tail 100 \"$id\" 2>&1; done; sudo journalctl -u todo-backup.service --no-pager -n 50; sudo systemctl show todo-backup.service --property=Result --property=ExecMainStatus; sudo journalctl -k -b -1 --no-pager -g 'Out of memory|oom-kill|Killed process' -n 10 2>/dev/null || true"
        for name in ('todo-app', 'todo-db'):
            diagnostics[name] = ssh(name, command)
            print(name, diagnostics[name])
        (ROOT / 'docs/evidencias/cloud-diagnostics.json').write_text(json.dumps(diagnostics, indent=2), encoding='utf-8')
    elif args.operation == 'restore':
        import re
        if not re.fullmatch(r'todo/todo-\d{8}T\d{6}Z\.archive\.gz', args.object): raise ValueError('Invalid backup object')
        command = f"sudo bash -c 'set -e; cd /opt/todo; source backup.env; python3 bin/gcs.py download \"$BACKUP_BUCKET\" {args.object} backups/restore.archive.gz; python3 bin/gcs.py download \"$BACKUP_BUCKET\" {args.object}.json backups/restore.archive.gz.json; flock --exclusive --timeout 600 /run/lock/todo-mongo-maintenance.lock python3 bin/verify-backup.py backups/restore.archive.gz'"
        print(ssh('todo-db', command, timeout=960))
    state = snapshot(allow_missing=args.operation == 'stop')
    if args.record_release or args.operation == 'rollback':
        if state['todo-app']['status'] != 'RUNNING':
            raise RuntimeError('Cannot observe a release on a stopped VM; no VM was started')
        state['release'] = deployed_release()
    evidence = ROOT / 'docs' / 'evidencias'; evidence.mkdir(parents=True, exist_ok=True)
    (evidence / ('cloud-' + args.operation + '.json')).write_text(json.dumps(state, indent=2))
    if rollback_transaction is not None:
        from release_record import confirm
        confirm(release_store, rollback_transaction, state)
    print(json.dumps(state, indent=2))

if __name__ == '__main__': main()
