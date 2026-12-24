"""Tech news Shorts must stay traceable to the publisher's own announcement."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from shorts.pipeline import Pipeline
from shorts.growth import technews, policy


def feed_xml(entries):
    items = ''.join(
        '<item><title>{title}</title><link>{link}</link>'
        '<description>{summary}</description><pubDate>{date}</pubDate></item>'.format(**e)
        for e in entries)
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>Newsroom</title>'
            + items + '</channel></rss>').encode()


def rfc(hours_ago):
    moment = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return moment.strftime('%a, %d %b %Y %H:%M:%S +0000')


LAUNCH = {
    'title': 'Introducing Gemini 4 Hydrogen',
    'link': 'https://blog.google/technology/ai/gemini-4-hydrogen/',
    'summary': 'We are bringing Gemini 4 Hydrogen to Google Search globally to provide '
               'more helpful, visual and intuitive responses across 9 languages.',
    'date': rfc(5),
}
CUSTOMER_STORY = {
    'title': 'How Amplitude ships product improvements in 1-2 days with OpenAI',
    'link': 'https://openai.com/index/amplitude/',
    'summary': 'Built primarily on OpenAI models, the proactive product agent identifies '
               'what to build and measures the impact for the whole team.',
    'date': rfc(2),
}
OPS_NOTE = {
    'title': 'GitHub availability report: October 2026',
    'link': 'https://github.blog/availability-october/',
    'summary': 'In October, we experienced eight incidents that resulted in degraded '
               'performance across GitHub services during the month.',
    'date': rfc(1),
}


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv('OPP_DB_PATH', str(tmp_path / 'data.db'))
    cfg = tmp_path / 'config'
    cfg.mkdir()
    (cfg / 'shorts.yaml').write_text('llm:\n  provider: template\n')
    p = Pipeline(cfg)
    yield p
    p.close()


def serve(monkeypatch, entries):
    class Response:
        status_code = 200
        content = feed_xml(entries)

        def raise_for_status(self):
            return None

    monkeypatch.setattr(technews.requests, 'get', lambda url, **kw: Response())


def test_only_announcements_become_shorts():
    assert technews.is_launch(LAUNCH)
    # A customer story is not the publisher announcing something.
    assert not technews.is_launch(CUSTOMER_STORY)
    # Neither is an operational incident digest.
    assert not technews.is_launch(OPS_NOTE)


def test_compose_speaks_only_supported_facts():
    item = dict(LAUNCH, publisher='Google', domain='blog.google',
                published_at=datetime.now(timezone.utc) - timedelta(hours=5))
    script, scenes, evidence = technews.compose(item, variant=0, hub_url='https://hub.example')
    spoken = ' '.join(line.text for line in script.voiceover_lines)
    # Every number spoken must appear in the announcement itself.
    assert not technews.numbers(spoken) - technews.numbers(item['title'] + ' ' + item['summary'])
    assert 'Gemini 4 Hydrogen' in script.hook
    assert 35 <= len(spoken.split()) <= 105
    # One closing ask that also credits the source.
    assert 'comments' in script.voiceover_lines[-1].text.lower()
    assert 'source is in the description' in script.voiceover_lines[-1].text.lower()
    assert item['link'] in script.description
    assert scenes[0]['kind'] == 'news_cover' and scenes[-1]['kind'] == 'question'


def test_compose_refuses_a_sentence_length_headline():
    long_title = ' '.join(['Announcing'] + ['word'] * 20)
    item = {'title': long_title, 'link': 'https://openai.com/x', 'summary': LAUNCH['summary'],
            'publisher': 'OpenAI', 'domain': 'openai.com',
            'published_at': datetime.now(timezone.utc)}
    with pytest.raises(ValueError):
        technews.compose(item)


def test_hook_does_not_double_the_announcement_verb():
    item = dict(LAUNCH, title='Git security vulnerabilities announced',
                publisher='GitHub', domain='github.blog',
                published_at=datetime.now(timezone.utc))
    hook = technews.headline_hook(item, variant=0)
    assert hook.lower().count('announce') <= 1


def test_create_drafts_once_and_skips_non_announcements(pipeline, monkeypatch):
    serve(monkeypatch, [LAUNCH, CUSTOMER_STORY, OPS_NOTE])
    content_id = technews.create(pipeline)
    assert content_id
    row = pipeline.posts.conn.execute(
        'SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    assert row['format'] == 'tech_news' and row['status'] == 'drafted'
    assert json.loads(row['evidence_hash'])['link'] == LAUNCH['link']
    # The same announcement is never drafted twice.
    assert technews.create(pipeline) is None


def test_stale_announcements_are_ignored(pipeline, monkeypatch):
    serve(monkeypatch, [dict(LAUNCH, date=rfc(240))])
    assert technews.create(pipeline) is None


def test_validate_rejects_edited_narration(pipeline, monkeypatch):
    serve(monkeypatch, [LAUNCH])
    content_id = technews.create(pipeline)
    conn = pipeline.posts.conn
    item = conn.execute('SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    assert technews.validate(conn, item) is True
    # An unsupported figure added after validation must be caught.
    script = json.loads(item['script'])
    script['voiceover_lines'][1]['text'] = 'It is 400 percent faster than every rival model.'
    conn.execute('UPDATE content_items SET script=? WHERE id=?',
                 (json.dumps(script), content_id))
    conn.commit()
    tampered = conn.execute('SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    with pytest.raises(ValueError):
        technews.validate(conn, tampered)


def test_news_publishes_on_an_hourly_cadence(pipeline, monkeypatch):
    serve(monkeypatch, [LAUNCH])
    content_id = technews.create(pipeline)
    conn = pipeline.posts.conn
    item = conn.execute('SELECT * FROM content_items WHERE id=?', (content_id,)).fetchone()
    settings = dict(pipeline.settings)
    settings['growth'] = {**settings.get('growth', {}), 'tech_news': {'every_hours': 12}}
    assert policy.content_due(conn, item, 'youtube', settings)
    policy.published(conn, content_id, 'youtube', 'tech_news', 'tech_news')
    # A second news Short waits for the configured interval.
    assert not policy.content_due(conn, item, 'youtube', settings)


HIRING_STORY = {
    'title': 'Indian IT firms slow fresher hiring this quarter',
    'link': 'https://economictimes.indiatimes.com/tech/fresher-hiring-slows/',
    'summary': 'Large technology services firms reported slower campus hiring for the '
               'quarter, with fresher onboarding pushed to the next cycle in several cases.',
    'date': rfc(3),
}
MARKET_NOISE = {
    'title': 'Nvidia approaches Arm CEO to take over the top job',
    'link': 'https://techcrunch.com/nvidia-arm-ceo/',
    'summary': 'Reports suggest the board has approached an external candidate while '
               'investors weigh the succession question for the chipmaker.',
    'date': rfc(3),
}


def test_hiring_news_is_reported_not_announced():
    item = dict(HIRING_STORY, publisher='Economic Times Tech', category='hiring',
                domain='economictimes.indiatimes.com',
                published_at=datetime.now(timezone.utc) - timedelta(hours=3))
    script, scenes, evidence = technews.compose(item, variant=1)
    # An outlet reports; it must never be described as announcing the news.
    assert 'announced' not in script.hook.lower()
    assert evidence['category'] == 'hiring'
    assert 'choose what to prepare for' in ' '.join(line.text for line in script.voiceover_lines)


def test_career_filter_rejects_general_market_news():
    item = dict(MARKET_NOISE, publisher='TechCrunch', category='hiring',
                domain='techcrunch.com', published_at=datetime.now(timezone.utc))
    # "top job" is not a labour-market story for students.
    assert not technews.is_hiring_news(item)
    with pytest.raises(ValueError):
        technews.compose(item)


def test_linkedin_post_drops_video_only_calls_to_action():
    item = dict(LAUNCH, publisher='Google', domain='blog.google',
                published_at=datetime.now(timezone.utc) - timedelta(hours=5))
    script, scenes, evidence = technews.compose(item, variant=0)
    post = technews.linkedin_post(evidence, hub_url='https://hub.example')
    assert 'subscribe' not in post.lower()
    assert 'in the description' not in post.lower()
    assert item['link'] in post and 'Gemini 4 Hydrogen' in post
    assert '#TechNews' in post


def test_clause_headline_is_not_wedged_after_announced():
    """"Google announced Google Search gets an upgrade" is not English."""
    item = {'title': 'Google Search gets a major upgrade with Gemini 4 Hydrogen',
            'publisher': 'Google', 'summary': 'Bringing Gemini 4 Hydrogen to Search.',
            'category': 'launch'}
    for variant in range(6):
        hook = technews.headline_hook(item, variant)
        assert 'announced Google Search gets' not in hook
        assert 'Google Search gets a major upgrade' in hook
    # The title must not double the brand either.
    for variant in range(6):
        assert 'Google: Google' not in technews.news_title(item, variant)


def test_plain_product_name_still_takes_an_announced_hook():
    """A noun-phrase headline reads correctly after the publisher's verb."""
    item = {'title': 'Introducing ChatGPT Wallet', 'publisher': 'OpenAI',
            'summary': 'A secure way for agents to complete purchases.',
            'category': 'launch'}
    hooks = {technews.headline_hook(item, v) for v in range(3)}
    assert any('OpenAI just announced ChatGPT Wallet' in hook for hook in hooks)
