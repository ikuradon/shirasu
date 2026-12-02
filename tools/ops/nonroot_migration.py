#!/usr/bin/env python3
"""Move a deployed receiver from root to the fixed non-root user, or back.

Run from the deployment directory (the checkout holding .env, config.py,
secrets/ and backups/) after updating it to the new version. Every step checks
its preconditions, prints what it did and ends with ``ok``; on any failure it
prints ``中止: …`` and changes nothing further. Steps can be repeated.

The snapshot (``before.json``, taken in the old checkout with
``docker compose config --format json``) is the old deployment as it ran: the
old base, the host overrides and the old fixed image. ``rollback`` starts it
again unchanged. See docs/operations.md (非rootへの移行).
"""

import argparse
from datetime import UTC, datetime
import filecmp
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request


RUNTIME_UID = RUNTIME_GID = 10001
RUNTIME_USER = f'{RUNTIME_UID}:{RUNTIME_GID}'
SERVICES = ('shirasu', 'metrics', 'backup')
SECRET_NAMES = ('shirasu_nsec', 'shirasu_image_signing_key')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
WAIT_SECONDS = 300


class Stop(Exception):
    """A failed precondition or step; the message is safe to print."""


def require(condition, message):
    if not condition:
        raise Stop(message)


def run(arguments, *, environment=None, cwd=None, timeout=600, input=None):
    result = subprocess.run(arguments, env=environment, cwd=cwd, input=input, text=True,
                            capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        # Docker's own error lines only; never command output (settings may contain keys).
        detail = '\n'.join(line for line in result.stderr.strip().splitlines()[-5:])
        raise Stop(f'{" ".join(arguments[:3])} が失敗した（終了コード {result.returncode}）\n{detail}')
    return result.stdout


class Deployment:
    def __init__(self, directory, state=None):
        self.directory = Path(directory).absolute()
        require((self.directory / 'compose.yaml').is_file(), 'compose.yaml がない（デプロイのディレクトリで実行する）')
        self.state = self.snapshot_file = None
        if state is None:
            return
        self.state = Path(state).absolute()
        require(self.state.is_dir() and not self.state.is_symlink(), f'控えのディレクトリがない: {self.state}')
        require(self.state.stat().st_mode & 0o077 == 0, '控えのディレクトリの権限が700でない')
        require(not self.state.resolve().is_relative_to(self.directory.resolve() / 'backups'),
                '控えは backups/ の外に置く')
        self.snapshot_file = self.state / 'before.json'
        require(self.snapshot_file.is_file(), f'控えがない: {self.snapshot_file}（旧版の checkout で作る）')

    # -- Compose models ---------------------------------------------------
    def environment(self, compose_file=None):
        environment = {key: value for key, value in os.environ.items() if not key.startswith('COMPOSE_')}
        if compose_file is not None:
            environment['COMPOSE_FILE'] = compose_file
        return environment

    def compose(self, *arguments, compose_file=None, timeout=600):
        return run(['docker', 'compose', *arguments], cwd=self.directory,
                   environment=self.environment(compose_file), timeout=timeout)

    def old(self, *arguments, timeout=600):
        """The snapshot exactly as it ran: old base, host overrides, old image."""
        return run(['docker', 'compose', '-f', str(self.snapshot_file),
                    '--project-directory', str(self.directory), *arguments],
                   cwd=self.directory, environment=self.environment(), timeout=timeout)

    def model(self, compose_file=None):
        return json.loads(self.compose('config', '--format', 'json', compose_file=compose_file))

    def snapshot(self):
        return json.loads(self.snapshot_file.read_text(encoding='utf-8'))

    def compose_files(self):
        lines = [line for line in self.env_lines() if line.startswith('COMPOSE_FILE=')]
        require(len(lines) == 1, '.env に COMPOSE_FILE の行が1つだけあること')
        files = lines[0].removeprefix('COMPOSE_FILE=').strip().split(':')
        require(files and all(files), 'COMPOSE_FILE が空')
        return files

    def env_lines(self):
        path = self.directory / '.env'
        require(path.is_file() and not path.is_symlink(), '.env がない')
        return path.read_text(encoding='utf-8').splitlines()

    def target_files(self, release):
        release = Path(release).absolute()
        require(release.is_file() and 'x-shirasu-release:' in release.read_text(encoding='utf-8'),
                f'新しい版の compose.release.yaml がない: {release}')
        files = self.compose_files()
        require(_is_release(self.directory, files[-1]),
                'COMPOSE_FILE の最後が固定イメージの compose.release.yaml でない')
        return [*files[:-1], str(release)]

    # -- Checks -----------------------------------------------------------
    def project_containers(self, project, status):
        output = run(['docker', 'ps', '--all', '--filter', 'label=com.docker.compose.project=' + project,
                      '--filter', 'status=' + status, '--format', '{{.Label "com.docker.compose.service"}}'])
        return sorted(set(output.split()) & set(SERVICES))

    def require_stopped(self, project):
        for status in ('running', 'restarting'):
            active = self.project_containers(project, status)
            require(not active, '動いているサービスがある: ' + ' '.join(active))

    def running_images(self, project):
        images = {}
        for service in SERVICES:
            output = run(['docker', 'ps', '--filter', 'label=com.docker.compose.project=' + project,
                          '--filter', 'label=com.docker.compose.service=' + service,
                          '--filter', 'status=running', '--format', '{{.ID}}']).split()
            if output:
                require(len(output) == 1, f'{service} のコンテナが複数ある')
                images[service] = run(['docker', 'inspect', '--format', '{{.Image}}', output[0]]).strip()
        return images


def _is_release(directory, name):
    path = Path(name) if Path(name).is_absolute() else Path(directory) / name
    return path.is_file() and 'x-shirasu-release:' in path.read_text(encoding='utf-8')


def layout(model):
    """The parts of a Compose model that must not move between old and new."""
    services = model.get('services', {})
    require(all(name in services for name in SERVICES), 'shirasu・metrics・backup がそろっていない')
    mounts = {}
    for name in SERVICES:
        for volume in services[name].get('volumes', []):
            mounts[(name, volume['target'])] = (volume['type'], volume['source'])
    state = mounts.get(('shirasu', '/data'))
    require(state is not None and state[0] == 'volume', '状態の volume（/data）がない')
    volume = model.get('volumes', {}).get(state[1], {}).get('name')
    require(volume, '状態の volume の実体の名前が分からない')
    config = mounts.get(('shirasu', '/app/config.py'))
    backups = mounts.get(('backup', '/backups'))
    require(backups is not None and backups[0] == 'bind', 'backups の bind がない')
    secrets = {name: value.get('file') for name, value in model.get('secrets', {}).items()}
    return {
        'project': model['name'], 'volume': volume,
        'config': config[1] if config and config[0] == 'bind' else None,
        'backups': backups[1],
        'metrics_backups': mounts.get(('metrics', '/backups'), (None, None))[1],
        'secrets': secrets,
        'images': {name: services[name].get('image') for name in SERVICES},
        'users': {name: services[name].get('user', '') for name in SERVICES},
        'hardened': {name: (services[name].get('user') == RUNTIME_USER
                            and services[name].get('read_only') is True
                            and services[name].get('cap_drop') == ['ALL'])
                     for name in SERVICES},
    }


def compare(before, after, label):
    for key in ('project', 'volume', 'config', 'backups', 'metrics_backups'):
        require(before[key] == after[key],
                f'{label}の {key} が旧版と違う: {before[key]} → {after[key]}'
                '（同じデプロイのディレクトリ・project 名・volume・bind 元で実行する）')


def image_user(image):
    return run(['docker', 'image', 'inspect', '--format', '{{.Config.User}}', image]).strip()


def check(deployment, release=None, *, quiet=False):
    before = layout(deployment.snapshot())
    require(all(IMAGE_ID.fullmatch(image or '') for image in before['images'].values()),
            '控えのイメージが固定の image ID でない（旧版の compose.release.yaml を使っていること）')
    current = layout(deployment.model())
    compare(before, current, '今の設定')
    running = deployment.running_images(before['project'])
    for service, image in running.items():
        require(image in (before['images'][service], current['images'][service]),
                f'動いている {service} のイメージが控えとも今の設定とも違う')
    result = {'project': before['project'], 'volume': before['volume'], 'backups': before['backups'],
              'config': before['config'], 'old_image': before['images']['shirasu'],
              'current_image': current['images']['shirasu'], 'running': sorted(running)}
    if release is not None:
        files = deployment.target_files(release)
        target = layout(deployment.model(':'.join(files)))
        compare(before, target, '新しい設定')
        image = target['images']['shirasu']
        require(IMAGE_ID.fullmatch(image or '') and len(set(target['images'].values())) == 1,
                '新しい設定が3サービスを1つの固定イメージにしていない')
        require(image_user(image) == RUNTIME_USER, '新しいイメージが 10001:10001 で動かない')
        require(all(target['hardened'].values()), '新しい設定の compose.yaml が非rootの設定でない')
        result.update(new_image=image, compose_file=':'.join(files))
    if not quiet:
        for key, value in result.items():
            print(f'{key}: {value}')
    return result


# -- Steps -------------------------------------------------------------------

def backup(deployment):
    """A verified online backup by the old deployment, kept outside backups/."""
    check(deployment, quiet=True)
    directory = deployment.state / 'db'
    directory.mkdir(mode=0o700, exist_ok=True)
    name = 'before-nonroot-' + datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ') + '.sqlite3'
    mount = ['-v', f'{directory}:/out']
    deployment.old('run', '--rm', '--no-deps', '-T', *mount, 'shirasu',
                   'python', '-m', 'shirasu', '--backup', '/out/' + name)
    summary = json.loads(deployment.old('run', '--rm', '--no-deps', '-T', *mount, 'shirasu', 'python', '-m',
                                        'shirasu', '--verify-backup', '/out/' + name, '--format', 'json'))
    events = summary.get('events_verified')
    require(isinstance(events, int), 'バックアップの検証結果が読めない')
    record = {'file': str(directory / name), 'events_verified': events}
    (deployment.state / 'backup.json').write_text(json.dumps(record) + '\n', encoding='utf-8')
    print(f'バックアップ: {record["file"]}（検証済みのイベント {events} 件）')


def stop(deployment):
    info = check(deployment, quiet=True)
    deployment.old('stop', *SERVICES, timeout=300)
    deployment.require_stopped(info['project'])
    print('停止: ' + ' '.join(SERVICES))


OWNERSHIP = '''set -eu
mkdir -p /host/backups/auto /host/backups/manual
links=$(find /data /host/backups/auto /host/backups/manual -type l -print)
if [ -n "$links" ]; then echo 'シンボリックリンクがある' >&2; exit 3; fi
chown -R 10001:10001 /data /host/backups/auto /host/backups/manual
chmod 700 /host/backups/manual
if [ ! -e /host/backups/config-migration ]; then
  mkdir /host/backups/config-migration
  chown "$OPERATOR" /host/backups/config-migration
  chmod 700 /host/backups/config-migration
fi
for f in /host/files/*; do
  if [ -e "$f" ]; then chgrp 10001 "$f"; chmod 640 "$f"; fi
done
'''
# Run as 10001: every path it writes is its own, and it reads the settings and the DB.
VERIFY = '''set -eu
others=$(find /data /backups /manual ! -user 10001 -print)
if [ -n "$others" ]; then echo '10001 の所有でないファイルがある' >&2; exit 3; fi
for d in /data /backups /manual; do touch "$d/.nonroot-check"; rm "$d/.nonroot-check"; done
for f in /host/files/*; do if [ -e "$f" ]; then cat "$f" > /dev/null; fi; done
if [ -e /data/shirasu.sqlite3 ]; then
  python -c "import sqlite3; c = sqlite3.connect('file:/data/shirasu.sqlite3?mode=ro', uri=True); \\
c.execute('SELECT COUNT(*) FROM events').fetchone(); c.close()"
fi
'''


def regular_file(path, label):
    require(not path.is_symlink() and path.is_file(), f'{label} が通常のファイルでない: {path}')


def setting_files(deployment, info):
    """config.py (during the migration) and the secret files, by fixed name only."""
    files = {}
    if info['config'] is not None:
        config = Path(info['config'])
        require(config == deployment.directory / 'config.py', 'config.py の bind 元が想定と違う')
        regular_file(config, 'config.py')
        files['config.py'] = config
    for name in SECRET_NAMES:
        path = deployment.directory / 'secrets' / name
        if path.exists() or path.is_symlink():
            regular_file(path, 'secret')
            files[name] = path
    for name, source in layout(deployment.model())['secrets'].items():
        require(name in SECRET_NAMES and Path(source) == deployment.directory / 'secrets' / name,
                f'想定していない secret: {name}')
    return files


def fresh_info(deployment):
    """A new installation: no snapshot; the built image of the current settings."""
    current = layout(deployment.model())
    image = current['images']['shirasu'] or current['project'] + '-shirasu'
    run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image])
    return {'project': current['project'], 'volume': current['volume'], 'backups': current['backups'],
            'config': current['config'], 'current_image': image}


