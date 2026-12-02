#!/usr/bin/env python3
"""Rehearse the documented move of a running root receiver to the non-root user.

A disposable deployment directory starts as an older release ran it: that
release's compose.yaml, a host override, its fixed image built from the
release tag (root), config.py, and a database with delivered events and a
WAL. Then, as in docs/operations.md, it takes the snapshot, switches the
checkout and runs tools/ops/nonroot_migration.py (check, backup, stop, own,
start), moves the settings to .env and secret files, rolls back to the old
root release and migrates again. GPSD and the relay are loopback stand-ins
(tools/release/receiver_peers.py); only a public test key is used.
"""

import argparse
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / 'tools/ops/nonroot_migration.py'
SERVICES = ('shirasu', 'metrics', 'backup')
TEST_NSEC = '0' * 63 + '1'
TEST_PUBLIC_KEY = '79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798'
HOST_OVERRIDE = '''# A host override as a deployment keeps it: faster checks for the rehearsal.
services:
''' + ''.join(f'''  {name}:
    healthcheck:
      interval: 2s
''' for name in SERVICES)


def require(condition, message):
    if not condition:
        raise ValueError('Non-root migration rehearsal: ' + message)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def run(arguments, *, cwd=None, environment=None, timeout=600, accepted=(0,)):
    result = subprocess.run(arguments, cwd=cwd, env=environment, capture_output=True, text=True,
                            timeout=timeout, check=False)
    require(result.returncode in accepted, f'command failed ({result.returncode}): '
            + ' '.join(str(part) for part in arguments[:6]) + '\n'
            + (result.stdout[-3000:] + result.stderr[-4000:]).strip())
    return result


def release_override(image_id):
    return 'x-shirasu-release:\n  bundle-manifest-sha256: "rehearsal"\nservices:\n' + ''.join(
        f'  {name}:\n    build: !reset null\n    image: "{image_id}"\n    pull_policy: never\n'
        for name in SERVICES)


def image_id(reference):
    return run(['docker', 'image', 'inspect', '--format', '{{.Id}}', reference]).stdout.strip()


def build_old(ref, directory):
    raw = subprocess.run(['git', '-C', str(ROOT), 'archive', '--format=tar', ref],
                         capture_output=True, check=True, timeout=120).stdout
    with tarfile.open(fileobj=io.BytesIO(raw)) as source:
        source.extractall(directory, filter='data')
    tag = 'shirasu-old-rehearsal:' + uuid.uuid4().hex[:8]
    run(['docker', 'build', '--quiet', '--tag', tag, str(directory)], timeout=900)
    return tag


