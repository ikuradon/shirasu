"""Where the receiver's settings come from: environment, secret files and the deprecated config.py."""

import contextlib
import io
import os
from pathlib import Path
import tempfile
import traceback
from types import SimpleNamespace
import unittest
import unittest.mock

from shirasu import cli, configuration, service


NSEC = 'nsec-test-value-that-must-stay-hidden'
IMAGE_KEY = bytes(range(32)).hex()
ENVIRONMENT = {
    'SHIRASU_RELAY_URLS': 'wss://env.example.test',
    'SHIRASU_GPSD_HOST': '127.0.0.1',
    'SHIRASU_GPSD_PORT': '2947',
}
LEGACY = dict(
    SECRET_KEY='legacy-nsec-hidden',
    RELAY_URLS='wss://legacy.example.test',
    GPSD_HOST='host.docker.internal',
    GPSD_PORT=2947,
    RETRY_MAX_AGE_SECONDS=60 * 60,
    DEDUP_SECONDS=24 * 60 * 60,
    MAX_PENDING=500,
    GPSD_READ_TIMEOUT=45,
)


class ConfigurationSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='shirasu-configuration-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.secrets = self.root / 'secrets'
        self.secrets.mkdir()

    def load(self, environ, legacy=None):
        with self.assertLogs('shirasu.configuration', 'INFO') as logs:
            settings = service.Settings.load(legacy, environ=environ, secrets_dir=self.secrets)
        text = '\n'.join(logs.output)
        for secret in (NSEC, IMAGE_KEY, LEGACY['SECRET_KEY']):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, repr(settings))
        return settings, text

    def test_environment_only(self):
        environ = dict(
            ENVIRONMENT,
            SHIRASU_NOSTR_SECRET_KEY=NSEC,
            SHIRASU_GPSD_READ_TIMEOUT='12',
            SHIRASU_RETRY_MAX_AGE_SECONDS='600',
            SHIRASU_DEDUP_SECONDS='660',
            SHIRASU_MAX_PENDING='7',
            SHIRASU_STATE_PATH='/data/state.sqlite3',
        )
        settings, text = self.load(environ)
        self.assertEqual(
            (settings.secret_key, settings.relay_urls, settings.gpsd_host, settings.gpsd_port),
            (NSEC, 'wss://env.example.test', '127.0.0.1', 2947),
        )
        self.assertEqual(
            (
                settings.read_timeout,
                settings.retry_max_age,
                settings.dedup_seconds,
                settings.max_pending,
                settings.state_path,
            ),
            (12, 600, 660, 7, '/data/state.sqlite3'),
        )
        self.assertNotIn('deprecated', text)

    def test_empty_environment_values_fall_back_to_the_defaults(self):
        environ = dict(
            ENVIRONMENT,
            SHIRASU_NOSTR_SECRET_KEY=NSEC,
            SHIRASU_DEDUP_SECONDS='',
            SHIRASU_IMAGE_BASE_URL='',
            SHIRASU_IMAGE_KEY_ID='',
            SHIRASU_IMAGE_SIGNING_KEY='',
        )
        settings, _ = self.load(environ)
        self.assertEqual(settings.dedup_seconds, 86400)
        self.assertIsNone(settings.images)

    def test_docker_secret_files(self):
        (self.secrets / 'shirasu_nsec').write_text(NSEC + '\n')
        (self.secrets / 'shirasu_image_signing_key').write_text(IMAGE_KEY + '\n')
        environ = dict(
            ENVIRONMENT,
            SHIRASU_IMAGE_BASE_URL='https://images.example.test',
            SHIRASU_IMAGE_KEY_ID='k1',
            SHIRASU_IMAGE_SIGNING_KEY='',
        )
        settings, text = self.load(environ)
        self.assertEqual(settings.secret_key, NSEC)
        self.assertEqual(settings.images.secret, bytes.fromhex(IMAGE_KEY))
        self.assertIn(str(self.secrets / 'shirasu_nsec'), text)

    def test_file_variables_name_the_secret_files(self):
        path = self.root / 'nsec'
        path.write_text(NSEC)
        (self.secrets / 'shirasu_nsec').write_text('not used')
        settings, text = self.load(dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY_FILE=str(path)))
        self.assertEqual(settings.secret_key, NSEC)
        self.assertIn(f'SHIRASU_NOSTR_SECRET_KEY from {path}', text)
        # A value in the environment comes before any file.
        settings, _ = self.load(
            dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY='from-env', SHIRASU_NOSTR_SECRET_KEY_FILE=str(path))
        )
        self.assertEqual(settings.secret_key, 'from-env')

    def test_an_unreadable_secret_file_names_the_path_but_not_a_value(self):
        missing = self.root / 'missing'
        with self.assertRaisesRegex(ValueError, f'Cannot read SHIRASU_NOSTR_SECRET_KEY from {missing}'):
            service.Settings.load(
                None, environ=dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY_FILE=str(missing)), secrets_dir=self.secrets
            )

    def test_a_missing_secret_names_every_way_to_give_it(self):
        with self.assertRaisesRegex(ValueError, r'SHIRASU_NOSTR_SECRET_KEY_FILE.*/run/secrets/shirasu_nsec'):
            service.Settings.load(None, environ=ENVIRONMENT, secrets_dir=self.secrets)
        with self.assertRaisesRegex(ValueError, r'^Set SHIRASU_GPSD_HOST$'):
            service.Settings.load(
                None,
                environ={'SHIRASU_NOSTR_SECRET_KEY': NSEC, 'SHIRASU_RELAY_URLS': 'wss://env.example.test'},
                secrets_dir=self.secrets,
            )

    def test_config_py_only_still_works_and_is_reported_as_deprecated(self):
        path = self.root / 'config.py'
        path.write_text(''.join(f'{name} = {value!r}\n' for name, value in LEGACY.items()))
        settings, text = self.load({}, configuration.legacy_config(path))
        self.assertEqual(
            (
                settings.secret_key,
                settings.relay_urls,
                settings.gpsd_host,
                settings.gpsd_port,
                settings.retry_max_age,
                settings.dedup_seconds,
                settings.max_pending,
                settings.read_timeout,
            ),
            ('legacy-nsec-hidden', 'wss://legacy.example.test', 'host.docker.internal', 2947, 3600, 86400, 500, 45),
        )
        self.assertIn('config.py is deprecated: move SECRET_KEY, RELAY_URLS', text)

    def test_an_empty_or_absent_config_py_is_not_reported(self):
        self.assertIsNone(configuration.legacy_config(self.root / 'config.py'))
        (self.root / 'config.py').write_text('')
        legacy = configuration.legacy_config(self.root / 'config.py')
        _, text = self.load(dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY=NSEC), legacy)
        self.assertNotIn('config.py', text)

    def test_environment_and_secret_files_come_before_config_py(self):
        (self.secrets / 'shirasu_nsec').write_text(NSEC)
        settings, text = self.load(dict(ENVIRONMENT, SHIRASU_DEDUP_SECONDS='7200'), SimpleNamespace(**LEGACY))
        self.assertEqual(
            (settings.secret_key, settings.relay_urls, settings.dedup_seconds), (NSEC, 'wss://env.example.test', 7200)
        )
        # Settings only config.py gives still come from it.
        self.assertEqual((settings.max_pending, settings.read_timeout), (500, 45))
        self.assertIn('config.py is deprecated: move GPSD_READ_TIMEOUT, RETRY_MAX_AGE_SECONDS, MAX_PENDING', text)
        self.assertIn('config.py also sets SECRET_KEY, RELAY_URLS, GPSD_HOST, GPSD_PORT, DEDUP_SECONDS', text)

    def test_validation_applies_across_sources(self):
        # The retry lifetime from config.py and the dedup window from the environment are checked together.
        legacy = SimpleNamespace(**dict(LEGACY, DEDUP_SECONDS=3700))
        with (
            self.assertRaisesRegex(ValueError, 'SHIRASU_DEDUP_SECONDS must exceed'),
            self.assertLogs('shirasu.configuration'),
        ):
            service.Settings.load(legacy, environ={'SHIRASU_DEDUP_SECONDS': '3659'}, secrets_dir=self.secrets)
        for name, value in (
            ('SHIRASU_GPSD_PORT', 'port'),
            ('SHIRASU_MAX_PENDING', '0'),
            ('SHIRASU_RETRY_MAX_AGE_SECONDS', '-1'),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                service.Settings.load(
                    None,
                    environ=dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY=NSEC, **{name: value}),
                    secrets_dir=self.secrets,
                )

    def test_a_broken_config_py_is_reported_without_its_lines(self):
        path = self.root / 'config.py'
        path.write_text(f'SECRET_KEY = "{NSEC}"\nRELAY_URLS = (\n')
        with self.assertRaises(ValueError) as caught:
            configuration.legacy_config(path)
        text = ''.join(traceback.format_exception(caught.exception))
        self.assertIn('could not be read', text)
        self.assertNotIn(NSEC, text)
        path.write_text(f'SECRET_KEY = {NSEC}\n')  # NameError quoting the line
        with self.assertRaises(ValueError) as caught:
            configuration.legacy_config(path)
        self.assertNotIn(NSEC, ''.join(traceback.format_exception(caught.exception)))

    def test_secret_file_errors_are_fixed_messages(self):
        bad = self.root / 'bad'
        bad.write_bytes(b'\xff' + NSEC.encode())
        cases = [(self.root / 'missing', 'No such file'), (bad, 'not UTF-8 text'), (self.root, 'Is a directory')]
        if os.geteuid() != 0:
            locked = self.root / 'locked'
            locked.write_text(NSEC)
            locked.chmod(0)
            cases.append((locked, 'Permission denied'))
        for path, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(ValueError) as caught:
                service.Settings.load(
                    None, environ=dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY_FILE=str(path)), secrets_dir=self.secrets
                )
            self.assertIn(reason, str(caught.exception))
            self.assertNotIn(NSEC, ''.join(traceback.format_exception(caught.exception)))
            self.assertNotIn('xff', str(caught.exception))

    def test_an_empty_named_file_stops_but_an_empty_docker_secret_is_unset(self):
        empty = self.root / 'empty'
        empty.write_text('\n')
        legacy = SimpleNamespace(**LEGACY)
        with self.assertRaisesRegex(ValueError, 'SHIRASU_NOSTR_SECRET_KEY_FILE names an empty file'):
            service.Settings.load(
                legacy, environ=dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY_FILE=str(empty)), secrets_dir=self.secrets
            )
        (self.secrets / 'shirasu_nsec').write_text('')
        settings, _ = self.load(ENVIRONMENT, legacy)
        self.assertEqual(settings.secret_key, LEGACY['SECRET_KEY'])

    def test_an_invalid_nostr_key_is_a_fixed_message(self):
        with self.assertRaises(ValueError) as caught:
            service.Nostr(NSEC, 'wss://relay.example.test')
        self.assertEqual(str(caught.exception), 'The Nostr secret key is not a valid nsec or hex key')
        self.assertNotIn(NSEC, ''.join(traceback.format_exception(caught.exception)))