def own(deployment, fresh=False):
    """Give the stopped deployment's volume and backups to 10001 (one-shot root)."""
    info = fresh_info(deployment) if fresh else check(deployment, quiet=True)
    deployment.require_stopped(info['project'])
    if fresh:
        # Compose creates the volume on first use; an empty one is created here.
        run(['docker', 'volume', 'create', '--label', 'com.docker.compose.project=' + info['project'],
             '--label', 'com.docker.compose.volume=shirasu-state', info['volume']])
    run(['docker', 'volume', 'inspect', info['volume']])
    auto = Path(info['backups'])
    parent = auto.parent
    require(auto.name == 'auto' and parent == deployment.directory / 'backups',
            'backups/auto の bind 元が想定と違う')
    require(parent.is_dir() and not parent.is_symlink() or not parent.exists(), 'backups/ がディレクトリでない')
    for path in (auto, parent / 'manual'):
        require(not path.is_symlink() and (path.is_dir() or not path.exists()), f'ディレクトリでない: {path}')
    parent.mkdir(exist_ok=True)
    files = setting_files(deployment, info)
    image = info['current_image']
    base = ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--pull', 'never',
            '--security-opt', 'no-new-privileges', '--cap-drop', 'ALL', '--entrypoint', 'sh']
    run([*base, '--user', '0:0', '--cap-add', 'CHOWN', '--cap-add', 'FOWNER', '--cap-add', 'DAC_OVERRIDE',
         '-e', f'OPERATOR={os.getuid()}:{os.getgid()}',
         '-v', f'{info["volume"]}:/data', '-v', f'{parent}:/host/backups', *file_mounts(files),
         image, '-c', OWNERSHIP])
    verify_owner(info, files, image)
    print(f'所有者を 10001 にした: volume {info["volume"]}、{auto}、{parent / "manual"}')
    print('グループ 10001・640: ' + ', '.join(files))


