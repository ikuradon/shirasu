#!/usr/bin/env python3
"""Move a deployed receiver from root to the fixed non-root user, or back.

Run from the deployment directory (the checkout holding .env, config.py,
secrets/ and backups/) after updating it to the new version. Every step checks
its preconditions, prints what it did and ends with ``ok``; on any failure it
prints ``中止: …`` and changes nothing further. Steps can be repeated.

``snapshot`` keeps what the old deployment needs to start again, and no
expanded configuration: the old commit's unexpanded Compose files, the host
override and fixed-image files, ``.env`` and ``config.py`` (both secret), and
``before.json``, an allowlist of the project, the real volume and bind
sources, users and fixed images. Docker's and the application's own error
output is never printed (it may contain settings); it goes to ``tool.log``
in the private state directory. See docs/operations.md (非rootへの移行).
"""

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request


RUNTIME_UID = RUNTIME_GID = 10001
RUNTIME_USER = f'{RUNTIME_UID}:{RUNTIME_GID}'
ROOT_USERS = ('', '0', '0:0', 'root')
SERVICES = ('shirasu', 'metrics', 'backup')
SECRET_NAMES = ('shirasu_nsec', 'shirasu_image_signing_key')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
CONTAINER_ID = re.compile(r'[0-9a-f]{64}')
WAIT_SECONDS = 300
STOPPED = ('exited', 'created', 'dead')
LOG: Path | None = None


class Stop(Exception):
    """A failed precondition or step; the message is fixed text, safe to print."""


def require(condition, message):
    if not condition:
        raise Stop(message)


def log(text):
    if LOG is None:
        return
    try:
        with os.fdopen(
            os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600),
            'a',
            encoding='utf-8',
            errors='replace',
        ) as stream:
            stream.write(datetime.now(UTC).isoformat() + ' ' + text + '\n')
    except OSError:
        pass