class CheckSettingsTests(unittest.TestCase):
    def run_cli(self, environ):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, environ, clear=True),
            unittest.mock.patch.object(configuration, 'legacy_config', return_value=None),
            unittest.mock.patch.object(configuration, 'SECRETS_DIR', Path('/nonexistent')),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(['--check-settings'])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_prints_public_values_and_key_fingerprints_only(self):
        keys = service.Keys.generate()
        nsec = keys.secret_key().to_bech32()
        environ = dict(
            ENVIRONMENT,
            SHIRASU_NOSTR_SECRET_KEY=nsec,
            SHIRASU_IMAGE_BASE_URL='https://images.example.test',
            SHIRASU_IMAGE_KEY_ID='k1',
            SHIRASU_IMAGE_SIGNING_KEY=IMAGE_KEY,
        )
        code, stdout, stderr = self.run_cli(environ)
        self.assertEqual(code, 0)
        self.assertIn(f'nostr_public_key={keys.public_key().to_hex()}\n', stdout)
        self.assertIn('images=https://images.example.test k1 v1 png key-sha256:', stdout)
        for secret in (nsec, keys.secret_key().to_hex(), IMAGE_KEY):
            self.assertNotIn(secret, stdout + stderr)
        # Another image key changes the fingerprint.
        _, other, _ = self.run_cli(dict(environ, SHIRASU_IMAGE_SIGNING_KEY='0' * 64))
        self.assertNotEqual(stdout, other)

    def test_relay_credentials_are_masked_but_still_compared(self):
        nsec = service.Keys.generate().secret_key().to_bech32()
        environ = dict(
            ENVIRONMENT,
            SHIRASU_NOSTR_SECRET_KEY=nsec,
            SHIRASU_RELAY_URLS='wss://user:pass-hidden@relay.example.test/?token=tok-hidden, wss://b.test/',
        )
        code, stdout, stderr = self.run_cli(environ)
        self.assertEqual(code, 0)
        self.assertIn('relay_urls=wss://<redacted>@relay.example.test/?<redacted>,wss://b.test/\n', stdout)
        self.assertNotIn('hidden', stdout + stderr)
        changed = environ['SHIRASU_RELAY_URLS'].replace('pass', 'word')
        _, other, _ = self.run_cli(dict(environ, SHIRASU_RELAY_URLS=changed))
        self.assertNotEqual(stdout, other)

    def test_fails_with_a_fixed_message(self):
        code, stdout, stderr = self.run_cli(dict(ENVIRONMENT, SHIRASU_NOSTR_SECRET_KEY=NSEC))
        self.assertEqual((code, stdout), (1, ''))
        self.assertIn('設定を読み取れません: The Nostr secret key is not a valid', stderr)
        self.assertNotIn(NSEC, stderr)


if __name__ == '__main__':
    unittest.main()
