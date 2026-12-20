"""Exercise the public confirmation flow with the tests' simulated processes."""
import io
import re
from contextlib import redirect_stdout


def preview_token(measure, **options):
    with redirect_stdout(io.StringIO()) as output:
        result = measure.kill_stale_sessions(dry_run=True, **options)
    match = re.search(r'--confirm ([0-9a-f]{64})', output.getvalue())
    if match:
        assert result is True
        return match.group(1)
    assert not result
    print(output.getvalue(), end='')
    return None


def confirm_stale(measure, **options):
    token = preview_token(measure, **options)
    if token:
        return measure.kill_stale_sessions(confirmation=token, **options)
