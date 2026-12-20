"""Require approval of the exact dry-run inventory at the command boundary."""
import argparse
import hashlib
import hmac
import json
from pathlib import Path


def parse(args):
    parser = argparse.ArgumentParser(prog='measure.py kill-stale', allow_abbrev=False)
    parser.add_argument('--hours', type=int, default=12)
    parser.add_argument('--include-orphans', action='store_true')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true')
    action.add_argument('--confirm')
    tail = args[1:] if args[:1] == ['kill-stale'] else args
    flags = [arg.split('=', 1)[0] for arg in tail if arg.startswith('--')]
    if len(flags) != len(set(flags)):
        parser.error('Repeated option.')
    options = parser.parse_args(tail)
    if options.hours < 1:
        parser.error('--hours must be >= 1')
    return options


def run(facade, args):
    options = parse(args)
    if not options.dry_run and not options.confirm:
        print('Preview with --dry-run first. Approval requires --confirm TOKEN.')
        return 2
    if facade.detect_runtime() != 'claude':
        print('Session termination is available only in Claude Code.')
        return 1
    ok = facade.kill_stale_sessions(options.hours, options.dry_run, options.include_orphans,
                                    confirmation=options.confirm)
    return int(ok is False)


def approved(facade, sessions, hours, orphans, preview, confirmation):
    """Include immutable process attributes, never increasing elapsed time."""
    if not sessions or any(s.get('started') in (None, '', 'unknown') for s in sessions):
        print('Unverified process start time. No approval issued.')
        return False
    fields = ('pid', 'started', 'identity', 'identity_source', 'uid', 'command')
    identities = [[s.get(k) for k in fields] for s in sorted(sessions, key=lambda row: row['pid'])]
    payload = [facade.detect_runtime(), str(facade.CLAUDE_DIR.resolve()), str(Path.cwd()),
               hours, orphans, identities]
    token = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if preview:
        print('  To approve this exact list, replace --dry-run with --confirm ' + token)
        return True
    if not confirmation or not hmac.compare_digest(token.encode(), confirmation.encode()):
        print('Session list or identity changed. Preview again. Nothing terminated.')
        return False
    return True
