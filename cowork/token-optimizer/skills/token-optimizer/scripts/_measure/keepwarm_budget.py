"""Keep-warm's default state, its daily dollar limit, and the one line shown before it can ping."""
import json
import math

# Smallest whole dollar at or above the 95th percentile of rolling 24-hour ping cost in a
# 30-day replay of one heavy install. The rule was fixed before the replay ran.
DEFAULT_DAILY_USD = 3.0
LIMIT_KEY = 'keepwarm_daily_usd'
NOTICE_KEY = 'keepwarm_notice_usd'
CONSENTS = (None, 'unasked', 'asked', 'declined', 'enabled')
KNOWN_ENV = ('', '0', '1', 'true', 'false', 'on', 'off', 'yes', 'no')
SWITCHES = ('TOKEN_OPTIMIZER_KEEPWARM', 'TOKEN_OPTIMIZER_KEEPWARM_DISABLE',
            'TOKEN_OPTIMIZER_KEEPWARM_ALLOW_LLM_PING')
HEADLESS_SWITCH = 'TOKEN_OPTIMIZER_KEEPWARM_HEADLESS'
# Any of these can send a session to metered billing.
DOLLAR_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
              'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'ANTHROPIC_BEDROCK_BASE_URL',
              'ANTHROPIC_VERTEX_BASE_URL', 'ANTHROPIC_FOUNDRY_BASE_URL')
MANAGED = ('/Library/Application Support/ClaudeCode/managed-settings.json',
           '/etc/claude-code/managed-settings.json', 'C:/Program Files/ClaudeCode/managed-settings.json')


def _amount(value):
    return type(value) in (int, float) and 0 <= value <= 1e9


def settings_known(facade):
    """False when the saved settings cannot be read or hold a keep-warm value we do not know."""
    try:
        if not isinstance(json.loads(facade.CONFIG_PATH.read_text(encoding='utf-8')), dict):
            return False
    except FileNotFoundError:
        if facade.CONFIG_PATH.is_symlink():
            return False
    except (OSError, ValueError, RecursionError):
        return False

    def saved(key):
        return facade._read_config_flag(key, None)
    limit, consent = saved(LIMIT_KEY), saved('keepwarm_consent')
    return (all(value is None or type(value) is bool for value in (saved('keepwarm_auto'), saved('v5_keepwarm')))
            and (consent is None or isinstance(consent, str)) and consent in CONSENTS
            and (limit is None or _amount(limit)))


def limit_known(facade):
    """Only an absent limit means the default: any saved value must be a valid amount, null included."""
    value = facade._read_config_flag(LIMIT_KEY, DEFAULT_DAILY_USD)
    return _amount(value)


def env_known(env, *, headless):
    switches = SWITCHES + ((HEADLESS_SWITCH,) if headless else ())
    return all(str(env.get(name, '')).strip().lower() in KNOWN_ENV for name in switches)


def _settings_bill_dollars(path):
    """A settings file that names a key or a provider, or that we cannot read."""
    try:
        if not path.exists() and not path.is_symlink():
            return False
        data = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None
        extra = data.get('env') or {}
        return bool(data.get('apiKeyHelper')) or any(str(extra.get(name) or '').strip() for name in DOLLAR_ENV)
    except (OSError, ValueError, AttributeError, RecursionError):
        return True


def _project_settings(facade, cwd):
    folder = facade.Path(cwd)
    parents = [folder, *folder.parents]
    root = next((n for n, item in enumerate(parents) if (item / '.git').exists()), 0)
    return [item / '.claude' / name for item in parents[:root + 1] for name in ('settings.json', 'settings.local.json')]


def bills_dollars(facade, env, cwd=None):
    """True unless a Claude subscription is proven. An answer we cannot get counts as dollars."""
    try:
        if (any(str(env.get(name) or '').strip() for name in DOLLAR_ENV)
                or facade.keepwarm_billing_mode(env=env) != 'subscription'
                or facade._keepwarm_json_says_api(facade._keepwarm_default_claude_json_path()) != 'subscription'):
            return True
        files = [facade.CLAUDE_DIR / 'settings.json', facade.CLAUDE_DIR / 'settings.local.json',
                 *(facade.Path(name) for name in MANAGED),
                 *_project_settings(facade, cwd or env.get('CLAUDE_PROJECT_DIR') or facade.os.getcwd())]
        return any(_settings_bill_dollars(path) for path in files)
    except Exception:
        return True