def verify_owner(info, files, image):
    auto = Path(info['backups'])
    run(['docker', 'run', '--rm', '--network', 'none', '--read-only', '--pull', 'never', '--cap-drop', 'ALL',
         '--security-opt', 'no-new-privileges', '--user', RUNTIME_USER, '--entrypoint', 'sh',
         '-v', f'{info["volume"]}:/data', '-v', f'{auto}:/backups', '-v', f'{auto.parent / "manual"}:/manual',
         *file_mounts(files, ':ro'), image, '-c', VERIFY])


def file_mounts(files, suffix=''):
    return [argument for name, path in files.items()
            for argument in ('-v', f'{path}:/host/files/{name}{suffix}')]


def secrets(deployment):
    """Only the two secret files: group 10001, 640. The receiver may keep running."""
    info = check(deployment, quiet=True) if deployment.state else fresh_info(deployment)
    files = {name: path for name, path in setting_files(deployment, info).items() if name in SECRET_NAMES}
    require(files, 'secrets/ にファイルがない')
    base = ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--pull', 'never', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--entrypoint', 'sh']
    run([*base, '--user', '0:0', '--cap-add', 'CHOWN', '--cap-add', 'FOWNER', '--cap-add', 'DAC_OVERRIDE',
         *file_mounts(files), info['current_image'], '-c',
         'set -eu; for f in /host/files/*; do chgrp 10001 "$f"; chmod 640 "$f"; done'])
    run([*base, '--user', RUNTIME_USER, *file_mounts(files, ':ro'), info['current_image'], '-c',
         'set -eu; for f in /host/files/*; do cat "$f" > /dev/null; done'])
    print('グループ 10001・640: ' + ', '.join(files))


