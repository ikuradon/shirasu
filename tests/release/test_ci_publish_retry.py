"""Release logs say why docker failed without secrets; only push and pull are retried."""

import contextlib
import io
import os
import subprocess
import unittest
from unittest.mock import patch

from tools.release import publish_ci_release as publish
from tools.release import verify_ci_restore as restore


DIGEST = 'sha256:' + 'f' * 64
IMAGE = 'sha256:' + '1' * 64
NAME = 'ghcr.io/example/shirasu-receiver'
PUSH = ['docker', 'push', NAME + ':run-123-1']


def done(returncode=0, stdout='', stderr=''):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class Commands(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(publish, 'transfer_seconds_used', 0.0))
        self.sleep = self.enterContext(patch.object(publish.time, 'sleep'))
        self.process = self.enterContext(patch.object(publish.subprocess, 'run'))
        self.log = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.log))

    def failure(self, stderr, arguments=PUSH):
        self.process.side_effect = [done(1, 'private stdout', stderr)]
        with self.assertRaises(publish.CommandError) as raised:
            publish.run(arguments)
        return str(raised.exception)


class ErrorMessageTests(Commands):
    def test_names_the_operation_without_arguments_or_stdout(self):
        for arguments, name in (
            (PUSH, 'docker push'),
            (['docker', '--config', '/tmp/private', 'pull', '--platform', 'linux/arm64', NAME], 'docker pull'),
            (['docker', '--debug', 'image', 'inspect', NAME], 'docker image inspect'),
            (['gh', 'release', 'upload', 'images-v5', '--repo', 'Example/Shirasu'], 'gh release upload'),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.failure('denied', arguments), name + ' failed (exit 1)\n| denied')

    def test_credentials_are_redacted(self):
        jwt = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl'
        cases = [
            ('token is fixture-gh-value', 'fixture-gh-value'),
            ('token is fixture-actions-value', 'fixture-actions-value'),
            *(('saw ' + prefix + 'AbC123def456', 'AbC123def456') for prefix in ('ghp_', 'gho_', 'ghs_', 'ghu_')),
            ('saw ghr_AbC123def456', 'AbC123def456'),
            ('saw github_pat_11ABC_def456', 'def456'),
            ('got ' + jwt, 'c2lnbmF0dXJl'),
            ('Authorization: token opaque-value', 'opaque-value'),
            ('"authorization":"opaque-value"', 'opaque-value'),
            ('sent Bearer opaque-value', 'opaque-value'),
            ('sent basic dXNlcjpwYXNz', 'dXNlcjpwYXNz'),
            ('Get https://someone:hunter2@registry.example.com/v2/', 'hunter2'),
            ('Put "https://example.com/upload?sig=opaque-value&se=1": EOF', 'opaque-value'),
            ('blob /v2/a/blobs/uploads/1?_state=opaque-value', 'opaque-value'),
            # Escape sequences and control characters must not split a credential.
            ('saw ghp_Ab\x1b[0mC123\x00def456', 'def456'),
        ]
        tokens = {'GH_TOKEN': 'fixture-gh-value', 'GITHUB_TOKEN': 'fixture-actions-value'}
        for stderr, secret in cases:
            with self.subTest(stderr=stderr), patch.dict(os.environ, tokens):
                message = self.failure(stderr)
                self.assertNotIn(secret, message)
                self.assertIn('[redacted]', message)

    def test_credential_named_fields_are_redacted(self):
        for stderr in (
            '{"token":"opaque-value"}',
            '{"access_token": "opaque-value", "expires_in": 300}',
            '{"refresh_token":"opaque-value"}',
            '{"identitytoken":"opaque-value"}',
            '{"registrytoken":"opaque-value"}',
            '{"auth":"opaque-value"}',
            '{"password":"with \\" quote opaque-value"}',
            "{'secret': 'opaque-value'}",
            'body "{\\"token\\":\\"opaque-value\\"}"',
            'token=opaque-value&x=1',
            'password=opaque-value',
            'passwd: opaque-value',
            'error: secret: opaque-value',
            'signature = "opaque-value"',
            'API key: opaque-value',
            'api_key=opaque-value',
            'X-Registry-Auth: opaque-value',
            'Set-Cookie: session=opaque-value; Path=/',
            'bearer: opaque-value',
            'Bearer "opaque-value"',
            'invalid token: opaque-value-123',
        ):
            with self.subTest(stderr=stderr):
                message = self.failure(stderr)
                self.assertNotIn('opaque-value', message)
                self.assertIn('[redacted]', message)

    def test_ordinary_diagnostics_stay_readable(self):
        for stderr in (
            'unauthorized: authentication required',
            'denied: permission_denied: write_package',
            'error from registry: unauthenticated: User cannot be authenticated with the token provided.',
            'failed to authorize: failed to fetch oauth token: unexpected status from GET request',
            'failed to fetch anonymous token: EOF',
            'failed to fetch oauth token: 403 Forbidden',
            'Get "https://ghcr.io/token": dial tcp: i/o timeout',
            'Www-Authenticate: Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:a/b:pull"',
            'latest: digest: sha256:' + 'a' * 64 + ' size: 1234',
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(self.failure(stderr), 'docker push failed (exit 1)\n| ' + stderr)

    def test_output_cannot_start_a_workflow_command_or_carry_control_characters(self):
        stderr = '::error::a\n  ::add-mask::b\r::warning::c\x1b[31m\x07\u2028::d\nx ##[group]e ###[f'
        message = self.failure(stderr)
        for line in message.split('\n')[1:]:
            self.assertTrue(line.startswith('| '), line)
        self.assertNotIn('##[', message)
        self.assertTrue(all(character == '\n' or character.isprintable() for character in message))

    def test_long_output_keeps_the_end_and_is_redacted_before_it_is_cut(self):
        secret = 'ghp_' + 'S' * 40
        for offset in range(0, len(secret) + 1, 4):
            tail = 'y' * (publish.MAX_ERROR_CHARACTERS - offset - 1)
            with self.subTest(offset=offset):
                message = self.failure('x' * 10000 + ' ' + secret + ' ' + tail)
                self.assertNotIn('SS', message)
                self.assertTrue(message.endswith(tail))
                self.assertLess(len(message), publish.MAX_ERROR_CHARACTERS + 100)
        message = self.failure('x' * publish.MAX_ERROR_CHARACTERS + '::error::cut')
        self.assertEqual(message.split('\n')[1][:2], '| ')

    def test_success_prints_nothing(self):
        self.process.side_effect = [done(0, 'output', 'private warning')]
        self.assertEqual(publish.run(PUSH), 'output')
        self.assertEqual(self.log.getvalue(), '')


class RetryTests(Commands):
    def test_push_succeeds_on_a_later_attempt_and_uses_that_digest(self):
        for failures, delays in ((1, [5]), (2, [5, 15])):
            with self.subTest(failures=failures):
                self.sleep.reset_mock()
                self.process.reset_mock()
                failed = done(1, 'digest: sha256:' + 'e' * 64, 'EOF ghp_AbC123')
                self.process.side_effect = [
                    done(),
                    *[failed] * failures,
                    done(0, 'digest: ' + DIGEST),
                    done(0, 'linux/arm64'),
                    done(),
                    done(0, IMAGE),
                ]
                result = publish.push_image(IMAGE, NAME, 'run-123-1')
                self.assertEqual(result['reference'], NAME + '@' + DIGEST)
                self.assertEqual([call.args[0] for call in self.sleep.call_args_list], delays)
                pushes = [call.args[0] for call in self.process.call_args_list if call.args[0][1] == 'push']
                self.assertEqual(pushes, [PUSH] * (failures + 1))
        self.assertIn('docker push attempt 2/3 failed', self.log.getvalue())
        self.assertNotIn('AbC123', self.log.getvalue())

    def test_the_last_failure_reports_the_attempt_count_and_error(self):
        self.process.side_effect = [done(1, '', 'first'), done(1, '', 'second'), done(1, '', 'third')]
        with self.assertRaisesRegex(publish.CommandError, r'docker push failed after 3 of 3 attempts.*[\s\S]*third$'):
            publish.transfer(PUSH)
        self.assertEqual(self.process.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_timeouts_are_failed_attempts_that_hide_the_arguments(self):
        expired = subprocess.TimeoutExpired(PUSH, 180, output=b'', stderr=b'waiting Bearer opaque-value')
        self.process.side_effect = [expired] * 3
        with self.assertRaises(publish.CommandError) as raised:
            publish.transfer(PUSH)
        self.assertTrue(raised.exception.__suppress_context__ or raised.exception.__context__ is None)
        for text in (str(raised.exception), self.log.getvalue()):
            self.assertIn('docker push timed out after 180 s', text)
            self.assertNotIn(NAME, text)
            self.assertNotIn('opaque-value', text)
        self.assertEqual({call.kwargs['timeout'] for call in self.process.call_args_list}, {180})

    def test_all_transfers_share_one_time_budget(self):
        clock = [0.0]

        def hang(arguments, **kwargs):
            clock[0] += kwargs['timeout']
            raise subprocess.TimeoutExpired(arguments, kwargs['timeout'])

        def pause(seconds):
            clock[0] += seconds

        self.process.side_effect = hang
        self.sleep.side_effect = pause
        with patch.object(publish.time, 'monotonic', side_effect=lambda: clock[0]):
            for _ in range(2):
                with self.assertRaises(publish.CommandError):
                    publish.transfer(PUSH)
            with self.assertRaisesRegex(publish.CommandError, 'budget is used up'):
                publish.transfer(PUSH)
        self.assertLessEqual(clock[0], publish.TRANSFER_BUDGET_SECONDS)

    def test_the_pull_after_a_push_is_retried(self):
        self.process.side_effect = [
            done(),
            done(0, 'digest: ' + DIGEST),
            done(0, 'linux/arm64'),
            done(1, '', 'EOF'),
            done(),
            done(0, IMAGE),
        ]
        self.assertEqual(publish.push_image(IMAGE, NAME, 'a')['reference'], NAME + '@' + DIGEST)
        pulls = [call.args[0] for call in self.process.call_args_list if call.args[0][1] == 'pull']
        self.assertEqual(pulls, [['docker', 'pull', '--platform', 'linux/arm64', NAME + '@' + DIGEST]] * 2)

    def test_the_bootstrap_push_is_retried(self):
        public = {'visibility': 'public', 'repository': {'full_name': 'Example/Shirasu'}}
        self.process.side_effect = [done(), done(1, '', 'EOF'), done()]
        with patch.object(publish, 'api', side_effect=[None, public, public]):
            publish.ensure_public('Example/Shirasu', 'User', 'shirasu-images', '123-1')
        commands = [call.args[0] for call in self.process.call_args_list]
        self.assertEqual([command[1] for command in commands], ['build', 'push', 'push'])
        self.assertEqual(commands[1], commands[2])

    def test_tag_inspect_build_and_upload_are_not_retried(self):
        for arguments in (
            ['docker', 'tag', IMAGE, NAME + ':a'],
            ['docker', 'image', 'inspect', IMAGE],
            ['docker', 'build', '.'],
            ['gh', 'release', 'upload', 'images-v5'],
        ):
            with self.subTest(arguments=arguments):
                self.process.reset_mock()
                self.failure('denied', arguments)
                self.assertEqual(self.process.call_count, 1)
        self.sleep.assert_not_called()
        for failing in (0, 2, 4):
            outputs = [done(), done(0, 'digest: ' + DIGEST), done(0, 'linux/arm64'), done(), done(0, IMAGE)]
            outputs[failing] = done(1, '', 'denied')
            with self.subTest(failing=failing):
                self.process.reset_mock()
                self.process.side_effect = outputs
                with self.assertRaises(publish.CommandError):
                    publish.push_image(IMAGE, NAME, 'a')
                self.assertEqual(self.process.call_count, failing + 1)
        self.sleep.assert_not_called()

    def test_digest_or_image_id_mismatch_fails_at_once(self):
        two = 'digest: ' + DIGEST + '\ndigest: sha256:' + 'e' * 64
        for outputs, message in (
            ([done(), done(0, 'no digest')], 'one image digest'),
            ([done(), done(0, two)], 'one image digest'),
            (
                [done(), done(0, 'digest: ' + DIGEST), done(0, 'linux/arm64'), done(), done(0, 'sha256:' + '2' * 64)],
                'differs from the tested image',
            ),
        ):
            with self.subTest(message=message):
                self.process.reset_mock()
                self.process.side_effect = outputs
                with self.assertRaisesRegex(ValueError, message):
                    publish.push_image(IMAGE, NAME, 'a')
                self.assertEqual(self.process.call_count, len(outputs))
        self.sleep.assert_not_called()

    def test_restore_pull_is_retried_with_its_empty_config(self):
        image = {'reference': NAME + '@' + DIGEST, 'image_id': IMAGE}
        self.process.side_effect = [done(1, '', 'EOF'), done(), done(0, IMAGE)]
        restore.verify_anonymous_pull({'receiver': image}, {'receiver': 'linux/arm64'})
        first, second, inspected = (call.args[0] for call in self.process.call_args_list)
        self.assertEqual(first, second)
        self.assertEqual(first[1], '--config')
        self.assertEqual(first[3], 'pull')
        self.assertEqual(inspected[1:3], ['image', 'inspect'])
        self.sleep.assert_called_once_with(5)


if __name__ == '__main__':
    unittest.main()