def check(image, test_image, old_ref):
    work = Path(tempfile.mkdtemp(prefix='shirasu-nonroot-'))
    # The deployment directory name is the Compose project name, as in production.
    deploy = work / ('shirasu-rehearsal-' + uuid.uuid4().hex[:8])
    state = work / 'state'
    deploy.mkdir()
    state.mkdir(mode=0o700)
    project = deploy.name
    peers = project + '-peers'
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('COMPOSE_', 'SHIRASU_', 'DOCKER_DEFAULT'))}
    gpsd_port, relay_port = free_port(), free_port()
    old_tag = build_old(old_ref, work / 'old-source')
    old_id, new_id = image_id(old_tag), image_id(image)
    releases = deploy / 'state/releases'
    for name, identifier in (('old', old_id), ('new', new_id)):
        (releases / name).mkdir(parents=True)
        (releases / name / 'compose.release.yaml').write_text(release_override(identifier))

    def write(name, text, mode=0o600):
        path = deploy / name
        path.write_text(text)
        path.chmod(mode)

    # The old checkout, as a deployment left it (operator files, mode 600).
    shutil.copyfile(work / 'old-source/compose.yaml', deploy / 'compose.yaml')
    write('compose.override.yaml', HOST_OVERRIDE, 0o644)
    write('config.py', f'''SECRET_KEY = "{TEST_NSEC}"
RELAY_URLS = "ws://127.0.0.1:{relay_port}"
GPSD_HOST = "127.0.0.1"
GPSD_PORT = {gpsd_port}
''')
    write('.env', f'COMPOSE_FILE=compose.yaml:compose.override.yaml:{releases}/old/compose.release.yaml\n')
    (deploy / 'secrets').mkdir()

    def compose(*arguments, timeout=600, accepted=(0,)):
        return run(['docker', 'compose', *arguments], cwd=deploy, environment=environment,
                   timeout=timeout, accepted=accepted)

    def tool(step, *arguments, accepted=(0,)):
        result = run([sys.executable, '-B', str(TOOL), step, '--state', str(state), *arguments],
                     cwd=deploy, environment=environment, timeout=900, accepted=accepted)
        require(result.returncode != 0 or result.stdout.rstrip().endswith('ok'), step + ' did not print ok')
        return result

    def events():
        result = compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--history', '--format', 'json')
        return sorted(row['event_id'] for row in json.loads(result.stdout)['events'])

    def user(service):
        container = compose('ps', '--quiet', service).stdout.strip()
        return json.loads(run(['docker', 'inspect', container]).stdout)[0]['Config'].get('User', '')

    def wait_for_event(previous):
        deadline = time.monotonic() + 120
        while len(run(['docker', 'logs', peers]).stdout.split('relay: event ')) - 1 <= previous:
            require(time.monotonic() < deadline, 'no event reached the relay')
            time.sleep(1)

    results = {}
    try:
        run(['docker', 'run', '-d', '--name', peers, '--network', 'host', '--read-only', '--cap-drop', 'ALL',
             test_image, 'python', '-B', '-m', 'tools.release.receiver_peers',
             '--gpsd-port', str(gpsd_port), '--relay-port', str(relay_port), '--interval', '5'])
        # 1. The old release runs as root and delivers an event; the DB has a WAL.
        compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '300', *SERVICES,
                timeout=420)
        wait_for_event(0)
        require(user('shirasu') == '', 'the old release does not run as root')
        compose('exec', '-T', 'shirasu', 'test', '-s', '/data/shirasu.sqlite3-wal')
        before = events()
        require(before, 'the old release saved no event')

        # 2. The snapshot, in the old checkout (docs/operations.md).
        (state / 'before.json').write_text(compose('config', '--format', 'json').stdout)
        shutil.copyfile(deploy / '.env', state / 'env.before')
        shutil.copyfile(deploy / 'config.py', state / 'config.py.before')

        # 3. The checkout moves to the new version; the old one keeps running.
        for name in ('compose.yaml', 'compose.secrets.yaml'):
            shutil.copyfile(ROOT / name, deploy / name)
        new_release = str(releases / 'new/compose.release.yaml')
        tool('check', '--release', new_release)
        tool('backup')
        tool('stop')
        tool('own')
        tool('start', '--release', new_release)
        require(user('shirasu') == '10001:10001', 'the new release does not run as 10001')
        require(set(before) <= set(events()), 'events were lost in the migration')
        results['migrated'] = True

        # 4. The settings move to .env and secret files while it runs.
        write('secrets/shirasu_nsec', TEST_NSEC + '\n')
        write('secrets/shirasu_image_signing_key', '')
        env = (deploy / '.env').read_text().replace('COMPOSE_FILE=compose.yaml:',
                                                    'COMPOSE_FILE=compose.yaml:compose.secrets.yaml:')
        write('.env', env + f'SHIRASU_RELAY_URLS=ws://127.0.0.1:{relay_port}\n'
              f'SHIRASU_GPSD_HOST=127.0.0.1\nSHIRASU_GPSD_PORT={gpsd_port}\n')
        tool('secrets')
        with (deploy / 'config.py').open('r+') as config:
            config.truncate()
        compose('up', '-d', '--no-build', '--pull', 'never', '--force-recreate', '--wait',
                '--wait-timeout', '300', 'shirasu', timeout=420)
        settings = compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--check-settings').stdout
        require(TEST_PUBLIC_KEY in settings, 'the receiver does not use the key from the secret file')
        results['settings_moved'] = True

        # 5. Back to the old release as root, then migrate again.
        tool('rollback')
        require(user('shirasu') == '', 'the rollback does not run the old release as root')
        require((deploy / 'config.py').read_text() == (state / 'config.py.before').read_text(),
                'config.py was not restored')
        require(set(before) <= set(events()), 'events were lost in the rollback')
        results['rolled_back'] = True
        tool('backup')
        tool('stop')
        tool('own')
        tool('start', '--release', new_release)
        require(user('shirasu') == '10001:10001', 'the second migration does not run as 10001')
        results['migrated_again'] = True
        return {'old_release': old_ref, 'old_image': old_id, 'new_image': new_id, **results}
    finally:
        compose('down', '--volumes', '--remove-orphans', '--timeout', '20', accepted=(0, 1))
        run(['docker', 'compose', '-f', str(state / 'before.json'), '--project-directory', str(deploy),
             'down', '--volumes', '--remove-orphans', '--timeout', '20'],
            cwd=deploy, environment=environment, accepted=(0, 1))
        run(['docker', 'rm', '-f', peers], accepted=(0, 1))
        run(['docker', 'rmi', old_tag], accepted=(0, 1))
        # Some files belong to root or 10001 now; remove them in a throwaway container.
        run(['docker', 'run', '--rm', '--network', 'none', '--user', '0:0', '-v', f'{work}:/work',
             '--entrypoint', 'sh', image, '-c', 'rm -rf /work/*'], accepted=(0, 1))
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='new production receiver image')
    parser.add_argument('--test-image', required=True, help='receiver test image (GPSD and relay stand-ins)')
    parser.add_argument('--old-ref', default='images-v5-r7', help='an older release tag that ran as root')
    args = parser.parse_args(argv)
    try:
        result = check(args.image, args.test_image, args.old_ref)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
