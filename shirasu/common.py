"""Small definitions shared by the receiver, its workers and inspection commands."""

from datetime import timedelta, timezone
import math
import os


JST = timezone(timedelta(hours=9), 'JST')
DEFAULT_STATE_PATH = 'state/shirasu.sqlite3'
DEFAULT_BACKUP_DIR = 'backups/auto'
# How long the typhoon and Nankai collectors wait for the rest of a collection.
DEFAULT_COLLECTION_WAIT_SECONDS = 180


def state_path(environ=None):
    """The delivery database, shared by the receiver, backups, metrics and the CLI."""
    return (os.environ if environ is None else environ).get('SHIRASU_STATE_PATH', DEFAULT_STATE_PATH)


def backup_dir(environ=None):
    """The backup worker's archive and status directory."""
    return (os.environ if environ is None else environ).get('SHIRASU_BACKUP_DIR', DEFAULT_BACKUP_DIR)


def finite_timestamp(value):
    """A real int or float that is finite, as a float; bool is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('A finite timestamp is required')
    return float(value)


def clean_text(value):
    """One line of printable text: relay and OS errors may contain newlines or terminal controls."""
    return ' '.join(''.join(char if char.isprintable() else ' ' for char in str(value)).split())
