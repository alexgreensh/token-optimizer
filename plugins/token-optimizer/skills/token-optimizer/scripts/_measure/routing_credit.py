"""Calculate routing credit independently of routing guidance state."""
from datetime import date
from . import _compat, routing_default


def routing_enabled_since(data_dir):
    enabled, _ = routing_default.routing_credit_window(data_dir=data_dir)
    try:
        return date.fromisoformat(enabled).isoformat()
    except (ValueError, TypeError):
        return None


def compute(days=30, since=None):
    f = _compat.facade()
    unrestricted = getattr(f, '_routing_unrestricted', None)
    if unrestricted is None:
        from . import routing_savings
        unrestricted = routing_savings.unrestricted
    return unrestricted(days=days, since=since)


def window_net(routing):
    """Signed routing for a window, before the floor at zero; None when it was not computed."""
    r = routing or {}
    if r.get('evidence') != 'estimated' or r.get('standardized_baseline_cost_usd') is None:
        return None
    return round(float(r['standardized_baseline_cost_usd']) - float(r.get('standardized_actual_cost_usd') or 0), 4)


def not_counted(routing, days):
    """The sentence for a mix that costs more than the starting one, or ''."""
    net = window_net(routing)
    if net is None or round(net, 2) >= 0:
        return ''
    return ('The models you run now cost about $%s more in the last %s than your starting mix would have. '
            'That is your choice of model, so it is not counted here.'
            % (format(-net, ',.2f'), 'day' if days == 1 else '%d days' % (days or 30)))


def comparison(routing):
    """What a window was compared on. Two windows subtract only when these match."""
    r = routing or {}
    basis = r.get('baseline_rate_basis') or {}
    priced = r.get('baseline_reference_priced') or []
    return [r.get('baseline_source'), r.get('baseline_opus_share'), sorted(r.get('premium_models') or []),
            [[f, basis.get(f)] for f in priced]]


def window_note(routing, days, all_in, long_days, shown):
    """Why a shorter window shows more routing than since install, or ''. Changes no figure."""
    short, a = window_net(routing), all_in or {}
    if short is None or round(short, 2) <= round(shown or 0, 2):
        return ''
    if a.get('routing_pending'):
        return 'older sessions are still being re-read, so since install shows no routing yet'
    net = a.get('routing_net_usd')
    if net is None:
        return ''
    # The cutoff day is inside the window, so it spans days + 1 dates.
    if long_days and long_days < days + 1:
        return 'the last %d days start before the install date' % days
    if round(net, 2) > round(shown or 0, 2) and net > 0:
        return 'the since-install total leaves routing out here'
    if comparison(routing) != a.get('routing_comparison'):
        return 'the two windows compare different models, so they do not add up'
    return 'older days ran costlier models than your starting mix and cost $%s more%s' % (
        format(short - net, ',.2f'), '; a negative total is shown as $0.00' if net < 0 else '')


def with_note(si, data, days):
    """The since-install part and the note for the page that shows both windows."""
    all_in = (si or {}).get('all_in') or {}
    shown = (all_in.get('components_usd') or {}).get('routing_estimated')
    return {'since_install': si, 'routing_window_note': window_note(
        (data or {}).get('model_routing'), days or 30, all_in, (si or {}).get('days'), shown)}


def baseline(f):
    """Choose the most specific measured baseline before any stated share."""
    from . import baseline_provenance

    frozen = f._get_baseline_state() or {}
    shares = frozen.get('model_shares') or {}
    stated_frozen = frozen.get('opus_share_source') == 'pretool_baseline'
    window = frozen.get('window') or {}
    coverage = window.get('coverage')
    if not coverage and window.get('start') and window.get('end'):
        coverage = baseline_provenance.window_coverage(
            window['start'], window['end'], baseline_provenance.install_evidence(f))['coverage']
    if shares and not stated_frozen and coverage == 'pre_install':
        return shares, 'frozen_baseline', False, None

    snap = baseline_provenance._read_json(f.SNAPSHOT_DIR / 'snapshot_before.json') or {}
    mix = snap.get('model_mix') or {}
    if mix.get('activity_basis') == 1 and mix.get('shares'):
        return mix['shares'], 'snapshot', False, None

    early = f._earliest_model_mix()
    first = (early or {}).get('first_date')
    install_date = getattr(f, '_install_date', lambda: None)()
    boundary = install_date or str(snap.get('timestamp') or '')[:10] or date.today().isoformat()
    if early and early.get('shares') and (not first or first < boundary):
        return early['shares'], 'history', False, early

    stated = f._pretool_baseline_mix()
    if stated:
        return stated, 'pretool_baseline', True, None
    if shares and stated_frozen:
        return shares, 'frozen_baseline', True, None
    # Last resort: a window from after install already carries Token
    # Optimizer's effect, so it never outranks a pre-install or stated mix.
    # It is still better than no baseline; it is labeled post_install.
    if shares and window.get('end'):
        return shares, 'frozen_baseline', False, None
    return None, None, False, None
