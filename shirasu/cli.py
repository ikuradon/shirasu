"""Receive QZSS reports and deliver them through a durable Nostr outbox."""

import argparse
import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
import json
import logging
import os
import sys
import time

from shirasu import service
from shirasu.backup import create_backup, verify_backup
from shirasu.common import clean_text, state_path
from shirasu.health import healthy
from shirasu.inspection import (
    format_backup,
    format_event,
    format_history,
    format_status,
    prepare_event,
    prepare_history,
)
from shirasu.outbox import event_id_prefix, read_event, read_history, read_status
from shirasu.preview import preview_stream


def show_id(value):
    try:
        return event_id_prefix(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def backup_path(value):
    if not value:
        raise argparse.ArgumentTypeError('バックアップのファイルパスを指定してください')
    return value


def received_at(value):
    try:
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if timestamp.utcoffset() is None:
            raise ValueError('timezone is required')
        return timestamp.astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise argparse.ArgumentTypeError(
            'use an ISO 8601 date/time with a timezone, e.g. 2026-11-08T12:00:00+09:00'
        ) from error


def input_error_text(error):
    # Unlike clean_text, a non-space control character is dropped, not spaced.
    return ''.join(char for char in ' '.join(str(error).split()) if char.isprintable())


def run_preview(args):
    timestamp = args.received_at or datetime.now(UTC)
    total = dict(decoded=0, shown=0, ignored=0, errors=0)
    for filename in args.preview:
        try:
            # Standard input belongs to the caller; only close files opened here.
            with nullcontext(sys.stdin.buffer) if filename == '-' else open(filename, 'rb') as stream:
                counts = preview_stream(
                    stream,
                    input_format=args.input_format or 'nmea',
                    received_at=timestamp,
                    message_formatter=service.report_message,
                    report_filter=service.is_publishable,
                    stdout=sys.stdout,
                    stderr=sys.stderr,
                    source_name=filename,
                )
            for name in total:
                total[name] += counts[name]
        except (OSError, ValueError) as error:
            total['errors'] += 1
            print(f'入力を読み取れません: {input_error_text(error)}', file=sys.stderr)
    print(
        f'プレビュー: 読取 {total["decoded"]}件 / 表示 {total["shown"]}件 / '
        f'除外 {total["ignored"]}件 / エラー {total["errors"]}件',
        file=sys.stderr,
    )
    if not total['decoded']:
        print('通報データが見つかりません。入力ファイルと --input-format を確認してください。', file=sys.stderr)
    return 1 if total['errors'] or not total['decoded'] else 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--status', action='store_true', help='print saved runtime state (default: JSON)')
    group.add_argument('--health', action='store_true', help='exit successfully only when healthy')
    group.add_argument('--history', action='store_true', help='list saved delivery history (default: text)')
    group.add_argument(
        '--show',
        type=show_id,
        metavar='EVENT_ID',
        help='show a saved event by its ID or unique 12+ character prefix (default: text)',
    )
    group.add_argument(
        '--preview', nargs='+', metavar='FILE', help='preview reports from files; use - for standard input'
    )
    group.add_argument(
        '--backup',
        type=backup_path,
        metavar='FILE',
        help='create and validate a consistent state backup without overwriting FILE',
    )
    group.add_argument(
        '--check-settings',
        action='store_true',
        help='print the settings the receiver would use, with keys as fingerprints only',
    )
    group.add_argument(
        '--create-channel',
        action='store_true',
        help='create the NIP-28 channel once (kind 40) and print its ID for SHIRASU_CHANNEL_ID',
    )
    group.add_argument(
        '--verify-backup',
        type=backup_path,
        metavar='FILE',
        help='validate a standalone state backup without changing it',
    )
    parser.add_argument(
        '--dry-run', action='store_true', help='with --create-channel: print the signed event without sending it'
    )
    parser.add_argument('--format', choices=('text', 'json'), help='output format for inspection and backup commands')
    parser.add_argument(
        '--state',
        choices=('pending', 'sent', 'expired', 'rejected', 'corrupt'),
        help='filter --history by delivery state',
    )
    parser.add_argument('--limit', type=int, help='maximum history rows (default: 20, maximum: 1000)')
    parser.add_argument('--input-format', choices=('nmea', 'ubx'), help='preview input format (default: nmea)')
    parser.add_argument(
        '--received-at', type=received_at, help='preview reference date/time with timezone (default: current UTC time)'
    )
    return parser


def check_options(parser, args):
    """Refuse option combinations before any work; parser.error exits with status 2."""
    if args.format and not (
        args.status or args.history or args.show or args.backup is not None or args.verify_backup is not None
    ):
        parser.error('--format requires --status, --history, --show, --backup or --verify-backup')
    if (args.state is not None or args.limit is not None) and not args.history:
        parser.error('--state and --limit require --history')
    if args.limit is not None and not 1 <= args.limit <= 1000:
        parser.error('--limit must be between 1 and 1000')
    if (args.input_format is not None or args.received_at is not None) and not args.preview:
        parser.error('--input-format and --received-at require --preview')
    if args.dry_run and not args.create_channel:
        parser.error('--dry-run requires --create-channel')
    if args.preview and args.preview.count('-') > 1:
        parser.error('standard input (-) can only be used once')


def run_backup(args):
    created = args.backup is not None
    try:
        summary = create_backup(state_path(), args.backup) if created else verify_backup(args.verify_backup)
        if args.format == 'json':
            print(json.dumps(summary, ensure_ascii=True, indent=2))
        else:
            print(format_backup(summary, created=created))
        return 0
    except Exception as error:
        operation = '作成' if created else '検証'
        print(f'バックアップを{operation}できません: {clean_text(error)}', file=sys.stderr)
        return 1


def show_event(path, args):
    detail = prepare_event(read_event(path, args.show))
    if args.format == 'json':
        # Preserve stored content exactly, escaping terminal controls.
        print(json.dumps(detail, ensure_ascii=True, indent=2))
    else:
        print(format_event(detail))
    return 0


def show_history(path, args):
    history = prepare_history(read_history(path, state=args.state, limit=args.limit or 20))
    if args.format == 'json':
        print(json.dumps(history, ensure_ascii=False, indent=2))
    else:
        print(format_history(history))
    return 0


def show_status(path, args):
    """Print --status (exit 0 once the state is read) or check --health (exit 1 when unhealthy)."""
    now = time.time()
    snapshot = read_status(path, now=now)
    ok = healthy(snapshot, now)
    if args.status:
        snapshot = dict(snapshot, healthy=ok)
        if args.format == 'text':
            print(format_status(snapshot, now))
        else:
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0 if args.status or ok else 1


def run_inspection(args):
    # Inspection commands never load config, start workers, or maintain state.
    try:
        path = state_path()
        if args.show:
            return show_event(path, args)
        if args.history:
            return show_history(path, args)
        return show_status(path, args)
    except Exception as error:
        print(f'保存状態を読み取れません: {error}', file=sys.stderr)
        return 1


def check_settings():
    try:
        lines = service.settings_fingerprint(service.Settings.load())
    except Exception as error:
        print(f'設定を読み取れません: {clean_text(error)}', file=sys.stderr)
        return 1
    print('\n'.join(lines))
    return 0


def create_channel(args):
    """Print the new channel's ID (or, with --dry-run, its unsent signed event) and nothing else."""
    try:
        settings = service.Settings.load()
    except Exception as error:
        print(f'設定を読み取れません: {clean_text(error)}', file=sys.stderr)
        return 1
    try:
        event = asyncio.run(service.create_channel(settings, send=not args.dry_run))
    except service.ChannelCreationError as error:
        print(f'チャンネルを作成できません: {clean_text(error)}', file=sys.stderr)
        return 1
    except Exception as error:
        # Other messages may quote a setting (a relay URL with credentials): show the type only.
        print(f'チャンネルを作成できません: {type(error).__name__}', file=sys.stderr)
        return 1
    print(event.as_json() if args.dry_run else event.id().to_hex())
    return 0


def run_receiver():
    try:
        # Settings (and the deprecated config.py) are read only to run the
        # receiver; the inspection, preview and backup commands work without them.
        asyncio.run(service.run(service.Settings.load()))
        return 0
    except Exception:
        service.logger.exception('Shirasu stopped with an error')
        return 1


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    check_options(parser, args)
    logging.basicConfig(
        level=os.environ.get('SHIRASU_LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(name)s %(message)s'
    )
    if args.backup is not None or args.verify_backup is not None:
        return run_backup(args)
    if args.preview:
        return run_preview(args)
    if args.check_settings:
        return check_settings()
    if args.create_channel:
        return create_channel(args)
    if args.status or args.health or args.history or args.show:
        return run_inspection(args)
    return run_receiver()