# A ping asks for a one-word reply, so the reservation covers 4,096 output tokens, not the longest
# answer a model can write: reserving that (128,000) skipped every paid Sonnet and Opus ping at the
# $1 default. The host cannot cap one reply (--max-budget-usd is checked after a request, and a
# smaller output limit changes the thinking settings, which rewrites the cached messages), so a
# reply past this allowance is booked in full and stops automatic pings on API billing for a day
# (overrun below).
OUTPUT_ALLOWANCE_TOKENS = 4_096


def worst_case(facade, tokens, model):
    """A ping that finds no cache: the whole prefix written for an hour, 5% headroom, 1,000 fresh tokens,
    and a realistic reply."""
    return facade._get_model_cost(model, 1000, OUTPUT_ALLOWANCE_TOKENS, 0, tokens * 21 // 20,
                                  cache_create_1h=tokens * 21 // 20, cache_create_5m=0, per_request=True)


def daily_limit(facade):
    """Dollars of automatic pings per rolling 24 hours. 0 is off, and so is an unknown value."""
    value = facade._read_config_flag(LIMIT_KEY, None)
    if value is None:
        return DEFAULT_DAILY_USD
    return float(value) if _amount(value) else 0.0


def _cost(value):
    if not _amount(value):
        raise ValueError('unreadable ping cost')
    return float(value)


def _reserved(facade, row):
    """A ping without a receipt counts as a full rewrite of its prefix."""
    costs = [_cost(row['est_cost_usd'])]
    snapshot = row.get('snapshot')
    if isinstance(snapshot, dict) and snapshot.get('model') and snapshot.get('prefix'):
        costs.append(facade._get_model_cost(snapshot['model'], 1000, 0, 0, snapshot['prefix'],
                                            cache_create_1h=snapshot['prefix'], cache_create_5m=0, per_request=True))
    return max(costs)


def spent(facade, rows, now):
    """Dollars of automatic pings in the last 24 hours. Raises when a ping's cost is not readable."""
    from .keepwarm_auto import DAY, _attempt_id, _auto_rows

    cancelled = {_attempt_id(row) for row in rows if row.get('status') == 'cancelled'}
    reserved, settled, latest = {}, {}, {}
    for row in _auto_rows(rows):
        ident = _attempt_id(row)
        if ident in cancelled or row.get('status') not in ('firing', 'ok', 'error', 'timeout', 'unproved'):
            continue
        # Two windows: a receipt inside the last day can settle an earlier reservation.
        if float(row['ts']) < now - 2 * DAY:
            continue
        latest[ident] = max(latest.get(ident, 0.0), float(row['ts']))
        if 'cost_usd' in row:
            settled[ident] = max(settled.get(ident, 0.0), _cost(row['cost_usd']))
        elif row['status'] == 'firing':
            reserved[ident] = max(reserved.get(ident, 0.0), _reserved(facade, row))
    total = 0.0
    for ident, stamp in latest.items():
        # No upper bound: a row ahead of the clock was spent too.
        if stamp >= now - DAY:
            # A receipt of zero is not a price: the reservation keeps counting.
            total += settled.get(ident) or reserved[ident]
    return total


def overrun(rows, now):
    """True when a receipt in the last 24 hours came in above its reservation, on API billing.

    A subscription pays no dollars and its reservation is the plain read price, which any reply
    passes, so plan pings never count here. Rows from before the lane was recorded do count."""
    from .keepwarm_auto import DAY, _attempt_id, _auto_rows

    cancelled = {_attempt_id(row) for row in rows if row.get('status') == 'cancelled'}
    reserved, plan, receipts = {}, set(), {}
    recent = {_attempt_id(row) for row in _auto_rows(rows)
              if row.get('status') != 'firing' and 'cost_usd' in row and float(row['ts']) >= now - DAY}
    for row in _auto_rows(rows):
        ident = _attempt_id(row)
        # An old reservation is read only to settle a recent receipt.
        if ident in cancelled or ident not in recent:
            continue
        if row.get('status') == 'firing':
            reserved[ident] = max(reserved.get(ident, 0.0), _cost(row['est_cost_usd']))
            if row.get('dollars') is False:
                plan.add(ident)
        elif 'cost_usd' in row and float(row['ts']) >= now - DAY:
            receipts[ident] = max(receipts.get(ident, 0.0), _cost(row['cost_usd']))
    return any(ident in reserved and ident not in plan and cost > reserved[ident]
               for ident, cost in receipts.items())


# Longer than a headless ping (180 s) or a fork in the mod (120 s) is waited for.
IN_FLIGHT_S = 600


def in_flight(rows, now):
    """True while a paid ping of any session has no receipt yet, for at most IN_FLIGHT_S.

    Two replies out together could both pass their reservations, so paid pings go one at a time.
    An outcome without a cost is not a receipt: that reply may still be running."""
    from .keepwarm_auto import _attempt_id, _auto_rows
    rows = _auto_rows(rows)
    done = {_attempt_id(row) for row in rows if 'cost_usd' in row or row.get('status') == 'cancelled'}
    return any(row.get('status') == 'firing' and row.get('dollars') is not False
               and float(row['ts']) > now - IN_FLIGHT_S and _attempt_id(row) not in done for row in rows)


def left(facade, rows, now):
    return max(0.0, daily_limit(facade) - spent(facade, rows, now))


def unanswered(facade):
    """Nobody has said yes or no. 'asked' is a question without an answer."""
    return (type(facade._read_config_flag('keepwarm_auto', None)) is not bool
            and facade.keepwarm_consent() not in ('enabled', 'declined'))


def _notice_seen(facade):
    told = facade._read_config_flag(NOTICE_KEY, None)
    return _amount(told) and told >= DEFAULT_DAILY_USD


def default_blocked(facade, heed_reset=True):
    """Why the on-by-default state does not apply yet, or None when it does."""
    if facade.detect_runtime() != 'claude' or facade._remote_lean_profile():
        return 'platform-gap'
    if heed_reset and facade._read_config_flag('enterprise_consent_shown', None) is False:
        return 'consent-declined'  # `consent --reset` holds until `consent --grant`
    return None if _notice_seen(facade) else 'notice-needed'


def notice_text(facade):
    return ('[Token Optimizer] Keep-warm is on: it refreshes paused sessions before their cache expires. '
            f'API billing: a ${daily_limit(facade):.2f} rolling 24-hour budget, checked before each ping; an in-flight reply can run past it, after which automatic pings pause for 24 hours. '
            'Subscription: it uses plan allowance, not dollars. '
            f'Turn it off: {facade._measure_cli()} keepwarm-decide set off')


def notice(facade, hook_input, env=None, owner=None):
    """The line to show at this session start, or None. Only a person at a terminal counts as a reader."""
    from . import keepwarm_safety
    env = facade.os.environ if env is None else env
    try:
        if (env.get('PYTEST_CURRENT_TEST') or env.get(facade._KEEPWARM_PING_ENV)
                or hook_input.get('source') not in ('startup', 'resume')
                or 'agent_id' in hook_input
                or not settings_known(facade) or not limit_known(facade) or not env_known(env, headless=False) or not unanswered(facade) or daily_limit(facade) <= 0
                or facade._keepwarm_llm_ping_disabled(env)
                or default_blocked(facade) != 'notice-needed'
                or facade.keepwarm_tripwire_mode() == 'off'):
            return None
        return notice_text(facade) if (owner or keepwarm_safety.find_owner)() else None
    except Exception:
        return None


def mark_noticed(facade):
    """Saved only after the line went out. A lost write shows it again and pings nothing."""
    facade._write_config_flag(NOTICE_KEY, DEFAULT_DAILY_USD)


def emit(facade, text, write):
    """Print what `write` prints, and count the line as seen only when it went out."""
    import io
    from contextlib import redirect_stdout
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        write()
    out = buffer.getvalue()
    try:
        print(out, end='', flush=True)
        if text in json.loads(out)['systemMessage']:
            mark_noticed(facade)
    except (OSError, ValueError, KeyError, TypeError):
        pass


def set_limit(facade, text):
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not _amount(value):
        print('The daily limit must be a number of dollars, 0 or more. Nothing changed.')
        return 1
    facade._write_config_flag(LIMIT_KEY, value)
    if facade._read_config_flag(LIMIT_KEY, None) != value:
        print('The daily limit was not saved. Try again.')
        return 1
    print(f'API billing: automatic keep-warm is checked against ${value:.2f} per rolling 24 hours before each ping; an in-flight reply can run past it, after which automatic pings pause for 24 hours. Subscription: it uses plan allowance, not dollars.'
          if value else 'Automatic keep-warm is off in session and headless: its daily limit is $0.')
    return 0
