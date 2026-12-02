"""The non-root migration tool refuses to act on a deployment that moved."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.ops import nonroot_migration as migration


OLD = 'sha256:' + '1' * 64
NEW = 'sha256:' + '2' * 64


def model(project='deploy', volume='deploy_shirasu-state', backups='/srv/deploy/backups/auto',
          config='/srv/deploy/config.py', image=OLD, hardened=False):
    extra = {'user': '10001:10001', 'read_only': True, 'cap_drop': ['ALL']} if hardened else {}
    services = {
        'shirasu': {'image': image, **extra, 'volumes': [
            {'type': 'bind', 'source': config, 'target': '/app/config.py'},
            {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'}]},
        'metrics': {'image': image, **extra, 'volumes': [
            {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'},
            {'type': 'bind', 'source': backups, 'target': '/backups'}]},
        'backup': {'image': image, **extra, 'volumes': [
            {'type': 'volume', 'source': 'shirasu-state', 'target': '/data'},
            {'type': 'bind', 'source': backups, 'target': '/backups'}]},
    }
    return {'name': project, 'services': services, 'volumes': {'shirasu-state': {'name': volume}}}


class LayoutTests(unittest.TestCase):
    def test_same_deployment_passes(self):
        migration.compare(migration.layout(model()), migration.layout(model(image=NEW, hardened=True)), 'x')

    def test_moved_project_volume_or_binds_stop(self):
        before = migration.layout(model())
        for changed in ({'project': 'other'}, {'volume': 'other_shirasu-state'},
                        {'backups': '/other/backups/auto'}, {'config': '/other/config.py'}):
            with self.subTest(changed=changed), self.assertRaises(migration.Stop):
                migration.compare(before, migration.layout(model(**changed)), 'x')

    def test_missing_state_volume_or_service_stops(self):
        broken = model()
        broken['services']['shirasu']['volumes'].pop()
        with self.assertRaises(migration.Stop):
            migration.layout(broken)
        broken = model()
        del broken['services']['backup']
        with self.assertRaises(migration.Stop):
            migration.layout(broken)

    def test_hardening_is_reported_per_service(self):
        self.assertEqual(set(migration.layout(model(hardened=True))['hardened'].values()), {True})
        self.assertEqual(set(migration.layout(model())['hardened'].values()), {False})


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
        (self.state / 'before.json').write_text(json.dumps(model()))
        old, new = self.deploy / 'old.yaml', self.root / 'new.yaml'
        for path in (old, new):
            path.write_text('x-shirasu-release:\n  bundle-manifest-sha256: "x"\n')
        self.new = new
        env = self.deploy / '.env'
        env.write_text(f'A=1\nCOMPOSE_FILE=compose.yaml:compose.override.yaml:{old}\nB=2\n')
        env.chmod(0o600)

    def deployment(self):
        return migration.Deployment(self.deploy, self.state)

    def test_state_must_be_private_outside_backups_and_hold_the_snapshot(self):
        self.state.chmod(0o755)
        with self.assertRaisesRegex(migration.Stop, '700'):
            self.deployment()
        self.state.chmod(0o700)
        inside = self.deploy / 'backups/state'
        inside.mkdir(parents=True, mode=0o700)
        (inside / 'before.json').write_text('{}')
        with self.assertRaisesRegex(migration.Stop, 'backups/'):
            migration.Deployment(self.deploy, inside)
        (self.state / 'before.json').unlink()
        with self.assertRaises(migration.Stop):
            self.deployment()

    def test_only_the_fixed_release_file_is_replaced_and_mode_kept(self):
        deployment = self.deployment()
        files = deployment.target_files(self.new)
        self.assertEqual(files, ['compose.yaml', 'compose.override.yaml', str(self.new)])
        self.assertTrue(migration.write_env_compose_file(deployment, ':'.join(files)))
        env = self.deploy / '.env'
        self.assertEqual(env.read_text(), f'A=1\nCOMPOSE_FILE={":".join(files)}\nB=2\n')
        self.assertEqual(env.stat().st_mode & 0o777, 0o600)
        self.assertFalse(migration.write_env_compose_file(deployment, ':'.join(files)))

    def test_compose_file_must_end_with_a_release_override(self):
        (self.deploy / '.env').write_text('COMPOSE_FILE=compose.yaml\n')
        with self.assertRaisesRegex(migration.Stop, 'compose.release.yaml'):
            self.deployment().target_files(self.new)
        (self.deploy / '.env').write_text('COMPOSE_FILE=a\nCOMPOSE_FILE=b\n')
        with self.assertRaises(migration.Stop):
            self.deployment().compose_files()

    def test_snapshot_must_pin_the_old_image(self):
        (self.state / 'before.json').write_text(json.dumps(model(image='shirasu:latest')))
        with self.assertRaisesRegex(migration.Stop, 'image ID'):
            migration.check(self.deployment(), quiet=True)

    def test_check_stops_when_the_current_settings_moved(self):
        deployment = self.deployment()
        with patch.object(deployment, 'model', return_value=model(project='elsewhere')), \
                patch.object(deployment, 'running_images', return_value={}), \
                self.assertRaisesRegex(migration.Stop, 'project'):
            migration.check(deployment, quiet=True)

    def test_check_stops_when_another_image_runs(self):
        deployment = self.deployment()
        with patch.object(deployment, 'model', return_value=model()), \
                patch.object(deployment, 'running_images', return_value={'shirasu': NEW}), \
                self.assertRaisesRegex(migration.Stop, 'イメージ'):
            migration.check(deployment, quiet=True)

    def test_main_prints_stop_and_requires_one_mode(self):
        cwd = os.getcwd()
        os.chdir(self.deploy)
        self.addCleanup(os.chdir, cwd)
        with patch('sys.stderr') as stderr:
            self.assertEqual(migration.main(['own']), 1)
            self.assertEqual(migration.main(['start', '--state', str(self.state)]), 1)
            self.assertEqual(migration.main(['stop', '--fresh']), 1)
        written = ''.join(call.args[0] for call in stderr.write.call_args_list)
        self.assertEqual(written.count('中止: '), 3)

    def test_status_events_counts_all_states(self):
        self.assertEqual(migration.status_events(json.dumps({'counts': {'sent': 3, 'pending': 1}})), 4)
        with self.assertRaises(migration.Stop):
            migration.status_events('{}')


if __name__ == '__main__':
    unittest.main()