def run(arguments, label, *, environment=None, cwd=None, timeout=600):
    """Run a command; on failure report only ``label`` (stderr goes to tool.log)."""
    try:
        result = subprocess.run(
            arguments, env=environment, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise Stop(f'{label}が時間内に終わらなかった') from None
    if result.returncode:
        log(f'{label}: exit {result.returncode}\n{result.stderr[-8000:]}')
        raise Stop(f'{label}が失敗した（終了コード {result.returncode}。詳細は控えの tool.log）')
    return result.stdout


def write_private(path, data, mode=0o600):
    """A new file only (never follows or replaces an existing path)."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), 'wb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def require_private(path, *, directory=False):
    kind = 'ディレクトリ' if directory else 'ファイル'
    require(not path.is_symlink() and (path.is_dir() if directory else path.is_file()), f'控えの{kind}でない: {path}')
    status = path.lstat()
    require(status.st_uid == os.getuid(), f'控えの所有者が自分でない: {path}')
    require(status.st_mode & 0o777 == (0o700 if directory else 0o600), f'控えの権限が違う: {path}')


def is_release(path):
    return path.is_file() and not path.is_symlink() and 'x-shirasu-release:' in path.read_text(encoding='utf-8')


def regular_file(path, label):
    require(not path.is_symlink() and path.is_file(), f'{label} が通常のファイルでない: {path}')


class Deployment:
    def __init__(self, directory, state=None, *, create=False):
        self.directory = Path(directory).absolute()
        require((self.directory / 'compose.yaml').is_file(), 'compose.yaml がない（デプロイのディレクトリで実行する）')
        self.state = None
        if state is None:
            return
        self.state = Path(state).absolute()
        require(
            not self.state.resolve().is_relative_to(self.directory.resolve() / 'backups'), '控えは backups/ の外に置く'
        )
        if create and not self.state.exists() and not self.state.is_symlink():
            self.state.mkdir(mode=0o700, parents=True)
            self.state.chmod(0o700)
        require_private(self.state, directory=True)
        global LOG
        LOG = self.state / 'tool.log'
        leftovers = sorted(path.name for path in self.state.glob('.*-tmp*'))
        require(not leftovers, '途中で作られた控えがある: ' + ', '.join(leftovers) + '（中身を確かめてから消す）')
        self.snapshot_dir = self.state / 'snapshot'

    # -- Compose ----------------------------------------------------------
    def environment(self, compose_file=None):
        environment = {key: value for key, value in os.environ.items() if not key.startswith('COMPOSE_')}
        if compose_file is not None:
            environment['COMPOSE_FILE'] = compose_file
        return environment

    def compose(self, *arguments, compose_file=None, label='docker compose', timeout=600):
        return run(
            ['docker', 'compose', *arguments],
            label,
            cwd=self.directory,
            environment=self.environment(compose_file),
            timeout=timeout,
        )

    def old(self, *arguments, label='旧版の docker compose', timeout=600):
        """The old deployment, rebuilt from the snapshot's unexpanded files and env.before."""
        record = self.record()
        files = [
            argument
            for name in record['compose_files']
            for argument in ('-f', str(self.snapshot_dir / 'compose' / name))
        ]
        return run(
            [
                'docker',
                'compose',
                '-p',
                record['project'],
                '--project-directory',
                str(self.directory),
                '--env-file',
                str(self.snapshot_dir / 'env.before'),
                *files,
                *arguments,
            ],
            label,
            cwd=self.directory,
            environment=self.environment(),
            timeout=timeout,
        )

    def model(self, compose_file=None):
        return json.loads(self.compose('config', '--format', 'json', compose_file=compose_file, label='設定の読み込み'))

    def old_model(self):
        return json.loads(self.old('config', '--format', 'json', label='旧版の設定の読み込み'))

    # -- .env -------------------------------------------------------------
    def env_lines(self):
        path = self.directory / '.env'
        regular_file(path, '.env')
        return path.read_text(encoding='utf-8').splitlines()

    def compose_files(self):
        lines = [line for line in self.env_lines() if line.startswith('COMPOSE_FILE=')]
        require(len(lines) == 1, '.env に COMPOSE_FILE の行が1つだけあること')
        files = lines[0].removeprefix('COMPOSE_FILE=').strip().split(':')
        require(files and all(files), 'COMPOSE_FILE が空')
        return files

    def path(self, name):
        return Path(name) if Path(name).is_absolute() else self.directory / name

    def target_files(self, release):
        release = Path(release).absolute()
        require(is_release(release), f'新しい版の compose.release.yaml がない: {release}')
        files = self.compose_files()
        require(is_release(self.path(files[-1])), 'COMPOSE_FILE の最後が固定イメージの compose.release.yaml でない')
        return [*files[:-1], str(release)]

    def record(self):
        require(self.state is not None, '--state が要る')
        require(self.snapshot_dir.exists(), f'控えがない: {self.snapshot_dir}（snapshot を先に行う）')
        return verify_snapshot(self.snapshot_dir)


def verify_snapshot(directory):
    """Every file is ours, 600 (directories 700), with nothing extra or missing."""
    require_private(directory, directory=True)
    require_private(directory / 'compose', directory=True)
    require_private(directory / 'before.json')
    record = json.loads((directory / 'before.json').read_text(encoding='utf-8'))
    require(isinstance(record, dict) and record.get('schema_version') == 1, '控えの before.json が読めない')
    names = record.get('compose_files')
    require(
        isinstance(names, list)
        and names
        and all(isinstance(name, str) and re.fullmatch(r'[0-9]{2}-[A-Za-z0-9_.-]+', name) for name in names),
        '控えの Compose ファイルの一覧が不正',
    )
    expected = {'before.json', 'env.before', 'config.py.before', 'compose'}
    require({entry.name for entry in directory.iterdir()} == expected, '控えのファイルが足りないか多い')
    require({entry.name for entry in (directory / 'compose').iterdir()} == set(names), '控えの Compose ファイルが違う')
    for name in ('env.before', 'config.py.before'):
        require_private(directory / name)
    for name in names:
        require_private(directory / 'compose' / name)
    for key in ('project', 'volume', 'backups', 'old_commit'):
        require(isinstance(record.get(key), str) and record[key], '控えの before.json が不正')
    require(
        all(IMAGE_ID.fullmatch(record.get('images', {}).get(name) or '') for name in SERVICES),
        '控えの before.json のイメージが不正',
    )
    return record


def layout(model):
    """The parts of a Compose model that must not move between old and new."""
    services = model.get('services', {})
    require(all(name in services for name in SERVICES), 'shirasu・metrics・backup がそろっていない')
    mounts = {}
    for name in SERVICES:
        for volume in services[name].get('volumes', []):
            mounts[(name, volume['target'])] = (volume['type'], volume['source'])
    volumes = model.get('volumes', {})
    state = {}
    for name in SERVICES:
        mount = mounts.get((name, '/data'))
        require(mount is not None and mount[0] == 'volume', f'{name} の状態の volume（/data）がない')
        state[name] = volumes.get(mount[1], {}).get('name')
    require(len(set(state.values())) == 1 and all(state.values()), '3サービスの状態の volume が同じでない')
    config = mounts.get(('shirasu', '/app/config.py'))
    backups = mounts.get(('backup', '/backups'))
    require(backups is not None and backups[0] == 'bind', 'backups の bind がない')
    return {
        'project': model['name'],
        'volume': state['shirasu'],
        'config': config[1] if config and config[0] == 'bind' else None,
        'backups': backups[1],
        'metrics_backups': mounts.get(('metrics', '/backups'), (None, None))[1],
        'secrets': {name: value.get('file') for name, value in model.get('secrets', {}).items()},
        'images': {name: services[name].get('image') for name in SERVICES},
        'users': {name: services[name].get('user', '') for name in SERVICES},
        'hardened': {
            name: (
                services[name].get('user') == RUNTIME_USER
                and services[name].get('read_only') is True
                and services[name].get('cap_drop') == ['ALL']
            )
            for name in SERVICES
        },
    }


KEPT = ('project', 'volume', 'config', 'backups', 'metrics_backups', 'images', 'users')


def summary(record):
    """The allowlisted view of a snapshot record, shaped like layout()."""
    return {key: record.get(key) for key in KEPT}


def compare(before, after, label):
    for key in ('project', 'volume', 'config', 'backups', 'metrics_backups'):
        require(
            before[key] == after[key],
            f'{label}の {key} が旧版と違う: {before[key]} → {after[key]}'
            '（同じデプロイのディレクトリ・project 名・volume・bind 元で実行する）',
        )


def image_id(reference):
    return run(['docker', 'image', 'inspect', '--format', '{{.Id}}', reference], 'イメージの確認').strip()


def image_user(image):
    return run(['docker', 'image', 'inspect', '--format', '{{.Config.User}}', image], 'イメージの確認').strip()


# -- Real containers ---------------------------------------------------------


def containers(project, volume):
    """Every container of the project; no other container may use the state volume."""
    ids = set(
        run(
            [
                'docker',
                'ps',
                '--all',
                '--no-trunc',
                '--quiet',
                '--filter',
                'label=com.docker.compose.project=' + project,
            ],
            'コンテナの一覧',
        ).split()
    )
    users = set(
        run(
            ['docker', 'ps', '--all', '--no-trunc', '--quiet', '--filter', 'volume=' + volume],
            'volume を使うコンテナの一覧',
        ).split()
    )
    require(all(CONTAINER_ID.fullmatch(value) for value in ids | users), 'コンテナの一覧が読めない')
    others = users - ids
    require(not others, f'project の外のコンテナが状態の volume を使っている（{len(others)} 件）')
    return json.loads(run(['docker', 'inspect', *sorted(ids)], 'コンテナの確認')) if ids else []


def verify_containers(info, images, *, stopped):
    """Real mounts and images, not only the Compose model; optionally all stopped (not paused)."""
    found = {}
    for container in containers(info['project'], info['volume']):
        labels = container['Config'].get('Labels') or {}
        service = labels.get('com.docker.compose.service')
        status = container['State']['Status']
        require(service in SERVICES, f'project に想定していないサービスのコンテナがある: {service}')
        if stopped:
            require(status in STOPPED, f'{service} のコンテナが止まっていない（{status}）')
        require(container['Image'] in images, f'{service} のコンテナのイメージが控えとも新しい版とも違う')
        mounts = {mount['Destination']: mount for mount in container.get('Mounts', [])}
        data = mounts.get('/data', {})
        require(
            data.get('Type') == 'volume' and data.get('Name') == info['volume'],
            f'{service} のコンテナの /data が別の volume',
        )
        if service in ('metrics', 'backup'):
            require(
                mounts.get('/backups', {}).get('Source') == info['backups'],
                f'{service} のコンテナの /backups が別の場所',
            )
        if service == 'shirasu' and info['config'] is not None and '/app/config.py' in mounts:
            require(
                mounts['/app/config.py'].get('Source') == info['config'], 'shirasu のコンテナの config.py が別の場所'
            )
        if labels.get('com.docker.compose.oneoff') != 'True':
            found.setdefault(service, []).append(status)
    return found


def check(deployment, release=None, *, quiet=False):
    record = deployment.record()
    before = summary(record)
    current = layout(deployment.model())
    compare(before, current, '今の設定')
    images = {*before['images'].values(), *current['images'].values()}
    result = {
        'project': before['project'],
        'volume': before['volume'],
        'backups': before['backups'],
        'config': before['config'],
        'old_image': before['images']['shirasu'],
        'current_image': current['images']['shirasu'],
    }
    if release is not None:
        files = deployment.target_files(release)
        target = layout(deployment.model(':'.join(files)))
        compare(before, target, '新しい設定')
        image = target['images']['shirasu']
        require(
            IMAGE_ID.fullmatch(image or '') and len(set(target['images'].values())) == 1,
            '新しい設定が3サービスを1つの固定イメージにしていない',
        )
        require(image_user(image) == RUNTIME_USER, '新しいイメージが 10001:10001 で動かない')
        require(all(target['hardened'].values()), '新しい設定の compose.yaml が非rootの設定でない')
        images.add(image)
        result.update(new_image=image, compose_file=':'.join(files))
    result['containers'] = verify_containers(before, images, stopped=False)
    result['images'] = images
    if not quiet:
        for key, value in result.items():
            if key != 'images':
                print(f'{key}: {value}')
    return result


# -- Steps -------------------------------------------------------------------


def old_file(deployment, commit, name):
    """A COMPOSE_FILE entry, read from the old commit when that commit has it under the deployment directory.

    An entry inside the deployment directory (relative, or absolute such as /root/shirasu/compose.yaml)
    is read from the old commit when the commit has that path, and otherwise copied as it is now.
    Entries outside it (the fixed release files, an override kept elsewhere) are copied as they are now.
    An entry whose path passes through a symbolic link into or out of the directory stops: the link
    could change which file in the repository it names.
    """
    require(not name.endswith('/'), f'COMPOSE_FILE の項目がディレクトリの形: {name}')
    resolved = deployment.path(name).resolve()
    path = Path(os.path.normpath(deployment.path(name)))
    directory = deployment.directory.resolve()
    base = next((root for root in (deployment.directory, directory) if path.is_relative_to(root)), None)
    if base is None:
        require(not resolved.is_relative_to(directory), f'Compose のファイルのパスにシンボリックリンクがある: {name}')
        relative = None
    else:
        relative = path.relative_to(base).as_posix()
        require(resolved == directory / relative, f'Compose のファイルのパスにシンボリックリンクがある: {name}')
    tracked = (
        relative is not None
        and subprocess.run(
            ['git', '-C', str(deployment.directory), 'cat-file', '-e', f'{commit}:{relative}'],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if tracked:
        # The repository's files as the old commit had them, unexpanded.
        return run(
            ['git', '-C', str(deployment.directory), 'show', f'{commit}:{relative}'], '旧版のファイルの読み出し'
        ).encode('utf-8')
    # Read the entry as written, as docker compose would.
    regular_file(deployment.path(name), 'Compose のファイル')
    return deployment.path(name).read_bytes()


def snapshot(deployment, old_commit):
    """Keep the old deployment from its unexpanded files; reuse a complete earlier one."""
    if deployment.snapshot_dir.exists() or deployment.snapshot_dir.is_symlink():
        record = deployment.record()
        require(old_commit is None or record['old_commit'].startswith(old_commit), '控えは別の旧版の commit のもの')
        check(deployment, quiet=True)
        print(f'控えを再利用する: {deployment.snapshot_dir}')
        return
    require(
        old_commit is not None and re.fullmatch(r'[0-9a-f]{7,64}', old_commit),
        '--old-commit に今動いている旧版の commit を指定する',
    )
    commit = run(
        ['git', '-C', str(deployment.directory), 'rev-parse', '--verify', old_commit + '^{commit}'],
        '旧版の commit の確認',
    ).strip()
    files = deployment.compose_files()
    require(is_release(deployment.path(files[-1])), 'COMPOSE_FILE の最後が固定イメージの compose.release.yaml でない')
    temporary = Path(tempfile.mkdtemp(prefix='.snapshot-tmp-', dir=deployment.state))
    try:
        (temporary / 'compose').mkdir(mode=0o700)
        names = []
        for index, name in enumerate(files):
            content = old_file(deployment, commit, name)
            stored = f'{index:02d}-{Path(name).name}'
            write_private(temporary / 'compose' / stored, content)
            names.append(stored)
        for source, stored in (('.env', 'env.before'), ('config.py', 'config.py.before')):
            path = deployment.directory / source
            regular_file(path, source)
            write_private(temporary / stored, path.read_bytes())
        arguments = [argument for name in names for argument in ('-f', str(temporary / 'compose' / name))]
        model = json.loads(
            run(
                [
                    'docker',
                    'compose',
                    '--project-directory',
                    str(deployment.directory),
                    '--env-file',
                    str(temporary / 'env.before'),
                    *arguments,
                    'config',
                    '--format',
                    'json',
                ],
                '旧版の設定の読み込み',
                cwd=deployment.directory,
                environment=deployment.environment(),
            )
        )
        old = layout(model)
        require(
            all(IMAGE_ID.fullmatch(image or '') for image in old['images'].values()),
            '旧版のイメージが固定の image ID でない（旧版の compose.release.yaml を使っていること）',
        )
        require(all(user in ROOT_USERS for user in old['users'].values()), '旧版が root で動く設定でない')
        compare(old, layout(deployment.model()), '今の設定')
        running = verify_containers(old, set(old['images'].values()), stopped=False)
        require(
            all('running' in running.get(name, []) for name in SERVICES),
            '旧版の3サービスが控えの設定のとおりに動いていない（--old-commit を確かめる）',
        )
        record = {'schema_version': 1, 'old_commit': commit, 'compose_files': names, **{key: old[key] for key in KEPT}}
        write_private(temporary / 'before.json', json.dumps(record, indent=2, sort_keys=True) + '\n')
        os.chmod(temporary, 0o700)
        verify_snapshot(temporary)
        os.rename(temporary, deployment.snapshot_dir)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    print(f'控え: {deployment.snapshot_dir}（旧版 {commit[:12]}、project {record["project"]}）')


def file_digest(deployment, file):
    """The backup is root-owned (written by the old root image); hash it there.

    Root needs only DAC_READ_SEARCH to enter the operator's private db/ directory.
    """
    image = deployment.record()['images']['shirasu']
    output = run(
        [
            'docker',
            'run',
            '--rm',
            '--network',
            'none',
            '--read-only',
            '--pull',
            'never',
            '--cap-drop',
            'ALL',
            '--cap-add',
            'DAC_READ_SEARCH',
            '--security-opt',
            'no-new-privileges',
            '--user',
            '0:0',
            '-v',
            f'{file.parent}:/db:ro',
            '--entrypoint',
            'sha256sum',
            image,
            '/db/' + file.name,
        ],
        'バックアップのハッシュ',
    ).split()
    require(output and re.fullmatch(r'[0-9a-f]{64}', output[0]), 'バックアップのハッシュが読めない')
    return output[0]


def backup_record(deployment, info):
    """The verified backup of this volume that own and start rely on."""
    path = deployment.state / 'backup.json'
    require(path.exists() or path.is_symlink(), '移行前のバックアップがない（backup を先に行う）')
    require_private(path)
    record = json.loads(path.read_text(encoding='utf-8'))
    require(isinstance(record, dict) and record.get('volume') == info['volume'], 'バックアップが別の volume のもの')
    file = Path(str(record.get('file', '')))
    require(file.parent == deployment.state / 'db', 'バックアップのファイルがない')
    require_private(file.parent, directory=True)
    require(not file.is_symlink() and file.is_file(), 'バックアップのファイルがない（通常のファイルでない）')
    require(isinstance(record.get('events_verified'), int), 'バックアップの記録が不正')
    require(file_digest(deployment, file) == record.get('sha256'), 'バックアップのファイルが記録と違う')
    return record


def backup(deployment):
    """A verified online backup by the old deployment, kept outside backups/."""
    info = check(deployment, quiet=True)
    directory = deployment.state / 'db'
    if not directory.exists() and not directory.is_symlink():
        directory.mkdir(mode=0o700)
    require_private(directory, directory=True)
    name = 'before-nonroot-' + datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ') + '.sqlite3'
    mount = ['-v', f'{directory}:/out']
    deployment.old(
        'run',
        '--rm',
        '--no-deps',
        '-T',
        *mount,
        'shirasu',
        'python',
        '-m',
        'shirasu',
        '--backup',
        '/out/' + name,
        label='バックアップの作成',
    )
    result = json.loads(
        deployment.old(
            'run',
            '--rm',
            '--no-deps',
            '-T',
            *mount,
            'shirasu',
            'python',
            '-m',
            'shirasu',
            '--verify-backup',
            '/out/' + name,
            '--format',
            'json',
            label='バックアップの検証',
        )
    )
    events = result.get('events_verified') if isinstance(result, dict) else None
    require(isinstance(events, int), 'バックアップの検証結果が読めない')
    record = {
        'volume': info['volume'],
        'file': str(directory / name),
        'events_verified': events,
        'sha256': file_digest(deployment, directory / name),
    }
    temporary = deployment.state / '.backup-tmp.json'
    write_private(temporary, json.dumps(record, indent=2) + '\n')
    os.replace(temporary, deployment.state / 'backup.json')
    print(f'バックアップ: {record["file"]}（検証済みのイベント {events} 件）')


def stop(deployment):
    info = check(deployment, quiet=True)
    deployment.old('stop', *SERVICES, label='旧版の停止', timeout=300)
    verify_containers(summary(deployment.record()), info['images'], stopped=True)
    print('停止: ' + ' '.join(SERVICES))


OWNERSHIP = """set -eu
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
"""
# Run as 10001: every path it writes is its own, and it reads the settings and the DB.
VERIFY = """set -eu
others=$(find /data /backups /manual ! -user 10001 -print)
if [ -n "$others" ]; then echo '10001 の所有でないファイルがある' >&2; exit 3; fi
for d in /data /backups /manual; do touch "$d/.nonroot-check"; rm "$d/.nonroot-check"; done
for f in /host/files/*; do if [ -e "$f" ]; then cat "$f" > /dev/null; fi; done
if [ -e /data/shirasu.sqlite3 ]; then
  python -c "import sqlite3; c = sqlite3.connect('file:/data/shirasu.sqlite3?mode=ro', uri=True); \\
c.execute('SELECT COUNT(*) FROM events').fetchone(); c.close()"
fi
"""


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
        require(
            name in SECRET_NAMES and Path(source) == deployment.directory / 'secrets' / name,
            f'想定していない secret: {name}',
        )
    return files


def file_mounts(files, suffix=''):
    return [argument for name, path in files.items() for argument in ('-v', f'{path}:/host/files/{name}{suffix}')]


def fresh_info(deployment):
    """A new installation: no snapshot; the built image of the current settings."""
    current = layout(deployment.model())
    image = current['images']['shirasu'] or current['project'] + '-shirasu'
    identifier = image_id(image)
    return {**{key: current[key] for key in KEPT}, 'current_image': image, 'images': {image, identifier}}


def operator():
    """The invoking user as containers see it: rootless Docker maps it to root."""
    rootless = 'rootless' in run(['docker', 'info', '--format', '{{json .SecurityOptions}}'], 'Docker の確認')
    return '0:0' if rootless else f'{os.getuid()}:{os.getgid()}'


def own(deployment, fresh=False):
    """Give the stopped deployment's volume and backups to 10001 (one-shot root)."""
    if fresh:
        info = fresh_info(deployment)
        present = (
            subprocess.run(['docker', 'volume', 'inspect', info['volume']], capture_output=True, check=False).returncode
            == 0
        )
        if present:
            listing = run(
                [
                    'docker',
                    'run',
                    '--rm',
                    '--network',
                    'none',
                    '--read-only',
                    '--pull',
                    'never',
                    '--cap-drop',
                    'ALL',
                    '--cap-add',
                    'DAC_READ_SEARCH',
                    '--security-opt',
                    'no-new-privileges',
                    '--user',
                    '0:0',
                    '-v',
                    f'{info["volume"]}:/data:ro',
                    '--entrypoint',
                    'ls',
                    info['current_image'],
                    '-A',
                    '/data',
                ],
                'volume の確認',
            )
            require(not listing.strip(), '状態の volume にデータがある（新しい設置ではない。移行の手順を使う）')
    else:
        info = check(deployment, quiet=True)
        backup_record(deployment, info)
        run(['docker', 'volume', 'inspect', info['volume']], 'volume の確認')
    auto = Path(info['backups'])
    parent = auto.parent
    require(auto.name == 'auto' and parent == deployment.directory / 'backups', 'backups/auto の bind 元が想定と違う')
    require(not parent.is_symlink() and (parent.is_dir() or not parent.exists()), 'backups/ がディレクトリでない')
    for path in (auto, parent / 'manual'):
        require(not path.is_symlink() and (path.is_dir() or not path.exists()), f'ディレクトリでない: {path}')
    parent.mkdir(exist_ok=True)
    files = setting_files(deployment, info)
    # Right before the change: nothing runs or is paused on this volume; real mounts as expected.
    verify_containers(info, info['images'], stopped=True)
    image = info['current_image']
    run(
        [
            'docker',
            'run',
            '--rm',
            '--network',
            'none',
            '--read-only',
            '--pull',
            'never',
            '--security-opt',
            'no-new-privileges',
            '--cap-drop',
            'ALL',
            '--entrypoint',
            'sh',
            '--user',
            '0:0',
            '--cap-add',
            'CHOWN',
            '--cap-add',
            'FOWNER',
            '--cap-add',
            'DAC_OVERRIDE',
            '-e',
            'OPERATOR=' + operator(),
            '-v',
            f'{info["volume"]}:/data',
            '-v',
            f'{parent}:/host/backups',
            *file_mounts(files),
            image,
            '-c',
            OWNERSHIP,
        ],
        '所有者の変更',
    )
    run(
        [
            'docker',
            'run',
            '--rm',
            '--network',
            'none',
            '--read-only',
            '--pull',
            'never',
            '--cap-drop',
            'ALL',
            '--security-opt',
            'no-new-privileges',
            '--user',
            RUNTIME_USER,
            '--entrypoint',
            'sh',
            '-v',
            f'{info["volume"]}:/data',
            '-v',
            f'{auto}:/backups',
            '-v',
            f'{parent / "manual"}:/manual',
            *file_mounts(files, ':ro'),
            image,
            '-c',
            VERIFY,
        ],
        '10001 での確認',
    )
    print(f'所有者を 10001 にした: volume {info["volume"]}、{auto}、{parent / "manual"}')
    print('グループ 10001・640: ' + ', '.join(files))


def secrets(deployment, fresh=False):
    """Only the two secret files: group 10001, 640. The receiver may keep running."""
    info = fresh_info(deployment) if fresh else check(deployment, quiet=True)
    files = {name: path for name, path in setting_files(deployment, info).items() if name in SECRET_NAMES}
    require(files, 'secrets/ にファイルがない')
    base = [
        'docker',
        'run',
        '--rm',
        '--network',
        'none',
        '--read-only',
        '--pull',
        'never',
        '--cap-drop',
        'ALL',
        '--security-opt',
        'no-new-privileges',
        '--entrypoint',
        'sh',
    ]
    run(
        [
            *base,
            '--user',
            '0:0',
            '--cap-add',
            'CHOWN',
            '--cap-add',
            'FOWNER',
            '--cap-add',
            'DAC_OVERRIDE',
            *file_mounts(files),
            info['current_image'],
            '-c',
            'set -eu; for f in /host/files/*; do chgrp 10001 "$f"; chmod 640 "$f"; done',
        ],
        '秘密のファイルのグループの変更',
    )
    run(
        [
            *base,
            '--user',
            RUNTIME_USER,
            *file_mounts(files, ':ro'),
            info['current_image'],
            '-c',
            'set -eu; for f in /host/files/*; do cat "$f" > /dev/null; done',
        ],
        '10001 での確認',
    )
    print('グループ 10001・640: ' + ', '.join(files))


def replace_file(path, data, mode):
    """Atomically publish new content at path (a new inode) from a private temporary file."""
    regular_file(path, '置き換える先')
    temporary = path.with_name('.' + path.name + '.nonroot-tmp')
    if temporary.exists() or temporary.is_symlink():
        # Our own unpublished file from an interrupted run: it never replaced anything.
        regular_file(temporary, '一時ファイル')
        require(temporary.lstat().st_uid == os.getuid(), f'一時ファイルの所有者が自分でない: {temporary}')
        temporary.unlink()
    write_private(temporary, data, mode)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def write_env_compose_file(deployment, value):
    path = deployment.directory / '.env'
    lines = deployment.env_lines()
    updated = [('COMPOSE_FILE=' + value) if line.startswith('COMPOSE_FILE=') else line for line in lines]
    if updated == lines:
        return False
    replace_file(path, '\n'.join(updated) + '\n', path.stat().st_mode & 0o777)
    return True


def status_events(output):
    status = json.loads(output)
    require(isinstance(status, dict) and isinstance(status.get('counts'), dict), '--status の結果が読めない')
    return sum(value for value in status['counts'].values() if isinstance(value, int))


def verify_running(compose, user, minimum):
    """Healthy containers, the expected user, a readable DB and real metrics."""
    for service in SERVICES:
        container = compose('ps', '--quiet', service, label='コンテナの確認').strip()
        require(re.fullmatch(r'[0-9a-f]{12,64}', container), f'{service} のコンテナがない')
        state = json.loads(run(['docker', 'inspect', container], 'コンテナの確認'))[0]
        require(state['State'].get('Health', {}).get('Status') == 'healthy', f'{service} が healthy でない')
        actual = state['Config'].get('User', '')
        require(
            actual == user if user == RUNTIME_USER else actual in ROOT_USERS,
            f'{service} のユーザーが {user or "root"} でない',
        )
        ids = tuple(compose('exec', '-T', service, 'id', flag, label='ユーザーの確認').strip() for flag in ('-u', '-g'))
        expected = (str(RUNTIME_UID), str(RUNTIME_GID)) if user == RUNTIME_USER else ('0', '0')
        require(ids == expected, f'{service} が {":".join(expected)} で動いていない')
    events = status_events(
        compose(
            'exec', '-T', 'shirasu', 'python', '-m', 'shirasu', '--status', '--format', 'json', label='状態の読み取り'
        )
    )
    require(events >= minimum, f'イベントが移行前のバックアップより少ない（{events} 件 < {minimum} 件）')
    with urllib.request.urlopen('http://127.0.0.1:9016/metrics', timeout=10) as response:
        metrics = response.read().decode()
    for line in ('shirasu_state_readable 1', 'shirasu_backup_state_readable 1'):
        require(line in metrics.splitlines(), f'メトリクスに {line} がない')
    print(
        f'healthy: {" ".join(SERVICES)}（{user or "root"}）、イベント {events} 件、'
        'メトリクスで状態とバックアップが読める'
    )


def start(deployment, release):
    info = check(deployment, release, quiet=True)
    minimum = backup_record(deployment, info)['events_verified']
    if write_env_compose_file(deployment, info['compose_file']):
        print('.env の COMPOSE_FILE を新しい版にした')
    deployment.compose('config', '--quiet', label='設定の確認')
    deployment.compose(
        'up',
        '-d',
        '--no-build',
        '--pull',
        'never',
        '--force-recreate',
        '--wait',
        '--wait-timeout',
        str(WAIT_SECONDS),
        *SERVICES,
        label='新しい版の起動',
        timeout=WAIT_SECONDS + 120,
    )
    verify_running(deployment.compose, RUNTIME_USER, minimum)


def rollback(deployment):
    """Stop, restore .env and config.py, then start the old deployment (old image, root)."""
    record = deployment.record()
    old = summary(record)
    require(all(user in ROOT_USERS for user in record['users'].values()), '控えの旧版が root の設定でない')
    for image in set(record['images'].values()):
        require(image_id(image) == image, '旧版のイメージがない')
    env, config = deployment.directory / '.env', deployment.directory / 'config.py'
    for path in (env, config):
        regular_file(path, '戻す先')
    # Before stopping anything: the rebuilt old model, the current model and the
    # real containers must all be the snapshot's project, volume and binds, and
    # the rebuilt old model its images and users (local overrides or interpolation
    # may have changed it).
    rebuilt = layout(deployment.old_model())
    compare(old, rebuilt, '組み立てた旧版の設定')
    require(rebuilt['images'] == record['images'], '組み立てた旧版の設定のイメージが控えと違う')
    require(rebuilt['users'] == record['users'], '組み立てた旧版の設定のユーザーが控えと違う')
    current = layout(deployment.model())
    compare(old, current, '今の設定')
    images = {*record['images'].values(), *current['images'].values()}
    verify_containers(old, images, stopped=False)
    minimum = 0
    if (deployment.state / 'backup.json').exists():
        minimum = backup_record(deployment, old)['events_verified']
    # 1. Stop whatever runs now (the new version, or a half-started old one).
    deployment.compose('stop', *SERVICES, label='停止', timeout=300)
    deployment.old('stop', *SERVICES, label='旧版の停止', timeout=300)
    verify_containers(old, images, stopped=True)
    print('停止: ' + ' '.join(SERVICES))
    # 2. Restore the settings, each atomically; a repeated run finds them already restored.
    for path, stored, mode in ((env, 'env.before', 0o600), (config, 'config.py.before', 0o640)):
        data = (deployment.snapshot_dir / stored).read_bytes()
        if path.read_bytes() != data:
            replace_file(path, data, mode)
        require(path.read_bytes() == data, f'{path.name} を戻せなかった')
    print('.env と config.py を控えに戻した')
    # 3. Start the old deployment as it ran.
    deployment.old(
        'up',
        '-d',
        '--no-build',
        '--pull',
        'never',
        '--force-recreate',
        '--wait',
        '--wait-timeout',
        str(WAIT_SECONDS),
        *SERVICES,
        label='旧版の起動',
        timeout=WAIT_SECONDS + 120,
    )
    verify_running(deployment.old, 'root', minimum)


STEPS = ('snapshot', 'check', 'backup', 'stop', 'own', 'start', 'secrets', 'rollback')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('step', choices=STEPS)
    parser.add_argument('--state', type=Path, help='控えのディレクトリ（backups/ の外、700）')
    parser.add_argument('--old-commit', help='snapshot: 今動いている旧版の source commit')
    parser.add_argument('--release', type=Path, help='新しい版の compose.release.yaml（check・start）')
    parser.add_argument('--fresh', action='store_true', help='own・secrets: 新しく設置するとき（控えなし）')
    args = parser.parse_args(argv)
    global LOG
    LOG = None
    try:
        require(args.fresh == (args.state is None), '--state か --fresh のどちらか一方を指定する')
        require(not args.fresh or args.step in ('own', 'secrets'), '--fresh は own・secrets だけ')
        require(args.step in ('check', 'start') or args.release is None, '--release は check・start だけ')
        require(args.step == 'snapshot' or args.old_commit is None, '--old-commit は snapshot だけ')
        deployment = Deployment(Path.cwd(), args.state, create=args.step == 'snapshot')
        if args.step == 'snapshot':
            snapshot(deployment, args.old_commit)
        elif args.step in ('own', 'secrets'):
            (own if args.step == 'own' else secrets)(deployment, fresh=args.fresh)
        elif args.step == 'start':
            require(args.release is not None, 'start には --release が要る')
            start(deployment, args.release)
        elif args.step == 'check':
            check(deployment, args.release)
        else:
            {'backup': backup, 'stop': stop, 'rollback': rollback}[args.step](deployment)
    except Stop as error:
        print('中止: ' + str(error), file=sys.stderr)
        return 1
    except Exception as error:
        # Never the message itself: it may quote a file or a setting.
        log(f'{type(error).__name__}: {error}')
        print('中止: 予期しないエラー（' + type(error).__name__ + '。詳細は控えの tool.log）', file=sys.stderr)
        return 1
    print('ok')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
