#!/usr/bin/env python3
"""Run the documented move of a running root receiver to the non-root user.

The deployment directory is a git worktree at an older release tag that ran
as root: its compose.yaml, a host override, its fixed image built from that
tag, config.py and a database with delivered events and a WAL. The shell
blocks of docs/operations.md (非rootへの移行 and config.pyから環境変数への移行)
then run as written, only with the placeholders filled in: the migration, the
move to secret files, the rollback to root, the second migration and the
second settings move (reusing the files left from the first), and finally the
settings rollback. GPSD and the relay are loopback stand-ins
(tools/release/receiver_peers.py); only a public test key is used.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
SERVICES = ('shirasu', 'metrics', 'backup')
TEST_NSEC = '0' * 63 + '1'
TEST_PUBLIC_KEY = '79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798'
HOST_OVERRIDE = """# A host override as a deployment keeps it: faster checks for the rehearsal.
services:
""" + ''.join(
    f"""  {name}:
    healthcheck:
      interval: 2s
"""
    for name in SERVICES
)
NONROOT = '### 非rootへの移行'
SETTINGS = '### config.pyから環境変数への移行'


def require(condition, message):
    if not condition:
        raise ValueError('Non-root migration rehearsal: ' + message)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def run(arguments, *, cwd=None, environment=None, timeout=600, accepted=(0,)):
    result = subprocess.run(
        arguments, cwd=cwd, env=environment, capture_output=True, text=True, timeout=timeout, check=False
    )
    require(
        result.returncode in accepted,
        f'command failed ({result.returncode}): '
        + ' '.join(str(part) for part in arguments[:6])
        + '\n'
        + (result.stdout[-3000:] + result.stderr[-4000:]).strip(),
    )
    return result


def blocks(markdown, heading):
    """The sh blocks of one documentation section, as an operator pastes them."""
    start = markdown.index(heading + '\n') + len(heading) + 1
    following = re.search(r'^#{2,3} ', markdown[start:], re.MULTILINE)
    section = markdown[start : start + following.start()] if following else markdown[start:]
    return [
        re.sub('^' + indent, '', body, flags=re.MULTILINE)
        for indent, body in re.findall(r'^( *)```sh\n(.*?)^\1```', section, re.MULTILINE | re.DOTALL)
    ]


def block(candidates, marker):
    found = [text for text in candidates if marker in text]
    require(len(found) == 1, f'expected one documented block containing {marker!r}, found {len(found)}')
    return found[0]


def block_after(candidates, marker):
    """The block right after the one containing marker (steps without a unique text)."""
    index = candidates.index(block(candidates, marker))
    require(index + 1 < len(candidates), f'no documented block after {marker!r}')
    return candidates[index + 1]


def release_override(identifier):
    return 'x-shirasu-release:\n  bundle-manifest-sha256: "rehearsal"\nservices:\n' + ''.join(
        f'  {name}:\n    build: !reset null\n    image: "{identifier}"\n    pull_policy: never\n' for name in SERVICES
    )


def image_id(reference):
    return run(['docker', 'image', 'inspect', '--format', '{{.Id}}', reference]).stdout.strip()


def check(image, test_image, old_ref):  # noqa: C901 - one linear scenario
    markdown = (ROOT / 'docs/operations.md').read_text(encoding='utf-8')
    nonroot, settings = blocks(markdown, NONROOT), blocks(markdown, SETTINGS)
    work = Path(tempfile.mkdtemp(prefix='shirasu-nonroot-'))
    # The deployment directory name is the Compose project name, as in production.
    deploy = work / ('shirasu-rehearsal-' + uuid.uuid4().hex[:8])
    peers = deploy.name + '-peers'
    old_commit = run(['git', '-C', str(ROOT), 'rev-parse', '--verify', old_ref + '^{commit}']).stdout.strip()
    new_commit = run(['git', '-C', str(ROOT), 'rev-parse', '--verify', 'HEAD^{commit}']).stdout.strip()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('COMPOSE_', 'SHIRASU_', 'DOCKER_DEFAULT', 'PYTHON'))
    }
    # "$HOME/shirasu-nonroot" in the documented commands; keep Docker's own settings.
    environment.update(HOME=str(work), DOCKER_CONFIG=os.environ.get('DOCKER_CONFIG', str(Path.home() / '.docker')))
    gpsd_port, relay_port = free_port(), free_port()
    new_release = str(deploy / 'state/releases/new/compose.release.yaml')
    old_tag = 'shirasu-old-rehearsal:' + uuid.uuid4().hex[:8]

    def compose(*arguments, timeout=600, accepted=(0,)):
        return run(
            ['docker', 'compose', *arguments], cwd=deploy, environment=environment, timeout=timeout, accepted=accepted
        )

    def paste(text, *, ends_with_ok=True):
        """Run one documented block in the deployment directory, as pasted."""
        text = text.replace('<旧版のcommit>', old_commit).replace(
            '/absolute/path/to/new/compose.release.yaml', new_release
        )
        result = run(['bash', '-c', text], cwd=deploy, environment=environment, timeout=1200)
        require(
            not ends_with_ok or result.stdout.rstrip().endswith('ok'),
            'a documented block did not end with ok:\n' + text,
        )
        return result.stdout

    def write(name, text, mode=0o600):
        path = deploy / name
        path.write_text(text)
        path.chmod(mode)

    def events():
        result = compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--history', '--format', 'json')
        return sorted(row['event_id'] for row in json.loads(result.stdout)['events'])

    def user(service):
        container = compose('ps', '--quiet', service).stdout.strip()
        return json.loads(run(['docker', 'inspect', container]).stdout)[0]['Config'].get('User', '')

    def add_secret_file():
        env = (deploy / '.env').read_text()
        require('compose.secrets.yaml' not in env, 'compose.secrets.yaml is already in COMPOSE_FILE')
        write('.env', env.replace('COMPOSE_FILE=compose.yaml:', 'COMPOSE_FILE=compose.yaml:compose.secrets.yaml:'))

    def migrate():
        for marker in (' snapshot ', ' stop ', ' start '):
            paste(block(nonroot, marker))
        require(user('shirasu') == '10001:10001', 'the new release does not run as 10001')

    def move_settings(first):
        if first:
            # A check, not a block: grep finds the warning (exit 0) or the block fails.
            paste(block(settings, 'config.py is deprecated'), ends_with_ok=False)
        for marker in (
            'settings-before.txt.new',
            'shirasu_nsec.tmp',
            'nonroot_migration secrets',
            'env-additions.new',
            '>> .env',
        ):
            paste(block(settings, marker))
        add_secret_file()
        paste(block(settings, 'settings-after.txt'))
        paste(block_after(settings, 'settings-after.txt'))
        paste(block(settings, ': > config.py'))
        output = compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--check-settings').stdout
        require(TEST_PUBLIC_KEY in output, 'the receiver does not use the key from the secret file')

    results = {}
    run(['git', '-C', str(ROOT), 'worktree', 'add', '--detach', str(deploy), old_commit])
    try:
        run(['docker', 'build', '--quiet', '--tag', old_tag, str(deploy)], timeout=900)
        for name, identifier in (('old', image_id(old_tag)), ('new', image_id(image))):
            (deploy / 'state/releases' / name).mkdir(parents=True)
            (deploy / 'state/releases' / name / 'compose.release.yaml').write_text(release_override(identifier))
        write('compose.override.yaml', HOST_OVERRIDE, 0o644)
        write(
            'config.py',
            f'''SECRET_KEY = "{TEST_NSEC}"
RELAY_URLS = "ws://127.0.0.1:{relay_port}"
GPSD_HOST = "127.0.0.1"
GPSD_PORT = {gpsd_port}
''',
        )
        write(
            '.env',
            f'COMPOSE_FILE=compose.yaml:compose.override.yaml:{deploy}/state/releases/old/compose.release.yaml\n',
        )
        run(
            [
                'docker',
                'run',
                '-d',
                '--name',
                peers,
                '--network',
                'host',
                '--read-only',
                '--cap-drop',
                'ALL',
                test_image,
                'python',
                '-B',
                '-m',
                'tools.release.receiver_peers',
                '--gpsd-port',
                str(gpsd_port),
                '--relay-port',
                str(relay_port),
                '--interval',
                '5',
            ]
        )

        # 1. The old release runs as root and delivers an event; the DB has a WAL.
        compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '300', *SERVICES, timeout=420)
        deadline = time.monotonic() + 120
        while 'relay: event ' not in run(['docker', 'logs', peers]).stdout:
            require(time.monotonic() < deadline, 'no event reached the relay')
            time.sleep(1)
        require(user('shirasu') == '', 'the old release does not run as root')
        compose('exec', '-T', 'shirasu', 'test', '-s', '/data/shirasu.sqlite3-wal')
        before = events()
        require(before, 'the old release saved no event')

        # 2. The checkout moves to the new version, then the documented steps.
        run(['git', '-C', str(deploy), 'checkout', '--quiet', '--detach', new_commit])
        migrate()
        require(set(before) <= set(events()), 'events were lost in the migration')
        state = work / 'shirasu-nonroot'
        kept = '\n'.join(
            path.read_text(errors='replace')
            for path in (state / 'snapshot').rglob('*')
            if path.is_file() and path.name not in ('env.before', 'config.py.before')
        )
        require(
            TEST_NSEC not in kept and str(relay_port) not in kept,
            'the snapshot keeps settings outside env.before and config.py.before',
        )
        results['migrated'] = True
        move_settings(first=True)
        results['settings_moved'] = True

        # 3. Back to the old release as root, then everything again.
        paste(block(nonroot, ' rollback '))
        require(user('shirasu') == '', 'the rollback does not run the old release as root')
        require(
            (deploy / 'config.py').read_bytes() == (state / 'snapshot/config.py.before').read_bytes(),
            'config.py was not restored',
        )
        require(set(before) <= set(events()), 'events were lost in the rollback')
        results['rolled_back'] = True
        migrate()
        results['migrated_again'] = True
        move_settings(first=False)
        results['settings_moved_again'] = True

        # 4. The settings rollback of the same version.
        paste(block(settings, 'cp "$dir/config.py" config.py'))
        paste(block_after(settings, 'cp "$dir/config.py" config.py'))
        require(user('shirasu') == '10001:10001', 'the settings rollback changed the user')
        results['settings_rolled_back'] = True
        return {'old_release': old_ref, 'old_commit': old_commit, **results}
    finally:
        compose('down', '--volumes', '--remove-orphans', '--timeout', '20', accepted=(0, 1))
        run(['docker', 'rm', '-f', peers], accepted=(0, 1))
        # Some files belong to root or 10001 now; remove them in a throwaway container.
        run(
            [
                'docker',
                'run',
                '--rm',
                '--network',
                'none',
                '--user',
                '0:0',
                '-v',
                f'{work}:/work',
                '--entrypoint',
                'sh',
                image,
                '-c',
                'rm -rf /work/* /work/.[!.]*',
            ],
            accepted=(0, 1),
        )
        run(['docker', 'rmi', old_tag], accepted=(0, 1))
        run(['git', '-C', str(ROOT), 'worktree', 'prune'], accepted=(0, 1))
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='new production receiver image (built from HEAD)')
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
