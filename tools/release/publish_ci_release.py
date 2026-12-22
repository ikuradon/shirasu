#!/usr/bin/env python3
"""Keep the images tested by a release Actions run in public GHCR packages."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ''):
    sys.path.insert(0, str(ROOT))

from tools.release.prepare_ci_artifact import verify_public
from tools.release.prepare_release_candidate import verify_bundle
from tools.release.prepare_release_compose import inspect_image
from tools.release.release_identity import (
    DEFAULT_RELEASE_TAG,
    PLATFORMS,
    RELEASE_PLATFORM,
    RELEASE_TAG_RE,
    RENDERER_PLATFORM,
    validate_release_tag,
)
from tools.release.restore_release_candidate import extract_app, validate_receipt


IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')

# Only docker push and pull are retried: one first try plus one per delay.
TRANSFER_DELAYS = (5, 15)
TRANSFER_ATTEMPT_SECONDS = 180
# Shared by every push and pull of one process, so that the worst case stays
# inside the job's timeout-minutes (release 45, restore 15) however many fail.
TRANSFER_BUDGET_SECONDS = 600
transfer_seconds_used = 0.0

# A credential-named key and its value: JSON, key=value or key: value. The key must
# end in one of these words, so "unauthorized:" or "authentication" do not match.
CREDENTIAL_FIELD = re.compile(
    r"""(?i)(?<![\w./-])(?P<quote>\\*["'])?"""
    r"""[\w.-]*?(?:token|password|passwd|secret|auth|signature|api[_ -]?key|cookie)s?"""
    r"""(?(quote)(?P=quote))[ \t]*(?P<separator>[:=])[ \t]*"""
    r"""(?:(?P<open>\\+["'])(?P<escaped>[^"'\\\n]+)"""
    r"""|(?P<double>")(?P<in_double>(?:\\.|[^"\\\n])+)"""
    r"""|(?P<single>')(?P<in_single>[^'\n]+)"""
    r"""|(?!\[redacted\])(?P<bare>[^\s"',;&}\]\\]+))"""
)


def redact_field(match):
    value = match.group('escaped') or match.group('in_double') or match.group('in_single') or match.group('bare')
    # "failed to fetch oauth token: EOF" is a sentence, not a field: keep its
    # next word unless that looks like a credential.
    in_sentence = re.search(r'[A-Za-z][ \t]+$', match.string[max(0, match.start() - 20) : match.start()])
    opaque = len(value) >= 8 and re.search(r'\d', value) and re.search(r'[A-Za-z]', value)
    prose = match.group('bare') and match.group('separator') == ':' and not match.group('quote') and in_sentence
    if prose and not opaque:
        return match.group()
    return match.group()[: -len(value)] + '[redacted]'


# The Actions logs are public. Applied in this order to a command's stderr.
SECRET_PATTERNS = (
    (re.compile(r'(?i)(authorization["\']?[ \t]*[:=])[^\n]*'), r'\1 [redacted]'),
    (re.compile(r'(?i)\b(bearer|basic)((?:[ \t]*[:=][ \t]*|[ \t]+)["\']?)(?!realm=)[^\s"\',]+'), r'\1\2[redacted]'),
    (re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^\s/?#"\']*@'), r'\1[redacted]@'),
    # Signed upload and blob URLs carry their credential in the query string.
    (re.compile(r'(/[^\s?"\'<>]*)\?[^\s"\'<>]+'), r'\1?[redacted]'),
    (re.compile(r'eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*){2,4}'), '[redacted]'),
    (re.compile(r'(?:gh[pousr]_|github_pat_)[A-Za-z0-9_.-]+'), '[redacted]'),
    (CREDENTIAL_FIELD, redact_field),
)
TERMINAL_ESCAPE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
UNPRINTABLE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]')
MAX_ERROR_CHARACTERS = 4000


class CommandError(ValueError):
    """A command started by run() failed; its message is safe for public logs."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def operation(arguments):
    """Name the command without any of its arguments, for example "docker push"."""
    words = list(arguments[1:])
    while words and words[0].startswith('-'):
        if words.pop(0) in ('--config', '--context', '-c', '--host', '-H', '--log-level', '-l'):
            del words[:1]
    return ' '.join([arguments[0], *words[: 2 if words[:1] in (['image'], ['release']) else 1]])


def public_error(stderr):
    """Redact, bound and quote stderr so that it can be shown in a public Actions log."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors='replace')
    # Remove invisible characters first; they must not split a credential.
    text = TERMINAL_ESCAPE.sub('', stderr or '').replace('\r', '\n')
    text = UNPRINTABLE.sub('', text)
    for name in ('GH_TOKEN', 'GITHUB_TOKEN'):
        if os.environ.get(name):
            text = text.replace(os.environ[name], '[redacted]')
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    # Truncate only after redacting, so no part of a credential can remain.
    text = text.strip()[-MAX_ERROR_CHARACTERS:]
    # A prefix on every line and no "##[" means no Actions workflow command.
    return ''.join('\n| ' + line.replace('##[', '## [') for line in text.split('\n') if line.strip())


def run(arguments, *, input=None, cwd=None, timeout=900):
    try:
        result = subprocess.run(
            arguments,
            input=input,
            cwd=cwd,
            text=True,
            errors='replace',
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        # The original exception would print the whole argument list.
        message = f'{operation(arguments)} timed out after {timeout:.0f} s'
        raise CommandError(message + public_error(error.stderr)) from None
    if result.returncode != 0:
        message = f'{operation(arguments)} failed (exit {result.returncode})'
        raise CommandError(message + public_error(result.stderr))
    return result.stdout


def transfer(arguments):
    """Run a docker push or pull, retrying failures; return the successful output."""
    global transfer_seconds_used
    name, attempts, made, failure = operation(arguments), len(TRANSFER_DELAYS) + 1, 0, None
    while made < attempts:
        left = TRANSFER_BUDGET_SECONDS - transfer_seconds_used
        delay = TRANSFER_DELAYS[made - 1] if made else 0
        if left <= delay:
            break
        if delay:
            time.sleep(delay)
            transfer_seconds_used += delay
        made += 1
        started = time.monotonic()
        try:
            return run(arguments, timeout=min(TRANSFER_ATTEMPT_SECONDS, left - delay))
        except CommandError as error:
            failure = error
            print(f'{name} attempt {made}/{attempts} failed: {error}', file=sys.stderr)
        finally:
            transfer_seconds_used += time.monotonic() - started
    if failure is None:
        raise CommandError(f'{name} was not started: the {TRANSFER_BUDGET_SECONDS} s push/pull budget is used up')
    raise CommandError(f'{name} failed after {made} of {attempts} attempts. Last error: {failure}')


def api(path, *, method='GET', body=None, missing=False):
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN', '')
    require(bool(token), 'GH_TOKEN is required inside the release workflow')
    data = None if body is None else json.dumps(body).encode()
    request = Request(
        'https://api.github.com/' + path,
        method=method,
        data=data,
        headers={
            'Authorization': 'Bearer ' + token,
            'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json',
            'X-GitHub-Api-Version': '2022-11-28',
        },
    )
    try:
        with urlopen(request, timeout=60) as response:
            return json.load(response)
    except HTTPError as error:
        if missing and error.code == 404:
            return None
        raise ValueError('GitHub API request failed (HTTP ' + str(error.code) + ')') from None


def context(environment):
    event, ref = environment.get('GITHUB_EVENT_NAME'), environment.get('GITHUB_REF', '')
    tag = ref.removeprefix('refs/tags/') if ref.startswith('refs/tags/') else None
    manual = event == 'workflow_dispatch' and ref == 'refs/heads/main'
    tagged = event == 'push' and tag is not None and RELEASE_TAG_RE.fullmatch(tag)
    require(
        environment.get('GITHUB_ACTIONS') == 'true' and (manual or tagged),
        'Releases require a manual run on main or an images-vN[-rN] tag push',
    )
    repository = environment.get('GITHUB_REPOSITORY', '')
    sha = environment.get('GITHUB_SHA', '')
    run_id, attempt = environment.get('GITHUB_RUN_ID', ''), environment.get('GITHUB_RUN_ATTEMPT', '')
    require(
        re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) is not None
        and re.fullmatch(r'[0-9a-f]{40}', sha) is not None
        and re.fullmatch(r'[1-9][0-9]*', run_id) is not None
        and re.fullmatch(r'[1-9][0-9]*', attempt) is not None,
        'Invalid Actions source identity',
    )
    return {'repository': repository, 'sha': sha, 'id': run_id, 'attempt': attempt, 'tag': tag if tagged else None}


def package_endpoint(repository, owner_type, package):
    prefix = 'orgs' if owner_type == 'Organization' else 'users'
    return prefix + '/' + repository.split('/')[0] + '/packages/container/' + quote(package, safe='')


def ensure_public(repository, owner_type, package, run_id):
    owner = repository.split('/')[0]
    endpoint = package_endpoint(repository, owner_type, package)
    info = api(endpoint, missing=True)
    if info is None:
        # Establish the repository link and inspect visibility before payloads.
        # Existing packages are never deleted or have their visibility changed.
        bootstrap = 'ghcr.io/' + owner.lower() + '/' + package + ':bootstrap-' + run_id
        with tempfile.TemporaryDirectory(prefix='shirasu-ghcr-bootstrap-') as directory:
            Path(directory, 'Dockerfile').write_text(
                'FROM scratch\nLABEL org.opencontainers.image.source="https://github.com/' + repository + '"\n'
            )
            run(['docker', 'build', '--network', 'none', '--tag', bootstrap, directory])
        transfer(['docker', 'push', bootstrap])
        # A just-created package may not appear immediately in the Packages API.
        # Only an actual 404 can be retried; permission failures still stop here.
        for attempt in range(5):
            info = api(endpoint, missing=True)
            if info is not None:
                break
            if attempt < 4:
                time.sleep(1)
    require(
        isinstance(info, dict) and info.get('visibility') == 'public',
        'GHCR package must be public before uploading release payloads: ' + package,
    )
    linked = (info.get('repository') or {}).get('full_name', '')
    require(linked.lower() == repository.lower(), 'GHCR package must be linked to this repository: ' + package)


def require_unused_image_tag(repository, owner_type, package, tag):
    """A fixed container tag must not replace a version left outside a Release."""
    page = 1
    while True:
        versions = api(package_endpoint(repository, owner_type, package) + '/versions?per_page=100&page=' + str(page))
        require(isinstance(versions, list), 'Cannot check existing container tags')
        for version in versions:
            metadata = version.get('metadata') if isinstance(version, dict) else None
            container = metadata.get('container') if isinstance(metadata, dict) else None
            tags = container.get('tags') if isinstance(container, dict) else None
            require(
                isinstance(tags, list) and all(isinstance(value, str) for value in tags),
                'Cannot check existing container tags',
            )
            require(tag not in tags, 'Fixed container tag already exists: ' + package + ':' + tag)
        if len(versions) < 100:
            return
        page += 1


def push_image(image_id, name, tag):
    reference = name + ':' + tag
    run(['docker', 'tag', image_id, reference])
    pushed = transfer(['docker', 'push', reference])
    matches = re.findall(r'digest:\s*(sha256:[0-9a-f]{64})', pushed)
    require(len(set(matches)) == 1, 'Registry did not return one image digest')
    pinned = name + '@' + matches[0]
    platform = run(['docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', image_id]).strip()
    transfer(['docker', 'pull', '--platform', platform, pinned])
    require(
        run(['docker', 'image', 'inspect', '--format', '{{.Id}}', pinned]).strip() == image_id,
        'Pulled registry image differs from the tested image',
    )
    return {'reference': pinned, 'image_id': image_id}


def tag_image(image, tag):
    """Add an alias only when pushing preserves both recorded image identities."""
    require(isinstance(image, dict), 'Expected a recorded image')
    reference, image_id = image.get('reference'), image.get('image_id')
    require(
        isinstance(reference, str)
        and re.fullmatch(r'ghcr\.io/[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*@sha256:[0-9a-f]{64}', reference),
        'Expected a fixed GHCR image reference',
    )
    require(isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id), 'Expected a full image ID')
    require(isinstance(tag, str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', tag), 'Invalid container tag')
    result = push_image(image_id, reference.split('@', 1)[0], tag)
    require(
        result == {'reference': reference, 'image_id': image_id},
        'Container tag differs from the recorded image digest or ID',
    )
    return result


def resolve_tag_commit(repository, tag):
    """Resolve a lightweight or at most five nested annotated release tags."""
    require(isinstance(tag, str) and RELEASE_TAG_RE.fullmatch(tag), 'Invalid release tag')
    ref = api('repos/' + repository + '/git/ref/tags/' + tag, missing=True)
    require(isinstance(ref, dict), 'Release tag is missing')
    target = ref.get('object')
    for depth in range(6):
        require(
            isinstance(target, dict)
            and isinstance(target.get('sha'), str)
            and re.fullmatch(r'[0-9a-f]{40}', target['sha']),
            'Invalid release tag target',
        )
        if target.get('type') == 'commit':
            return target['sha']
        require(target.get('type') == 'tag' and depth < 5, 'Unsupported release tag target or depth')
        annotation = api('repos/' + repository + '/git/tags/' + target['sha'])
        target = annotation.get('object') if isinstance(annotation, dict) else None
    raise ValueError('Release tag did not resolve to a commit')


def require_new_version(repository, tag, source_commit=None):
    if source_commit is None:
        require(
            api('repos/' + repository + '/git/ref/tags/' + tag, missing=True) is None,
            'This renderer version already has a release/tag; do not overwrite published URLs',
        )
    else:
        require(resolve_tag_commit(repository, tag) == source_commit, 'Release tag points to a different source commit')
    require(
        api('repos/' + repository + '/releases/tags/' + tag, missing=True) is None,
        'This renderer version already has a release/tag; do not overwrite published URLs',
    )
    # Drafts may not have created their Git tag yet. Treat a failed draft as a
    # reserved version too, rather than silently replacing its intended build.
    page = 1
    while True:
        releases = api('repos/' + repository + '/releases?per_page=100&page=' + str(page))
        require(isinstance(releases, list), 'Cannot check existing release drafts')
        require(
            not any(row.get('tag_name') == tag for row in releases),
            'This renderer version has a reserved release draft',
        )
        if len(releases) < 100:
            return
        page += 1


def verify_image_files(image_id, platform, expected):
    """Compare an image's /app with the candidate on the host, without running it."""
    with tempfile.TemporaryDirectory(prefix='shirasu-release-image-') as directory:
        files = Path(directory) / 'app'
        extract_app(image_id, platform, files)
        actual = {}
        for path in files.rglob('*'):
            require(
                not path.is_symlink() and (path.is_dir() or path.is_file()),
                'Image application files must be regular files',
            )
            if path.is_file():
                actual[path.relative_to(files).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    require(actual == expected, 'Image application files differ from the candidate')


def publish(check_root, receiver_image, renderer_image, *, release_tag=None):
    ctx = context(os.environ)
    root = Path(check_root).absolute()
    bundle = root / 'candidate'
    public = root / 'public'
    # The renderer is built and checked on an amd64 runner; keep its evidence too.
    renderer_public = root / 'renderer-public'
    manifest = verify_bundle(bundle)
    evidence = verify_public(public)
    renderer_evidence = verify_public(renderer_public)
    requested_tag = (ctx['tag'] or DEFAULT_RELEASE_TAG) if release_tag is None else release_tag
    tag = validate_release_tag(requested_tag, manifest['candidate_version'])
    require(ctx['tag'] is None or tag == ctx['tag'], 'Requested release tag differs from the tag push')
    require(
        manifest['source'] == {'commit': ctx['sha'], 'working_tree': False},
        'Only the clean Actions checkout can become a formal release',
    )
    require(
        evidence['candidate_manifest_sha256'] == manifest['manifest_sha256'],
        'Public evidence refers to a different candidate',
    )
    require(
        renderer_evidence['candidate_manifest_sha256'] == manifest['manifest_sha256'],
        'Renderer evidence refers to a different candidate',
    )
    require(
        (public / 'candidate-manifest.json').read_bytes()
        == (renderer_public / 'candidate-manifest.json').read_bytes()
        == (bundle / 'candidate-manifest.json').read_bytes(),
        'Public candidate manifest differs',
    )
    receiver_id = inspect_image(receiver_image)
    renderer_id = run(['docker', 'image', 'inspect', '--format', '{{.Id}}', renderer_image]).strip()
    require(IMAGE_ID.fullmatch(renderer_id) is not None, 'Expected a full renderer image ID')
    compose = json.loads((root / 'results/compose.json').read_text())
    require(compose['image_id'] == receiver_id, 'Receiver differs from the tested Compose image')
    for package, image_id, platform in [
        ('receiver', receiver_id, RELEASE_PLATFORM),
        ('images', renderer_id, RENDERER_PLATFORM),
    ]:
        actual = run(['docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', image_id]).strip()
        require(actual == platform, f'The {package} release image must be {platform}')
        verify_image_files(
            image_id,
            platform,
            {
                name.split('/', 1)[1]: value
                for name, value in manifest['files'].items()
                if name.startswith(package + '/')
            },
        )

    repository = ctx['repository']
    require_new_version(repository, tag, ctx['sha'] if ctx['tag'] else None)
    if ctx['tag']:
        comparison = api('repos/' + repository + '/compare/' + ctx['sha'] + '...main')
        require(
            isinstance(comparison, dict) and comparison.get('status') in ('ahead', 'identical'),
            'Tagged release source must belong to main',
        )
    repo = api('repos/' + repository)
    require(repo.get('full_name', '').lower() == repository.lower(), 'Unexpected GitHub repository')
    owner, name = repository.lower().split('/')
    packages = {'receiver': name + '-receiver', 'renderer': name + '-images'}
    for package in packages.values():
        ensure_public(repository, repo['owner']['type'], package, ctx['id'] + '-' + ctx['attempt'])
        require_unused_image_tag(repository, repo['owner']['type'], package, tag)

    # Reserve the version before pushing payloads. Keep a failed draft visible;
    # retries must not silently substitute another build under the same version.
    draft = api(
        'repos/' + repository + '/releases',
        method='POST',
        body={
            'tag_name': tag,
            'target_commitish': ctx['sha'],
            'name': tag,
            'draft': True,
            'body': 'Verified candidate from Actions run ' + ctx['id'] + '. '
            'Image service and receiver production switching are separate operations.',
        },
    )
    image_tag = 'run-' + ctx['id'] + '-' + ctx['attempt']
    pinned = {
        role: push_image(image_id, 'ghcr.io/' + owner + '/' + packages[role], image_tag)
        for role, image_id in [('receiver', receiver_id), ('renderer', renderer_id)]
    }
    for image in pinned.values():
        tag_image(image, tag)
    for package in packages.values():
        ensure_public(repository, repo['owner']['type'], package, ctx['id'] + '-' + ctx['attempt'])
    require(
        verify_bundle(bundle) == manifest
        and verify_public(public) == evidence
        and verify_public(renderer_public) == renderer_evidence,
        'Candidate or public evidence changed during upload',
    )
    receipt = {
        'schema_version': 2,
        'version': manifest['candidate_version'],
        'release_tag': tag,
        'platform': RELEASE_PLATFORM,
        'platforms': dict(PLATFORMS),
        'source_commit': ctx['sha'],
        'candidate_manifest_sha256': manifest['manifest_sha256'],
        'run': {key: ctx[key] for key in ('repository', 'id', 'attempt')},
        'images': pinned,
    }
    validate_receipt(receipt, (bundle / 'candidate-manifest.json').read_bytes())
    with tempfile.TemporaryDirectory(prefix='shirasu-release-metadata-') as directory:
        receipt_file = Path(directory) / 'release.json'
        receipt_file.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
        archives = []
        for source, name in (
            (public, 'public-verification.tar.gz'),
            (renderer_public, 'public-verification-amd64.tar.gz'),
        ):
            archives.append(Path(directory) / name)
            with tarfile.open(archives[-1], 'w:gz') as output:
                # verify_public has already checked all files, links and hashes.
                for path in sorted(source.rglob('*')):
                    if path.is_file():
                        output.add(path, arcname=path.relative_to(source).as_posix(), recursive=False)
        run(
            [
                'gh',
                'release',
                'upload',
                tag,
                '--repo',
                repository,
                str(receipt_file),
                str(public / 'candidate-manifest.json'),
                *map(str, archives),
            ]
        )
    api('repos/' + repository + '/releases/' + str(draft['id']), method='PATCH', body={'draft': False})
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-root', required=True, type=Path)
    parser.add_argument('--receiver-image', required=True)
    parser.add_argument('--renderer-image', required=True)
    parser.add_argument('--release-tag', help='New distribution tag; must match a tag-push event')
    args = parser.parse_args(argv)
    try:
        receipt = publish(args.check_root, args.receiver_image, args.renderer_image, release_tag=args.release_tag)
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with Path(output).open('a', encoding='utf-8') as stream:
                stream.write('release_tag=' + receipt['release_tag'] + '\n')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print('CI release failed: ' + str(error), file=sys.stderr)
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
