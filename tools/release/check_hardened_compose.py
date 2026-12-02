#!/usr/bin/env python3
"""Run the receiver's Compose services as deployed: non-root, read-only, no capabilities.

Starts from state an older root receiver left behind, changes its ownership
with the documented one-shot command (docs/operations.md), then runs
compose.yaml with compose.secrets.yaml until shirasu, metrics and backup are
healthy, and creates and verifies backups. Only synthetic settings, a public
test key, a new Compose project and loopback stand-ins for GPSD and a relay
(tools/release/receiver_peers.py) are used. No live settings are read.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_USER = '10001:10001'
SERVICES = ('shirasu', 'metrics', 'backup')
# Public test key; no deployment credentials.
TEST_NSEC = '0' * 63 + '1'

# The documented one-shot ownership change, run as root with only the
# capabilities it needs. Keep identical to docs/operations.md (a test checks).
OWNERSHIP_RUN = ('run', '--rm', '--no-deps', '-T', '--user', '0:0',
                 '--cap-add', 'CHOWN', '--cap-add', 'FOWNER', '--cap-add', 'DAC_OVERRIDE')
OWNERSHIP_SCRIPT = '''chown -R 10001:10001 /data /backups
mkdir -p /host/backups/manual /host/backups/config-migration
chown -R 10001:10001 /host/backups/manual
chmod 700 /host/backups/manual
chown "$OPERATOR" /host/backups/config-migration
chmod 700 /host/backups/config-migration
for f in /host/config.py /host/secrets/shirasu_nsec /host/secrets/shirasu_image_signing_key; do
  if [ -e "$f" ]; then chgrp 10001 "$f"; chmod 640 "$f"; fi
done'''
# Run as the receiver user afterwards (backup service): everything it must
# write is its own. Then the receiver must be able to read config.py and the
# secret files (keep both identical to docs/operations.md as well).
OWNERSHIP_CHECK = '''test -z "$(find /data /backups ! -user 10001 -print -quit)"
touch /data/.write-check /backups/.write-check
rm /data/.write-check /backups/.write-check'''
READ_CHECK = ("import pathlib; [p.open('rb').close() for p in "
              "(pathlib.Path('/app/config.py'), *pathlib.Path('/run/secrets').glob('*'))]")


def require(condition, message):
    if not condition:
        raise ValueError('Hardened Compose check: ' + message)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def run(arguments, *, cwd=None, environment=None, timeout=120, accepted=(0,), input=None):
    result = subprocess.run(arguments, cwd=cwd, env=environment, input=input, capture_output=True,
                            text=True, timeout=timeout, check=False)
    require(result.returncode in accepted, f'command failed ({result.returncode}): '
            + ' '.join(arguments[:4]) + '\n' + result.stderr[-4000:].strip())
    return result


def wait_healthy(compose, services, logs, timeout=240):
    deadline = time.monotonic() + timeout
    while True:
        states = {}
        for name in services:
            container = compose('ps', '--all', '--quiet', name).stdout.strip()
            states[name] = json.loads(run(['docker', 'inspect', container]).stdout)[0]
        health = {name: state['State'].get('Health', {}).get('Status') for name, state in states.items()}
        if all(value == 'healthy' for value in health.values()):
            return states
        require(all(state['State']['Running'] for state in states.values()),
                'a service stopped: ' + json.dumps(health) + '\n' + logs())
        require(time.monotonic() < deadline, 'services did not become healthy: '
                + json.dumps(health) + '\n' + logs())
        time.sleep(2)


def check(image, test_image):
    root = Path(tempfile.mkdtemp(prefix='shirasu-hardened-'))
    project = 'shirasu-hardened-' + uuid.uuid4().hex[:12]
    peers = project + '-peers'
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('COMPOSE_', 'SHIRASU_', 'DOCKER_DEFAULT'))}
    gpsd_port, relay_port = free_port(), free_port()
    for name in ('compose.yaml', 'compose.secrets.yaml'):
        shutil.copyfile(ROOT / name, root / name)
    (root / 'compose.ci.yaml').write_text('services:\n' + ''.join(
        f'''  {name}:
    build: !reset null
    image: "{image}"
    pull_policy: never
    healthcheck:
      interval: 2s
''' for name in SERVICES))
    # Settings as an operator leaves them: their own files, readable only by them.
    (root / '.env').write_text(f'''SHIRASU_RELAY_URLS=ws://127.0.0.1:{relay_port}
SHIRASU_GPSD_HOST=127.0.0.1
SHIRASU_GPSD_PORT={gpsd_port}
''')
    (root / 'config.py').write_text('')
    (root / 'secrets').mkdir(mode=0o700)
    (root / 'secrets/shirasu_nsec').write_text(TEST_NSEC + '\n')
    (root / 'secrets/shirasu_image_signing_key').write_text('')
    for name in ('.env', 'config.py', 'secrets/shirasu_nsec', 'secrets/shirasu_image_signing_key'):
        (root / name).chmod(0o600)

    def compose(*arguments, **options):
        return run(['docker', 'compose', '--project-directory', str(root), '--project-name', project,
                    '-f', 'compose.yaml', '-f', 'compose.secrets.yaml', '-f', 'compose.ci.yaml',
                    *arguments], cwd=root, environment=environment, **options)

    def logs():
        return compose('logs', '--no-color', '--tail', '80', accepted=(0, 1)).stdout[-8000:]

    try:
        model = json.loads(compose('config', '--format', 'json').stdout)
        for name in SERVICES:
            service = model['services'][name]
            require(service.get('user') == RUNTIME_USER and service.get('read_only') is True
                    and service.get('cap_drop') == ['ALL']
                    and service.get('security_opt') == ['no-new-privileges:true']
                    and service.get('tmpfs') == ['/tmp'], 'service is not hardened: ' + name)
        require(model['services']['shirasu']['network_mode'] == 'host', 'receiver left the host network')
        require(model['services']['backup']['network_mode'] == 'none', 'backup gained a network')
        require([port['host_ip'] + ':' + str(port['published']) for port in
                 model['services']['metrics']['ports']] == ['127.0.0.1:9016'], 'metrics port changed')

        # State as an older root receiver left it: a root-owned database, and a
        # backups/auto directory Docker created for the bind mount.
        compose('run', '--rm', '--no-deps', '-T', '--user', '0:0', '--cap-add', 'CHOWN',
                '--cap-add', 'FOWNER', '--cap-add', 'DAC_OVERRIDE', '--entrypoint', 'sh', 'backup', '-ec',
                'chown 0:0 /data /backups && chmod 755 /data /backups\n'
                'python -c "import sqlite3; sqlite3.connect(\'/data/shirasu.sqlite3\').close()"\n'
                'touch /backups/left-by-root')
        failed = compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'sh', 'backup', '-ec',
                         OWNERSHIP_CHECK, accepted=(0, 1, 2))
        require(failed.returncode != 0, 'root-owned state was writable before the migration')

        # The operator as the container sees them: rootless Docker maps the
        # invoking user to root. Production uses rootful Docker and $(id -u).
        rootless = 'rootless' in run(['docker', 'info', '--format', '{{json .SecurityOptions}}']).stdout
        operator = '0:0' if rootless else f'{os.getuid()}:{os.getgid()}'
        mounts = ('-v', f'{root}/backups:/host/backups', '-v', f'{root}/config.py:/host/config.py',
                  '-v', f'{root}/secrets:/host/secrets', '--entrypoint', 'sh')
        compose(*OWNERSHIP_RUN, '-e', 'OPERATOR=' + operator, *mounts, 'backup', '-ec', OWNERSHIP_SCRIPT)
        compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'sh', 'backup', '-ec', OWNERSHIP_CHECK)
        compose('run', '--rm', '--no-deps', '-T', 'shirasu', 'python', '-c', READ_CHECK)
        owners = compose(*OWNERSHIP_RUN, *mounts, 'backup', '-ec',
                         'cd /host && stat -c "%n %u:%g %a" config.py secrets/shirasu_nsec '
                         'secrets/shirasu_image_signing_key backups/manual backups/config-migration').stdout
        require(owners.split('\n')[:5] == [
            f'config.py {operator.split(":")[0]}:10001 640',
            f'secrets/shirasu_nsec {operator.split(":")[0]}:10001 640',
            f'secrets/shirasu_image_signing_key {operator.split(":")[0]}:10001 640',
            'backups/manual 10001:10001 700',
            f'backups/config-migration {operator} 700'], 'unexpected owners or modes:\n' + owners)

        run(['docker', 'run', '-d', '--name', peers, '--network', 'host', '--read-only',
             '--cap-drop', 'ALL', test_image, 'python', '-B', '-m', 'tools.release.receiver_peers',
             '--gpsd-port', str(gpsd_port), '--relay-port', str(relay_port)])
        deadline = time.monotonic() + 30
        while 'peers: ready' not in run(['docker', 'logs', peers]).stdout:
            require(time.monotonic() < deadline, 'GPSD and relay stand-ins did not start')
            time.sleep(0.5)

        # The receiver first: it initializes the database the others read.
        for group in (('shirasu',), ('metrics', 'backup')):
            compose('up', '-d', '--no-build', '--pull', 'never', *group, timeout=180)
            wait_healthy(compose, group, logs)
        for name in SERVICES:
            container = compose('ps', '--quiet', name).stdout.strip()
            state = json.loads(run(['docker', 'inspect', container]).stdout)[0]
            host = state['HostConfig']
            require(state['Config']['User'] == RUNTIME_USER and host['ReadonlyRootfs'] is True
                    and host['CapDrop'] == ['ALL'] and not host.get('CapAdd')
                    and 'no-new-privileges:true' in host['SecurityOpt'] and not host['Privileged'],
                    'running service is not hardened: ' + name)
            uid = compose('exec', '-T', name, 'id', '-u').stdout.strip()
            require(uid == '10001', 'service does not run as 10001: ' + name)
        compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--health')
        require('relay: event ' in run(['docker', 'logs', peers]).stdout, 'no event reached the relay')
        with urllib.request.urlopen('http://127.0.0.1:9016/metrics', timeout=5) as response:
            metrics = response.read().decode()
        require(response.status == 200 and 'shirasu_' in metrics, 'metrics are not served on 127.0.0.1:9016')

        automatic = sorted(path.name for path in (root / 'backups/auto').glob('auto-*.sqlite3'))
        require(len(automatic) == 1, 'the backup worker did not keep one backup')
        compose('run', '--rm', '--no-deps', '-T', '-v', f'{root}/backups/auto:/backups:ro', 'shirasu',
                'python', '-m', 'shirasu', '--verify-backup', '/backups/' + automatic[0])
        # The documented manual backup, while the receiver runs.
        compose('run', '--rm', '--no-deps', '-T', '-v', f'{root}/backups/manual:/backups', 'shirasu',
                'python', '-m', 'shirasu', '--backup', '/backups/manual-check.sqlite3')
        compose('run', '--rm', '--no-deps', '-T', '-v', f'{root}/backups/manual:/backups:ro', 'shirasu',
                'python', '-m', 'shirasu', '--verify-backup', '/backups/manual-check.sqlite3')
        compose('stop', timeout=120)
        for name in SERVICES:
            container = compose('ps', '--all', '--quiet', name).stdout.strip()
            state = json.loads(run(['docker', 'inspect', container]).stdout)[0]['State']
            require(not state['Running'] and state['ExitCode'] == 0, 'service did not stop cleanly: ' + name)
        return {'services': list(SERVICES), 'user': RUNTIME_USER, 'automatic_backup': automatic[0],
                'manual_backup': 'manual-check.sqlite3', 'metrics': '127.0.0.1:9016'}
    finally:
        compose('down', '--volumes', '--remove-orphans', '--timeout', '20', accepted=(0, 1))
        run(['docker', 'rm', '-f', peers], accepted=(0, 1))
        # Files now belong to 10001; remove them as root in a throwaway container.
        run(['docker', 'run', '--rm', '--network', 'none', '--user', '0:0', '-v', f'{root}:/work',
             '--entrypoint', 'sh', image, '-c', 'rm -rf /work/backups /work/secrets'], accepted=(0, 1))
        shutil.rmtree(root, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='production receiver image')
    parser.add_argument('--test-image', required=True, help='receiver test image (GPSD and relay stand-ins)')
    args = parser.parse_args(argv)
    try:
        result = check(args.image, args.test_image)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
