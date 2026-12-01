"""Routing in a shorter window can exceed a longer one only when the older days cost more; the screen then says so.

Every window is the same signed sum (starting mix cost minus actual cost), floored at zero for the dollar shown.
Invented numbers: 7 days net 0.81, 30 days net 0.01, since install net -0.55, so the older days cost 1.36 more than
the week gained. No dollar shown changes because of these notes.
"""
import pytest

from test_pilot_report_consistency import _dashboard_payload, _install_marker, _since_install, _wire_dashboard, load_measure  # noqa: F401
from test_savings_story_render import full, story
from test_since_install_all_in import _install, m  # noqa: F401
from _measure import pilot_report, routing_credit

WHY = 'older days ran costlier models than your starting mix'


def _model_routing(net, realized, evidence='estimated'):
    return {'realized_cost_usd': realized, 'standardized_baseline_cost_usd': 10.0 + net,
            'standardized_actual_cost_usd': 10.0, 'evidence': evidence, 'realized_basis': 'standardized_reference_card'}


def _pilot(monkeypatch, measure, net7=0.81, net=-0.55, **all_in):
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=0.16, routing=max(0.0, net7))
    week['model_routing'] = _model_routing(net7, max(0.0, net7))
    si = _since_install(measured=2.24, estimated=0.0, routing=max(0.0, net or 0), routing_included=True)
    si['all_in'].update({'routing_net_usd': net, 'routing_comparison': routing_credit.comparison(week['model_routing']), **all_in})
    month = _dashboard_payload(30, action_total=0.9, routing=0.01, since=si)
    _wire_dashboard(measure, monkeypatch, week=week, month=month)
    report = pilot_report.collect(measure)
    return report, '\n'.join(pilot_report.render(report))


def test_since_install_carries_the_signed_net_beside_the_floored_dollar(m, monkeypatch):
    _install(m, 120)
    full_ = {'total_cost_usd': 2.24, 'model_routing': dict(_model_routing(-0.55, 0.0), baseline_opus_share=0.35,
                                                           baseline_source='history')}
    monkeypatch.setattr(m, '_get_merged_savings', lambda days=30, since=None: dict(full_))
    monkeypatch.setattr(m, '_counted_cumulative_summary', lambda days=None, **k: {'available': False})
    all_in = m._savings_since_install()['all_in']
    assert all_in['routing_net_usd'] == pytest.approx(-0.55)
    # The floored figures stay as they were: a debit never lowers the total.
    assert all_in['components_usd']['routing_estimated'] == 0.0
    assert all_in['total_usd'] == pytest.approx(2.24)


@pytest.mark.parametrize('evidence', ['pending', 'unavailable'])
def test_an_unread_window_has_no_signed_net(m, monkeypatch, evidence):
    _install(m, 120)
    full_ = {'total_cost_usd': 2.24, 'model_routing': _model_routing(-0.55, 0.0, evidence)}
    monkeypatch.setattr(m, '_get_merged_savings', lambda days=30, since=None: dict(full_))
    monkeypatch.setattr(m, '_counted_cumulative_summary', lambda days=None, **k: {'available': False})
    assert m._savings_since_install()['all_in']['routing_net_usd'] is None


@pytest.mark.parametrize('runtime', ['claude', 'codex'])
def test_the_pilot_report_names_the_cost_of_the_older_days(load_measure, monkeypatch, runtime):
    report, text = _pilot(monkeypatch, load_measure(runtime))
    # 0.81 - (-0.55) = 1.36 of older-day cost; the dollars stay 0.81 and 0.00.
    assert report['split_7d']['routing_usd'] == 0.81 and report['split']['routing_usd'] == 0.0
    assert WHY in text and 'cost $1.36 more' in text and 'shown as $0.00' in text


def test_no_note_when_the_older_days_gained(load_measure, monkeypatch):
    report, text = _pilot(monkeypatch, load_measure(), net7=0.81, net=2.0)
    assert report['split']['routing_usd'] == 2.0 and WHY not in text


def test_no_note_without_a_signed_net(load_measure, monkeypatch):
    _, text = _pilot(monkeypatch, load_measure(), net=None)
    assert WHY not in text