def write_env_compose_file(deployment, value):
    path = deployment.directory / '.env'
    lines = deployment.env_lines()
    updated = [('COMPOSE_FILE=' + value) if line.startswith('COMPOSE_FILE=') else line for line in lines]
    if updated == lines:
        return False
    temporary = path.with_name('.env.nonroot-tmp')
    require(not temporary.exists(), f'{temporary} が残っている（確かめてから消す）')
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as out:
        out.write('\n'.join(updated) + '\n')
    os.chmod(temporary, path.stat().st_mode & 0o777)
    os.replace(temporary, path)
    return True


def status_events(output):
    status = json.loads(output)
    require(isinstance(status.get('counts'), dict), '--status の結果が読めない')
    return sum(value for value in status['counts'].values() if isinstance(value, int))


def expected_events(deployment):
    path = deployment.state / 'backup.json'
    return json.loads(path.read_text())['events_verified'] if path.exists() else 0


def verify_running(deployment, compose, user):
    """Healthy containers, the expected user, a readable DB and real metrics."""
    for service in SERVICES:
        container = compose('ps', '--quiet', service).strip()
        require(re.fullmatch(r'[0-9a-f]{12,64}', container), f'{service} のコンテナがない')
        state = json.loads(run(['docker', 'inspect', container]))[0]
        require(state['State'].get('Health', {}).get('Status') == 'healthy', f'{service} が healthy でない')
        require(state['Config'].get('User', '') == user, f'{service} のユーザーが {user or "root"} でない')
        ids = compose('exec', '-T', service, 'id', '-u').strip(), compose('exec', '-T', service, 'id', '-g').strip()
        expected = (str(RUNTIME_UID), str(RUNTIME_GID)) if user else ('0', '0')
        require(ids == expected, f'{service} が {":".join(expected)} で動いていない')
    events = status_events(compose('exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--status', '--format', 'json'))
    require(events >= expected_events(deployment), f'イベントが移行前のバックアップより少ない（{events} 件）')
    port = '127.0.0.1:9016'
    with urllib.request.urlopen(f'http://{port}/metrics', timeout=10) as response:
        metrics = response.read().decode()
    for line in ('shirasu_state_readable 1', 'shirasu_backup_state_readable 1'):
        require(line in metrics.splitlines(), f'メトリクスに {line} がない')
    print(f'healthy: {" ".join(SERVICES)}（{user or "root"}）、イベント {events} 件、'
          'メトリクスで状態とバックアップが読める')


