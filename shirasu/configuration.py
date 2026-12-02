"""Where the receiver's settings come from: environment variables, secret files and the old config.py.

Each setting is taken from the first of these that gives it:

1. the environment variable (``SHIRASU_RELAY_URLS`` ...); an empty value counts as unset;
2. for a secret, the file named by ``<NAME>_FILE``, then the Docker secret file in /run/secrets;
3. the deprecated ``config.py`` (the old name, such as ``RELAY_URLS``);
4. the default in ``service.Settings``.

Secret values never appear in logs or errors: only their names and where they came from.
"""

import importlib.util
import logging
import os
from pathlib import Path


logger = logging.getLogger(__name__)

# Environment variable -> the name the old config.py used.
LEGACY_NAMES = {
    'SHIRASU_NOSTR_SECRET_KEY': 'SECRET_KEY',
    'SHIRASU_RELAY_URLS': 'RELAY_URLS',
    'SHIRASU_GPSD_HOST': 'GPSD_HOST',
    'SHIRASU_GPSD_PORT': 'GPSD_PORT',
    'SHIRASU_GPSD_READ_TIMEOUT': 'GPSD_READ_TIMEOUT',
    'SHIRASU_RETRY_MAX_AGE_SECONDS': 'RETRY_MAX_AGE_SECONDS',
    'SHIRASU_DEDUP_SECONDS': 'DEDUP_SECONDS',
    'SHIRASU_MAX_PENDING': 'MAX_PENDING',
}
# Secret -> its Docker secret name (a file in the secrets directory).
SECRET_FILES = {
    'SHIRASU_NOSTR_SECRET_KEY': 'shirasu_nsec',
    'SHIRASU_IMAGE_SIGNING_KEY': 'shirasu_image_signing_key',
}
SECRETS_DIR = Path('/run/secrets')
LEGACY_CONFIG = 'config.py'


def legacy_config(path=LEGACY_CONFIG):
    """The old config.py as a module, or None when there is no such file."""
    path = Path(path)
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('config', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        # A syntax error or traceback would quote the failing line, which may hold a key.
        raise ValueError(f'{path} could not be read (check it with python -m py_compile)') from None
    return module


def _read_secret(path, name):
    # The path is not secret; the file's content never reaches a message.
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except UnicodeDecodeError:
        raise ValueError(f'Cannot read {name} from {path}: not UTF-8 text') from None
    except OSError as error:
        raise ValueError(f'Cannot read {name} from {path}: {error.strerror}') from None


def _secret(name, env, secrets_dir):
    if env.get(name):
        return env[name], 'environment'
    if env.get(name + '_FILE'):
        # A file named explicitly must hold the secret: an empty one is a mistake,
        # not a reason to fall back to another key.
        path = env[name + '_FILE']
        value = _read_secret(path, name)
        if not value:
            raise ValueError(f'{name}_FILE names an empty file: {path}')
        return value, path
    path = Path(secrets_dir) / SECRET_FILES[name]
    if path.is_file():
        return _read_secret(path, name), str(path)
    return '', None


def _from_legacy(values, sources, legacy):
    """Fill in what only config.py gives, and warn about every name config.py still sets."""
    from_legacy, overridden = [], []
    for name, old in LEGACY_NAMES.items():
        if legacy is None or not hasattr(legacy, old):
            continue
        if name in sources:
            overridden.append(old)
        else:
            values[name], sources[name] = getattr(legacy, old), LEGACY_CONFIG
            from_legacy.append(old)
    if from_legacy:
        logger.warning('config.py is deprecated: move %s to environment variables or secret files '
                       '(docs/operations.md)', ', '.join(from_legacy))
    if overridden:
        logger.warning('config.py also sets %s; the environment or secret file is used instead',
                       ', '.join(overridden))


def resolve(environ=None, legacy=None, secrets_dir=None):
    """The settings as one mapping of environment-variable names to raw values.

    ``legacy`` is the old config.py module, or None. Values from config.py keep
    their Python type; the others are strings. Unset settings are left out.
    """
    env = os.environ if environ is None else environ
    secrets_dir = SECRETS_DIR if secrets_dir is None else secrets_dir
    values = {name: value for name, value in env.items() if value != ''}
    sources = {name: 'environment' for name in LEGACY_NAMES if name in values}
    for name in SECRET_FILES:
        value, source = _secret(name, env, secrets_dir)
        values.pop(name, None)
        if source and value:
            values[name], sources[name] = value, source
    _from_legacy(values, sources, legacy)
    for name, source in sources.items():
        logger.info('Setting %s from %s', name, source)
    return values


def required(values, name):
    if name not in values:
        hint = f' (or {name}_FILE, or /run/secrets/{SECRET_FILES[name]})' if name in SECRET_FILES else ''
        raise ValueError(f'Set {name}{hint}')
    return values[name]