def test_a_window_still_being_read_says_so_instead_of_naming_a_cost(load_measure, monkeypatch):
    report, text = _pilot(monkeypatch, load_measure(), net=None, routing_pending=True, routing_pending_sessions=3)
    assert report['split']['routing_usd'] == 0.0 and WHY not in text
    assert 'older sessions are still being re-read' in text


def test_the_report_still_fits_in_twelve_lines(load_measure, monkeypatch):
    report, _ = _pilot(monkeypatch, load_measure())
    assert len(pilot_report.render(report)) <= 12


def _page(net30, net_all, routing_all, **all_in):
    s = full()
    s['model_routing'].update(_model_routing(net30, max(0.0, net30)))
    ai = s['since_install']['all_in']
    ai.setdefault('components_usd', {}).update(routing_estimated=routing_all, routing_measured=0)
    ai.update({'routing_net_usd': net_all, 'routing_comparison': routing_credit.comparison(s['model_routing']), **all_in})
    s.update(routing_credit.with_note(s['since_install'], s, 30))
    return story({'savings': s})


@pytest.mark.parametrize('change', [{'premium_models': ['fable']}, {'baseline_source': 'snapshot'},
                                    {'baseline_opus_share': 0.5}, {'baseline_reference_priced': ['opus']}])
def test_windows_compared_on_different_models_claim_no_cost(change):
    short = _model_routing(0.81, 0.81)
    all_in = {'routing_net_usd': -0.55, 'routing_comparison': routing_credit.comparison(dict(short, **change))}
    note = routing_credit.window_note(short, 7, all_in, 40, 0.0)
    assert 'compare different models' in note and WHY not in note


# 7 days covers 8 dates, so an install 7 days old is the shorter of the two.
@pytest.mark.parametrize('installed, nested', [(3, False), (7, False), (8, True), (40, True)])
def test_a_week_that_starts_before_the_install_claims_no_cost(installed, nested):
    short = _model_routing(0.81, 0.81)
    all_in = {'routing_net_usd': -0.55, 'routing_comparison': routing_credit.comparison(short)}
    note = routing_credit.window_note(short, 7, all_in, installed, 0.0)
    assert (WHY in note) is nested and ('before the install date' in note) is not nested


@pytest.mark.parametrize('days', [7, 30, None])
def test_the_page_payload_carries_the_note(m, monkeypatch, days):
    _install(m, 120)
    short = _model_routing(0.81, 0.81)
    long_ = dict(_model_routing(-0.55, 0.0), baseline_opus_share=0.35, baseline_source='history')
    short.update(baseline_opus_share=0.35, baseline_source='history')
    monkeypatch.setattr(m, '_get_merged_savings', lambda days=None, since=None: {
        'total_cost_usd': 2.24, 'model_routing': dict(long_ if (days or 0) > 30 else short)})  # since install is 121 days
    monkeypatch.setattr(m, '_counted_cumulative_summary', lambda days=None, **k: {'available': False})
    data = m._dashboard_savings_data(days=days)
    assert data['since_install']['all_in']['routing_net_usd'] == pytest.approx(-0.55)
    # 0.81 - (-0.55) = 1.36
    assert WHY in data['routing_window_note'] and 'cost $1.36 more' in data['routing_window_note']


def test_a_total_that_leaves_routing_out_says_so():
    out = _page(12.0, 20.0, 0.0)
    assert 'leaves routing out here' in out and WHY not in out


def test_the_fold_names_the_cost_when_since_install_routing_is_below_the_month():
    # 12.00 - 9.50 = 2.50 of older-day cost.
    out = _page(12.0, 9.5, 9.5)
    assert WHY in out and 'cost $2.50 more' in out and 'shown as $0.00' not in out


def test_the_fold_says_a_negative_net_is_shown_as_zero():
    # 12.00 - (-3.00) = 15.00.
    out = _page(12.0, -3.0, 0.0)
    assert WHY in out and 'cost $15.00 more' in out and 'shown as $0.00' in out


@pytest.mark.parametrize('net30, net_all, routing_all, extra', [
    (12.0, 20.0, 20.0, {}), (12.0, None, 0.0, {}), (0.0, -3.0, 0.0, {}), (12.0, -3.0, 0.0, {'routing_pending': True})])
def test_the_fold_is_silent_when_there_is_nothing_to_explain(net30, net_all, routing_all, extra):
    assert WHY not in _page(net30, net_all, routing_all, **extra)
