"""The plain layout's since-install card said the total "will grow" while sessions
are still being counted. Our own cost is counted there too, so it can also fall."""
from test_savings_story_render import base, render_savings


def test_the_unfinished_total_does_not_promise_to_grow():
    s = base()
    s['since_install']['all_in'].update(remeasuring=True, costs_pending=True, remeasuring_sessions=12)
    html = str(render_savings(s, with_story=False))
    assert 'Updating older history (12 sessions left)' in html
    assert 'This total can still go up or down.' in html
    assert 'will grow' not in html
