"""The non-root migration tool refuses to act on a deployment that moved."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.ops import nonroot_migration as migration


OLD = 'sha256:' + '1' * 64
NEW = 'sha256:' + '2' * 64
SECRET = 'nsec1' + 'q' * 58


def model(
    project='deploy',
    volume='deploy_shirasu-state',
    backups='/srv/deploy/backups/auto',
    config='/srv/deploy/config.py',
    image=OLD,
    hardened=False,
):
    extra = {'user': '10001:10001', 'read_only': True, 'cap_drop': ['ALL']} if hardened else {}
    services = {
        'shirasu': {
            'image': image,
            **extra,
            'volumes': [
                {'type': 'bind', 'source': config, 'target': '/app/config.py'},
                {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'},
            ],
        },
        'metrics': {
            'image': image,
            **extra,
            'volumes': [
                {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'},
                {'type': 'bind', 'source': backups, 'target': '/backups'},
            ],
        },
        'backup': {
            'image': image,
            **extra,
            'volumes': [
                {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'},
                {'type': 'bind', 'source': backups, 'target': '/backups'},
            ],
        },
    }
    return {'name': project, 'services': services, 'volumes': {'shirasu-state': {'name': volume}}}


def container(
    service,
    *,
    status='running',
    image=OLD,
    volume='deploy_shirasu-state',
    backups='/srv/deploy/backups/auto',
    oneoff=False,
):
    mounts = [{'Destination': '/data', 'Type': 'volume', 'Name': volume}]
    if service != 'shirasu':
        mounts.append({'Destination': '/backups', 'Type': 'bind', 'Source': backups})
    labels = {'com.docker.compose.service': service}
    if oneoff:
        labels['com.docker.compose.oneoff'] = 'True'
    return {'Config': {'Labels': labels}, 'State': {'Status': status}, 'Image': image, 'Mounts': mounts}


INFO = {
    'project': 'deploy',
    'volume': 'deploy_shirasu-state',
    'backups': '/srv/deploy/backups/auto',
    'config': '/srv/deploy/config.py',
}


class LayoutTests(unittest.TestCase):
    def test_same_deployment_passes(self):
        migration.compare(migration.layout(model()), migration.layout(model(image=NEW, hardened=True)), 'x')

    def test_moved_project_volume_or_binds_stop(self):
        before = migration.layout(model())
        for changed in (
            {'project': 'other'},
            {'volume': 'other_shirasu-state'},
            {'backups': '/other/backups/auto'},
            {'config': '/other/config.py'},
        ):
            with self.subTest(changed=changed), self.assertRaises(migration.Stop):
                migration.compare(before, migration.layout(model(**changed)), 'x')

    def test_every_service_must_use_the_same_state_volume(self):
        broken = model()
        broken['services']['metrics']['volumes'][0]['source'] = 'other'
        broken['volumes']['other'] = {'name': 'deploy_other'}
        with self.assertRaisesRegex(migration.Stop, '同じでない'):
            migration.layout(broken)
        broken = model()
        del broken['services']['backup']
        with self.assertRaises(migration.Stop):
            migration.layout(broken)


class ContainerTests(unittest.TestCase):
    def verify(self, found, *, stopped=False):
        with patch.object(migration, 'containers', return_value=found):
            return migration.verify_containers(INFO, {OLD, NEW}, stopped=stopped)

    def test_real_mounts_images_and_states_are_checked(self):
        self.assertEqual(
            self.verify([container(name) for name in migration.SERVICES]),
            {name: ['running'] for name in migration.SERVICES},
        )
        for broken in (
            container('metrics', volume='other'),
            container('backup', backups='/elsewhere'),
            container('shirasu', image='sha256:' + '3' * 64),
        ):
            with self.subTest(broken=broken), self.assertRaises(migration.Stop):
                self.verify([broken])

    def test_stopped_means_not_running_paused_or_restarting(self):
        self.verify([container(name, status='exited') for name in migration.SERVICES], stopped=True)
        for status in ('running', 'paused', 'restarting'):
            with self.subTest(status=status), self.assertRaises(migration.Stop):
                self.verify([container('backup', status=status)], stopped=True)
        with self.assertRaises(migration.Stop):
            self.verify([container('shirasu', status='running', oneoff=True)], stopped=True)

    def test_other_containers_on_the_volume_stop(self):
        ids = ['a' * 64]
        users = ['a' * 64, 'b' * 64]
        with (
            patch.object(migration, 'run', side_effect=['\n'.join(ids), '\n'.join(users)]),
            self.assertRaisesRegex(migration.Stop, 'project の外'),
        ):
            migration.containers('deploy', 'deploy_shirasu-state')


class OutputTests(unittest.TestCase):
    def test_failures_never_print_command_output(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(migration, 'LOG', Path(directory) / 'tool.log'):
            with self.assertRaises(migration.Stop) as raised:
                migration.run(['sh', '-c', f'echo "SHIRASU_NOSTR_SECRET_KEY={SECRET}" >&2; exit 3'], '設定の読み込み')
            self.assertNotIn(SECRET, str(raised.exception))
            self.assertIn('設定の読み込み', str(raised.exception))
            log = Path(directory) / 'tool.log'
            self.assertIn(SECRET, log.read_text())
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_unexpected_errors_print_only_their_type(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'compose.yaml').write_text('services: {}\n')
            cwd = os.getcwd()
            os.chdir(directory)
            self.addCleanup(os.chdir, cwd)
            with (
                patch.object(migration, 'fresh_info', side_effect=ValueError(SECRET)),
                patch('sys.stderr') as stderr,
                patch('sys.stdout'),
            ):
                self.assertEqual(migration.main(['own', '--fresh']), 1)
            written = ''.join(call.args[0] for call in stderr.write.call_args_list)
            self.assertNotIn(SECRET, written)
            self.assertIn('ValueError', written)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='nonroot-migration-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.deploy = self.root / 'deploy'
        self.deploy.mkdir()
        (self.deploy / 'compose.yaml').write_text('services: {}\n')
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        self.snapshot = self.state / 'snapshot'
        (self.snapshot / 'compose').mkdir(parents=True, mode=0o700)
        self.snapshot.chmod(0o700)
        layout = migration.layout(model())
        record = {
            'schema_version': 1,
            'old_commit': 'c' * 40,
            'compose_files': ['00-compose.yaml'],
            **{key: layout[key] for key in migration.KEPT},
        }
        for path, text in (
            (self.snapshot / 'before.json', json.dumps(record)),
            (self.snapshot / 'env.before', 'COMPOSE_FILE=x\n'),
            (self.snapshot / 'config.py.before', ''),
            (self.snapshot / 'compose/00-compose.yaml', 'services: {}\n'),
        ):
            migration.write_private(path, text)
        old, new = self.deploy / 'old.yaml', self.root / 'new.yaml'
        for path in (old, new):
            path.write_text('x-shirasu-release:\n  bundle-manifest-sha256: "x"\n')
        self.new = new
        env = self.deploy / '.env'
        env.write_text(f'A=1\nCOMPOSE_FILE=compose.yaml:compose.override.yaml:{old}\nB=2\n')
        env.chmod(0o600)

    def deployment(self):
        return migration.Deployment(self.deploy, self.state)

    def test_snapshot_must_be_private_complete_and_allowlisted(self):
        self.assertEqual(self.deployment().record()['project'], 'deploy')
        for change in (
            lambda: (self.snapshot / 'env.before').chmod(0o644),
            lambda: (self.snapshot / 'extra').write_text(''),
            lambda: (self.snapshot / 'compose/00-compose.yaml').unlink(),
            lambda: self.snapshot.chmod(0o755),
        ):
            with self.subTest(change=change):
                change()
                with self.assertRaises(migration.Stop):
                    self.deployment().record()
                self.setUp()

    def test_state_must_be_private_outside_backups_without_leftovers(self):
        self.state.chmod(0o755)
        with self.assertRaisesRegex(migration.Stop, '権限'):
            self.deployment()
        self.state.chmod(0o700)
        (self.state / '.snapshot-tmp-x').mkdir()
        with self.assertRaisesRegex(migration.Stop, '途中'):
            self.deployment()
        inside = self.deploy / 'backups/state'
        inside.mkdir(parents=True, mode=0o700)
        with self.assertRaisesRegex(migration.Stop, 'backups/'):
            migration.Deployment(self.deploy, inside)

    def test_only_the_fixed_release_file_is_replaced_and_mode_kept(self):
        deployment = self.deployment()
        files = deployment.target_files(self.new)
        self.assertEqual(files, ['compose.yaml', 'compose.override.yaml', str(self.new)])
        self.assertTrue(migration.write_env_compose_file(deployment, ':'.join(files)))
        env = self.deploy / '.env'
        self.assertEqual(env.read_text(), f'A=1\nCOMPOSE_FILE={":".join(files)}\nB=2\n')
        self.assertEqual(env.stat().st_mode & 0o777, 0o600)
        self.assertFalse(migration.write_env_compose_file(deployment, ':'.join(files)))

    def test_interrupted_replacement_is_recovered_on_the_next_run(self):
        config = self.deploy / 'config.py'
        config.write_text('old\n')
        (self.deploy / '.config.py.nonroot-tmp').write_text('half written')
        migration.replace_file(config, b'restored\n', 0o640)
        self.assertEqual(config.read_text(), 'restored\n')
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertFalse((self.deploy / '.config.py.nonroot-tmp').exists())
        link = self.deploy / 'link.py'
        link.symlink_to(config)
        with self.assertRaises(migration.Stop):
            migration.replace_file(link, b'x', 0o600)

    def test_snapshot_reads_repository_files_from_the_old_commit(self):
        # The old commit tracks only compose.yaml; git is faked (the test images have none).
        commit = 'c' * 40
        tracked = {f'{commit}:compose.yaml': 'services: {}\n'}

        def cat_file(arguments, **_):
            return subprocess.CompletedProcess(arguments, 0 if arguments[-1] in tracked else 128)

        def show(arguments, label, **_):
            self.assertEqual([arguments[0], arguments[1], arguments[3]], ['git', '-C', 'show'])
            return tracked[arguments[-1]]

        (self.deploy / 'compose.yaml').write_text('services: {new: {}}\n')
        (self.deploy / 'compose.override.yaml').write_text('override\n')
        outside = self.root / 'outside.yaml'
        outside.write_text('outside\n')
        deployment = self.deployment()
        with patch.object(migration.subprocess, 'run', cat_file), patch.object(migration, 'run', show):
            for name, expected in (
                ('compose.yaml', b'services: {}\n'),
                (str(self.deploy / 'compose.yaml'), b'services: {}\n'),
                (str(self.deploy / 'sub/../compose.yaml'), b'services: {}\n'),
                ('compose.override.yaml', b'override\n'),
                (str(self.deploy / 'compose.override.yaml'), b'override\n'),
                (str(outside), b'outside\n'),
            ):
                with self.subTest(name=name):
                    self.assertEqual(migration.old_file(deployment, commit, name), expected)
            with self.assertRaises(migration.Stop):
                migration.old_file(deployment, commit, str(self.root / 'missing.yaml'))
            # A directory with the same prefix is outside: copied as it is now.
            other = self.root / 'deploy-other'
            other.mkdir()
            (other / 'compose.yaml').write_text('other\n')
            self.assertEqual(migration.old_file(deployment, commit, str(other / 'compose.yaml')), b'other\n')
            # The deployment directory itself may be named through a link.
            alias = self.root / 'alias'
            alias.symlink_to(self.deploy)
            via_alias = migration.Deployment(alias, self.state)
            for name in ('compose.yaml', str(alias / 'compose.yaml'), str(self.deploy / 'compose.yaml')):
                with self.subTest(alias=name):
                    self.assertEqual(migration.old_file(via_alias, commit, name), b'services: {}\n')
            # Any link that could change which repository file an entry names stops.
            (self.deploy / 'inward.yaml').symlink_to(self.deploy / 'compose.yaml')
            (self.deploy / 'outward.yaml').symlink_to(outside)
            (self.root / 'into.yaml').symlink_to(self.deploy / 'compose.yaml')
            (self.deploy / 'sub').symlink_to(self.root / 'deploy-other')
            for name in (
                'inward.yaml',
                str(self.deploy / 'inward.yaml'),
                'outward.yaml',
                str(self.root / 'into.yaml'),
                'sub/../compose.yaml',
                'sub/compose.yaml',
                str(self.root / 'alias/../deploy/inward.yaml'),
                'compose.yaml/',
                str(self.deploy / 'compose.yaml') + '/',
            ):
                with self.subTest(stops=name), self.assertRaises(migration.Stop):
                    migration.old_file(deployment, commit, name)

    def test_compose_file_must_end_with_a_release_override(self):
        (self.deploy / '.env').write_text('COMPOSE_FILE=compose.yaml\n')
        with self.assertRaisesRegex(migration.Stop, 'compose.release.yaml'):
            self.deployment().target_files(self.new)
        (self.deploy / '.env').write_text('COMPOSE_FILE=a\nCOMPOSE_FILE=b\n')
        with self.assertRaises(migration.Stop):
            self.deployment().compose_files()

    def test_destructive_steps_require_the_recorded_backup(self):
        deployment = self.deployment()
        with self.assertRaisesRegex(migration.Stop, 'バックアップがない'):
            migration.backup_record(deployment, INFO)
        db = self.state / 'db'
        db.mkdir(mode=0o700)
        (db / 'b.sqlite3').write_text('x')
        record = {'volume': 'other', 'file': str(db / 'b.sqlite3'), 'events_verified': 3, 'sha256': 'f' * 64}
        migration.write_private(self.state / 'backup.json', json.dumps(record))
        with self.assertRaisesRegex(migration.Stop, '別の volume'):
            migration.backup_record(deployment, INFO)
        (self.state / 'backup.json').unlink()
        migration.write_private(self.state / 'backup.json', json.dumps(record | {'volume': INFO['volume']}))
        with (
            patch.object(migration, 'file_digest', return_value='0' * 64),
            self.assertRaisesRegex(migration.Stop, '記録と違う'),
        ):
            migration.backup_record(deployment, INFO)
        with patch.object(migration, 'file_digest', return_value='f' * 64):
            self.assertEqual(migration.backup_record(deployment, INFO)['events_verified'], 3)

    def test_check_stops_when_the_current_settings_moved(self):
        deployment = self.deployment()
        with (
            patch.object(deployment, 'model', return_value=model(project='elsewhere')),
            self.assertRaisesRegex(migration.Stop, 'project'),
        ):
            migration.check(deployment, quiet=True)

    def test_rollback_stops_nothing_when_settings_or_containers_drifted(self):
        deployment = self.deployment()
        (self.deploy / 'config.py').write_text('')
        good = [container(name) for name in migration.SERVICES]
        cases = {
            'current project': (model(), model(project='elsewhere'), good),
            'current volume': (model(), model(volume='other_shirasu-state'), good),
            'old image': (model(image=NEW), model(), good),
            'old user': (model(hardened=True), model(), good),
            'old bind': (model(backups='/other/backups/auto'), model(), good),
            'real mount': (
                model(),
                model(image=NEW, hardened=True),
                [*good[:2], container('backup', backups='/other/backups/auto')],
            ),
            'real image': (model(), model(), [*good[:2], container('backup', image='sha256:' + '3' * 64)]),
        }
        for name, (old_model, current_model, found) in cases.items():
            with (
                self.subTest(name),
                patch.object(migration, 'image_id', side_effect=lambda image: image),
                patch.object(deployment, 'old_model', return_value=old_model),
                patch.object(deployment, 'model', return_value=current_model),
                patch.object(migration, 'containers', return_value=found),
                patch.object(deployment, 'compose') as compose,
                patch.object(deployment, 'old') as old,
            ):
                with self.assertRaises(migration.Stop):
                    migration.rollback(deployment)
                compose.assert_not_called()
                old.assert_not_called()
        # When all three agree, it does reach the stop (then the mocked containers still run).
        with (
            patch.object(migration, 'image_id', side_effect=lambda image: image),
            patch.object(deployment, 'old_model', return_value=model()),
            patch.object(deployment, 'model', return_value=model(image=NEW, hardened=True)),
            patch.object(migration, 'containers', return_value=good),
            patch.object(deployment, 'compose') as compose,
            patch.object(deployment, 'old'),
            self.assertRaisesRegex(migration.Stop, '止まっていない'),
        ):
            migration.rollback(deployment)
        compose.assert_called_once()

    def test_main_requires_one_mode(self):
        cwd = os.getcwd()
        os.chdir(self.deploy)
        self.addCleanup(os.chdir, cwd)
        with patch('sys.stderr') as stderr:
            self.assertEqual(migration.main(['own']), 1)
            self.assertEqual(migration.main(['start', '--state', str(self.state)]), 1)
            self.assertEqual(migration.main(['stop', '--fresh']), 1)
            self.assertEqual(migration.main(['own', '--state', str(self.state), '--old-commit', 'abc1234']), 1)
        written = ''.join(call.args[0] for call in stderr.write.call_args_list)
        self.assertEqual(written.count('中止: '), 4)

    def test_status_events_counts_all_states(self):
        self.assertEqual(migration.status_events(json.dumps({'counts': {'sent': 3, 'pending': 1}})), 4)
        with self.assertRaises(migration.Stop):
            migration.status_events('{}')


if __name__ == '__main__':
    unittest.main()