def start(deployment, release):
    info = check(deployment, release, quiet=True)
    if write_env_compose_file(deployment, info['compose_file']):
        print('.env の COMPOSE_FILE を新しい版にした')
    deployment.compose('config', '--quiet')
    deployment.compose('up', '-d', '--no-build', '--pull', 'never', '--force-recreate', '--wait',
                       '--wait-timeout', str(WAIT_SECONDS), *SERVICES, timeout=WAIT_SECONDS + 120)
    verify_running(deployment, deployment.compose, RUNTIME_USER)


def rollback(deployment):
    """Stop, restore .env and config.py, then start the snapshot (old image, root)."""
    info = check(deployment, quiet=True)
    for name in ('env.before', 'config.py.before'):
        regular_file(deployment.state / name, '控え')
    # 1. Stop whatever runs now.
    deployment.compose('stop', *SERVICES, timeout=300)
    deployment.require_stopped(info['project'])
    print('停止: ' + ' '.join(SERVICES))
    # 2. Restore the settings; config.py keeps its inode, owner and mode.
    env, config = deployment.directory / '.env', deployment.directory / 'config.py'
    temporary = env.with_name('.env.nonroot-tmp')
    require(not temporary.exists(), f'{temporary} が残っている（確かめてから消す）')
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
        out.write((deployment.state / 'env.before').read_bytes())
    os.replace(temporary, env)
    regular_file(config, 'config.py')
    with config.open('r+b') as out:
        out.write((deployment.state / 'config.py.before').read_bytes())
        out.truncate()
    require(filecmp.cmp(env, deployment.state / 'env.before', shallow=False)
            and filecmp.cmp(config, deployment.state / 'config.py.before', shallow=False), '設定を戻せなかった')
    print('.env と config.py を控えに戻した')
    # 3. Start the old deployment exactly as it ran.
    deployment.old('up', '-d', '--no-build', '--pull', 'never', '--force-recreate', '--wait',
                   '--wait-timeout', str(WAIT_SECONDS), *SERVICES, timeout=WAIT_SECONDS + 120)
    verify_running(deployment, deployment.old, layout(deployment.snapshot())['users']['shirasu'])


STEPS = {'check': check, 'backup': backup, 'stop': stop, 'own': own, 'start': start,
         'secrets': secrets, 'rollback': rollback}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('step', choices=STEPS)
    parser.add_argument('--state', type=Path, help='控えのディレクトリ（backups/ の外、700）')
    parser.add_argument('--fresh', action='store_true', help='own・secrets: 新しく設置するとき（控えなし）')
    parser.add_argument('--release', type=Path, help='新しい版の compose.release.yaml（check・start）')
    args = parser.parse_args(argv)
    try:
        require(args.fresh == (args.state is None), '--state か --fresh のどちらか一方を指定する')
        require(not args.fresh or args.step in ('own', 'secrets'), '--fresh は own・secrets だけ')
        deployment = Deployment(Path.cwd(), args.state)
        if args.step == 'own':
            own(deployment, fresh=args.fresh)
        elif args.step == 'start':
            require(args.release is not None, 'start には --release が要る')
            start(deployment, args.release)
        elif args.step == 'check':
            check(deployment, args.release)
        else:
            STEPS[args.step](deployment)
    except Stop as error:
        print('中止: ' + str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print('中止: ' + type(error).__name__ + ': ' + str(error), file=sys.stderr)
        return 1
    print('ok')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
