"""Reliability, timing, ranking and the daily Top 3 list."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

from collector.models import Opportunity
from shorts.pipeline import Pipeline, IST
from shorts.priority import audience_reach, priority_key
from shorts.scheduler import quiet_until
from shorts.settings import load_shorts_settings
from shorts.script_gen import generate_script, _template_fallback
from test_script_gen import CARD_INTERNSHIP_WITH_STIPEND


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv('OPP_DB_PATH', str(tmp_path / 'data.db'))
    cfg = tmp_path / 'config'
    cfg.mkdir()
    (cfg / 'shorts.yaml').write_text('llm:\n  provider: template\n')
    p = Pipeline(cfg)
    yield p
    p.close()


# ------------------------------------------------------------------ Ollama

def _ok_response(settings):
    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = {'message': {'content': json.dumps(
        _template_fallback(CARD_INTERNSHIP_WITH_STIPEND, settings).to_dict())}}
    return response


def _server_error():
    response = Mock(status_code=500)
    failed = Mock()
    failed.raise_for_status.side_effect = requests.HTTPError('500 Server Error', response=response)
    return failed


def test_transient_ollama_500_is_retried_then_falls_back_to_smaller_model(monkeypatch):
    settings = load_shorts_settings()
    settings['llm'].update(max_retries=4, model='big:8b', fallback_model='small:4b')
    post = Mock(side_effect=[_server_error(), _server_error(), _ok_response(settings)])
    monkeypatch.setattr('requests.post', post)
    monkeypatch.setattr('shorts.script_gen.time.sleep', lambda s: None)
    script = generate_script(CARD_INTERNSHIP_WITH_STIPEND, settings)
    assert script.on_screen.company == 'Google'
    models = [call.kwargs['json']['model'] for call in post.call_args_list]
    assert models == ['big:8b', 'big:8b', 'small:4b']
    # A server error is not the model's fault and must not be fed back as a correction.
    assert 'Server Error' not in post.call_args_list[-1].kwargs['json']['messages'][1]['content']


def test_ollama_timeout_counts_as_transient(monkeypatch):
    settings = load_shorts_settings()
    settings['llm'].update(max_retries=3, fallback_model=None)
    post = Mock(side_effect=[requests.Timeout('slow'), _ok_response(settings)])
    monkeypatch.setattr('requests.post', post)
    monkeypatch.setattr('shorts.script_gen.time.sleep', lambda s: None)
    assert generate_script(CARD_INTERNSHIP_WITH_STIPEND, settings)
    assert post.call_count == 2


def test_ollama_not_running_still_fails_fast(monkeypatch):
    settings = load_shorts_settings()
    settings['llm'].update(max_retries=4)
    post = Mock(side_effect=requests.ConnectionError('refused'))
    monkeypatch.setattr('requests.post', post)
    with pytest.raises(RuntimeError):
        generate_script(CARD_INTERNSHIP_WITH_STIPEND, settings)
    assert post.call_count == 1


# ------------------------------------------------------------------ timing

def _ist(hour, minute=0):
    return datetime(2026, 12, 23, hour, minute, tzinfo=IST)


def test_quiet_hours_hold_uploads_overnight_only():
    settings = {'automation': {'quiet_hours_ist': '01:00-08:00'}}
    assert quiet_until(settings, _ist(4)) == _ist(8)
    assert quiet_until(settings, _ist(1)) == _ist(8)
    assert quiet_until(settings, _ist(8)) is None
    assert quiet_until(settings, _ist(20)) is None
    assert quiet_until({'automation': {}}, _ist(4)) is None


def test_quiet_hours_window_can_cross_midnight():
    settings = {'automation': {'quiet_hours_ist': '23:00-07:00'}}
    assert quiet_until(settings, _ist(23, 30)) == _ist(7) + timedelta(days=1)
    assert quiet_until(settings, _ist(3)) == _ist(7)
    assert quiet_until(settings, _ist(12)) is None


# ------------------------------------------------------------------ ranking

def _row(title, company='Someco', location='Bengaluru', id='x'):
    return {'id': id, 'title': title, 'company': company, 'location': location,
            'stipend_text': 'INR 20,000 per month', 'deadline': None}


def test_campus_only_roles_lose_reach_but_campus_ambassador_does_not():
    assert audience_reach(_row('IIT Delhi - Software Engineering Intern')) == -1
    assert audience_reach(_row('Campus drive 2027 - Analyst')) == -1
    assert audience_reach(_row('Campus Ambassador Internship')) == 0
    assert audience_reach(_row('Data Science Intern', location='Remote')) == 2
    assert audience_reach(_row('Graphic Designer')) == 0


def test_open_remote_tech_role_outranks_a_famous_campus_only_role():
    campus = _row('IIT Delhi - Software Engineering Intern', company='Atlassian', id='a')
    open_role = _row('Full Stack Developer Intern', company='Small Startup', location='Remote', id='b')
    ranked = sorted([campus, open_role], key=priority_key)
    assert ranked[0]['id'] == 'b'


# ------------------------------------------------------------------ daily Top 3

def _seed(pipeline, roles):
    for i, (title, company, location, pay) in enumerate(roles):
        pipeline.db.upsert(Opportunity('greenhouse', 'greenhouse:test', str(i), title, company,
                                       'https://example.com/apply/' + str(i), location=location,
                                       is_india=True, opp_type='internship', stipend_text=pay))


def test_daily_top3_ends_on_the_highest_paid_role(pipeline):
    from shorts.growth.workflow import create_roundup
    _seed(pipeline, [('Software Intern', 'Alpha', 'Remote', 'INR 40,000 per month'),
                     ('Data Intern', 'Beta', 'Remote', 'INR 15,000 per month'),
                     ('Web Developer Intern', 'Gamma', 'Remote', 'INR 25,000 per month')])
    content_id = create_roundup(pipeline)
    assert content_id and content_id.startswith('roundup-')
    assert create_roundup(pipeline) == content_id  # one list per day
    row = pipeline.posts.conn.execute('SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    lines = [l['text'] for l in json.loads(row['script'])['voiceover_lines']]
    assert 'pays the most' in lines[0]
    assert lines[1].startswith('Number 1:') and '15,000' in lines[1]
    assert lines[3].startswith('Number 3:') and '40,000' in lines[3]
    assert len(' '.join(lines).split()) <= 100
    from shorts.growth import content
    assert content.validate_ready(pipeline.posts.conn, row, {})


def test_daily_top3_never_claims_a_top_payer_on_a_tie(pipeline):
    from shorts.growth.workflow import create_roundup
    _seed(pipeline, [('Software Intern', 'Employer ' + str(i), 'India', 'INR 30,000 per month')
                     for i in range(3)])
    content_id = create_roundup(pipeline)
    row = pipeline.posts.conn.execute('SELECT script FROM content_items WHERE id=?', (content_id,)).fetchone()
    assert 'pays the most' not in json.loads(row['script'])['hook']


def test_roundup_runs_every_day_when_configured():
    from shorts.growth.workflow import roundup_weekdays
    assert roundup_weekdays({'growth': {'roundup_weekdays': [0, 1, 2, 3, 4, 5, 6]}}) == set(range(7))
    assert roundup_weekdays({'growth': {'roundup_weekday': 4}}) == {4}


# ------------------------------------------------------------------ alerts

def test_alert_is_rate_limited_per_cause(tmp_path):
    from shorts.alerts import due
    state = tmp_path / 'alert-state.json'
    start = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
    assert due(state, 'youtube-auth', 6, start)
    assert not due(state, 'youtube-auth', 6, start + timedelta(hours=2))
    assert due(state, 'other-cause', 6, start + timedelta(hours=2))
    assert due(state, 'youtube-auth', 6, start + timedelta(hours=7))


def test_spoken_pay_reads_every_listing_format_naturally():
    from shorts.editorial import spoken_pay
    assert spoken_pay('INR 25000-25000 / monthly') == '25000 rupees per month'
    assert spoken_pay('INR 20000-40000 / monthly') == '20000 to 40000 rupees per month'
    assert spoken_pay('\u20b9 15,000 per month') == '15,000 rupees per month'
    assert spoken_pay('Rs. 8,000/month') == '8,000 rupees per month'
    assert spoken_pay('Rs 12000 per month') == '12000 rupees per month'


def test_scene_starts_follow_the_spoken_words():
    from shorts.growth.content import scene_starts
    lines = ['Three paid roles today.', 'Number 1: Data Intern, paying 15,000 rupees.', 'Screenshot this.']
    words = [{'word': w, 'start': i * 0.4, 'end': i * 0.4 + 0.3} for i, w in enumerate(' '.join(lines).split())]
    plan = [{'at': [0, 0]}, {'at': [1, 0]}, {'at': [1, 5]}, {'at': [2, 0]}]
    assert [round(s, 2) for s in scene_starts(plan, lines, words)] == [0.0, 1.6, 3.6, 4.4]
    assert scene_starts(plan, lines, words[:5]) is None  # cannot align, so caller keeps defaults
    assert scene_starts([{}, {'at': [1, 0]}], lines, words) is None


def test_listing_scenes_cut_on_their_own_sentence():
    from shorts.pipeline import scene_starts
    lines = ['A b c.', 'D e.', 'F g h.', 'Tip one two.', 'Ask me.', 'Copy the link.']
    words = [{'start': float(i)} for i in range(16)]
    assert scene_starts(lines, words) == [0.0, 3.0, 5.0, 8.0, 11.0]
    assert scene_starts(lines, words[:-1]) is None
    assert scene_starts(lines[:3], words[:8]) is None


def test_word_times_come_from_the_voice_engine():
    from shorts.tts import align_tokens
    text = 'Pays 15,000 rupees. Apply now'
    tokens = [['Pays', 0.2, 0.5], ['15,000', 0.5, 1.4], ['rupees', 1.4, 1.8], ['.', 1.8, 2.3],
              ['Apply', 2.4, 2.7], ['now', 2.7, 3.0]]
    timed = align_tokens(text, tokens, 3.2)
    assert [t['word'] for t in timed] == text.split()
    assert [t['start'] for t in timed] == [0.2, 0.5, 1.4, 2.4, 2.7]
    assert timed[2]['end'] == 1.8  # The pause after a full stop is not part of the word.
    assert align_tokens(text, tokens[:2], 3.2) is None


def test_full_queue_still_publishes_a_ready_video(pipeline, monkeypatch):
    """Regression: eight ready videos once blocked every upload, including their own."""
    from unittest.mock import Mock
    from shorts.scheduler import run_automatic
    from shorts.models import PostRecord
    _seed(pipeline, [('Software Intern', 'Alpha', 'Remote', 'INR 40,000 per month'),
                     ('Data Intern', 'Beta', 'Remote', 'INR 15,000 per month')])
    ready = next(r for r in pipeline.db.list(status=None, limit=9) if r['company'] == 'Beta')
    pipeline.posts.upsert(PostRecord(ready['id'], '{}', status='ready'))
    pipeline.settings['automation'].update(enabled=True, publishing_mode='immediate', max_ready_backlog=1,
                                           quiet_hours_ist='', min_upload_interval_minutes=0)
    pipeline.settings['llm']['provider'] = 'template'
    monkeypatch.setattr('shorts.upload.youtube_service', Mock())
    monkeypatch.setattr('shorts.upload.reconcile_pending', Mock(return_value=[]))
    build, upload = Mock(), Mock(return_value='yt1')
    monkeypatch.setattr(pipeline, 'build', build)
    monkeypatch.setattr(pipeline, 'upload', upload)
    result = run_automatic(pipeline, {'generated': [], 'uploaded': [], 'errors': []}, upload=True)
    assert result['uploaded'] == ['yt1']
    # Only the waiting video is touched; a full queue still starts nothing new.
    build.assert_called_once_with(ready['id'])


def test_one_employer_cannot_fill_the_queue(pipeline, monkeypatch):
    from unittest.mock import Mock
    from shorts.scheduler import run_automatic
    from shorts.models import PostRecord
    _seed(pipeline, [('Role A', 'Paytm', 'Noida', ''), ('Role B', 'Paytm Payments', 'Noida', ''),
                     ('Data Intern', 'Beta', 'Remote', 'INR 15,000 per month')])
    for row in pipeline.db.list(status=None, limit=9):
        if row['company'].startswith('Paytm'):
            pipeline.posts.upsert(PostRecord(row['id'], '{}', status='ready'))
    pipeline.settings['growth'] = {'enabled': True, 'diversity': {'company_hours': 72, 'role_hours': 72}}
    pipeline.settings['automation'].update(enabled=True, publishing_mode='immediate', max_ready_backlog=2,
                                           quiet_hours_ist='', min_upload_interval_minutes=0)
    pipeline.settings['llm']['provider'] = 'template'
    build = Mock()
    monkeypatch.setattr(pipeline, 'build', build)
    result = run_automatic(pipeline, {'generated': [], 'uploaded': [], 'errors': []}, upload=False)
    assert result['ready_backlog'] == 1
    assert 'Beta' in {pipeline.db.get(c.args[0])['company'] for c in build.call_args_list}


def test_news_headline_emphasis_is_the_product_name():
    from shorts.growth.technews import emphasis
    assert emphasis('GPT-Live-1.2 with full-duplex video') == 'GPT-Live-1.2'
    assert emphasis('Gemini 4 Hydrogen') == 'Gemini 4'
    assert emphasis('Tool Retrieval in the Gemini API') == 'Tool Retrieval'


def test_top_pay_claim_needs_the_highest_ceiling_too(pipeline):
    from shorts.growth.workflow import create_roundup
    _seed(pipeline, [('Software Intern', 'Alpha', 'Remote', 'INR 10,000-50,000 per month'),
                     ('Data Intern', 'Beta', 'Remote', 'INR 15,000 per month'),
                     ('Web Developer Intern', 'Gamma', 'Remote', 'INR 20,000 per month')])
    row = pipeline.posts.conn.execute('SELECT script FROM content_items WHERE id=?', (create_roundup(pipeline),)).fetchone()
    assert 'pays the most' not in json.loads(row['script'])['hook']


# ------------------------------------------------------------------ playbooks

def test_playbooks_are_complete_and_make_no_numeric_claims():
    import re
    from shorts.growth.playbooks import library, compose
    entries = library()
    assert len(entries) >= 8 and len({e['id'] for e in entries}) == len(entries)
    for entry in entries:
        script, scenes = compose(entry)
        assert len(script.title) <= 100
        assert 40 <= len(' '.join(l.text for l in script.voiceover_lines).split()) <= 90, entry['id']
        assert not re.search(r'%|per ?cent|\bstudies\b|recruiters (?:spend|reject)', json.dumps(entry), re.I)
        assert all(s['at'][0] < len(script.voiceover_lines) for s in scenes)
        assert scenes[-1]['rows'] == [s['show'] for s in entry['steps']]


def test_playbook_is_drafted_once_and_rejects_edits(pipeline):
    from shorts.growth import playbooks, content
    pipeline.settings['growth'] = {'enabled': True, 'playbooks': {'enabled': True}}
    content_id = playbooks.create(pipeline)
    assert content_id and playbooks.create(pipeline) is None  # one waits at a time
    conn = pipeline.posts.conn
    fetch = lambda: conn.execute('SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    assert content.validate_ready(conn, fetch(), {})
    script = json.loads(fetch()['script'])
    script['title'] = 'Guaranteed job in 7 days'
    conn.execute('UPDATE content_items SET script=? WHERE id=?', (json.dumps(script), content_id))
    with pytest.raises(ValueError, match='Playbook script changed'):
        content.validate_ready(conn, fetch(), {})


def test_application_tip_matches_whole_words_only():
    from shorts.editorial import application_tip
    assert 'design choices' not in application_tip('Talent Acquisition Intern')  # "acq-ui-sition"
    assert 'design choices' in application_tip('UI Intern')


def test_news_is_ranked_by_what_students_care_about():
    from shorts.growth.technews import interest
    free = {'title': 'Gemini is now free for students in India', 'summary': ''}
    dull = {'title': 'New governance controls for enterprise customers', 'summary': ''}
    assert interest(free) > interest(dull)


def test_display_pay_is_compact_on_screen():
    from shorts.editorial import display_pay
    assert display_pay('INR 32000-32000 / monthly') == '₹32,000/month'
    assert display_pay('INR 20000-40000 / monthly') == '₹20,000–40,000/month'
    assert display_pay('Rs. 8,000 per month') == '₹8,000/month'


def test_pinned_scene_starts_are_used_and_bad_ones_ignored(tmp_path, monkeypatch):
    from shorts import assemble
    captured = {}

    def fake_run(cmd, *args, **kwargs):
        concat = next((c for c in cmd if str(c).endswith('.concat.txt')), None)
        if concat:
            captured['concat'] = open(concat, encoding='utf-8').read()
        raise RuntimeError('stop after concat')

    monkeypatch.setattr(assemble, '_get_audio_duration', lambda path: 30.0)
    monkeypatch.setattr(assemble.subprocess, 'run', fake_run)
    scenes = []
    for i in range(3):
        scene = tmp_path / ('s%d.png' % i)
        scene.write_bytes(b'')
        scenes.append(scene)
    settings = load_shorts_settings()
    settings['assembly'].update(scene_starts=[0.0, 12.0, 21.0], mascot_intro=False)
    words = [{'word': 'w', 'start': float(s), 'end': float(s) + 0.2} for s in range(30)]
    with pytest.raises(Exception):
        assemble.assemble_video(scenes, tmp_path / 'a.mp3', tmp_path / 'o.mp4', words, settings=settings)
    durations = [float(l.split()[1]) for l in captured['concat'].splitlines() if l.startswith('duration')]
    assert [round(d, 3) for d in durations] == [12.0, 9.0, 9.0]
