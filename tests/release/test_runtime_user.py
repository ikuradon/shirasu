"""The images, Compose, the documented ownership change and CI use one non-root user."""

from pathlib import Path
import re
import unittest

from tools.release import check_hardened_compose as hardened
from tools.release.layout import RUNTIME_USER
from tools.release.prepare_release_candidate import RECEIVER_FILES


ROOT = Path(__file__).resolve().parents[2]


def stages(dockerfile):
    """Split a Dockerfile into its stages' instruction lines, by stage name."""
    result, name = {}, None
    for line in dockerfile.splitlines():
        match = re.match(r'FROM \S+(?: AS (\S+))?$', line)
        if match:
            name = match.group(1) or 'final'
            result[name] = []
        elif name and line and not line.startswith(('#', ' ')):
            result[name].append(line)
    return result


class RuntimeUserTests(unittest.TestCase):
    def test_receiver_image_runs_as_the_fixed_user_without_test_files(self):
        dockerfile = stages((ROOT / 'Dockerfile').read_text())
        runtime = dockerfile['runtime']
        self.assertEqual([line for line in runtime if line.startswith('USER')][-1], 'USER ' + RUNTIME_USER)
        self.assertEqual(runtime[-1], 'CMD ["python", "-m", "shirasu"]')
        self.assertFalse(any('test' in line for line in runtime if line.startswith('COPY')))
        self.assertEqual([line for line in dockerfile['test'] if line.startswith('USER')][-1],
                         'USER ' + RUNTIME_USER)
        # The production stage adds nothing to the runtime stage.
        self.assertEqual(dockerfile['production'], [])
        self.assertNotIn('requirements/test.txt', RECEIVER_FILES)
        self.assertEqual(RUNTIME_USER, hardened.RUNTIME_USER)

    def test_image_service_runs_as_the_fixed_user_with_caches_in_tmp(self):
        lines = stages((ROOT / 'image_service/Dockerfile').read_text())['final']
        self.assertEqual([line for line in lines if line.startswith('USER')], ['USER ' + RUNTIME_USER])
        self.assertIn('MPLCONFIGDIR=/tmp/shirasu-matplotlib-v1', ' '.join(lines))
        self.assertIn('XDG_CACHE_HOME=/tmp/', ' '.join(lines))
        self.assertIn("os.environ.setdefault('MPLCONFIGDIR', '/tmp/shirasu-matplotlib-v1')",
                      (ROOT / 'image_service/render.py').read_text())

    def test_every_receiver_service_is_hardened(self):
        compose = (ROOT / 'compose.yaml').read_text()
        self.assertIn(f'''x-hardening: &hardening
  user: "{RUNTIME_USER}"
  read_only: true
  cap_drop: [ALL]
  security_opt: [no-new-privileges:true]
  tmpfs: [/tmp]
''', compose)
        for service in hardened.SERVICES:
            self.assertIn(f'  {service}:\n    <<: *hardening\n', compose)

    def test_documented_ownership_change_is_the_one_ci_runs(self):
        operations = (ROOT / 'docs/operations.md').read_text()

        def documented(script):
            return '\n'.join('    ' + line if line else line for line in script.split('\n'))

        self.assertIn(documented(hardened.OWNERSHIP_SCRIPT), operations)
        self.assertIn(documented(hardened.OWNERSHIP_CHECK), operations)
        self.assertIn('"' + hardened.READ_CHECK + '"', operations)
        self.assertIn('docker compose ' + ' '.join(hardened.OWNERSHIP_RUN) + ' \\\n', operations)
        self.assertIn('--entrypoint sh backup -ec', operations)


if __name__ == '__main__':
    unittest.main()
