"""The curiosity hook and engagement tail must not weaken the fact guarantees."""
import re

import pytest

from shorts.editorial import (opening, engagement_lines, video_title, deadline_phrase,
                              spoken_pay, tighten_narration)
from shorts.models import ScriptDoc, OnScreenText, VoiceoverLine
from shorts.script_gen import _template_fallback
from shorts.validate_script import validate_script
from shorts.priority import recognition, priority_key
from shorts.settings import load_shorts_settings

PAID = {
    'id': 'hook-paid', 'type': 'internship', 'role': 'Data Science Intern',
    'company': 'Vortizo AI', 'location': 'Bengaluru, India', 'is_india': True,
    'is_remote': False, 'stipend': 'INR 25,000 /monthly', 'batch_years': [2027],
    'experience': '', 'deadline': '2026-11-20',
    'apply_url': 'https://vortizo.example/apply/1', 'description': 'You will build models.',
    'posted_at': '2026-11-10T09:00:00Z', 'score': 50.0, 'verified': True,
    'source': 'manual', 'status': 'new',
}
UNPAID = {**PAID, 'id': 'hook-unknown', 'company': 'Stripe', 'stipend': '',
          'deadline': None, 'is_remote': True, 'batch_years': [],
          'role': 'Software Engineer Intern',
          'apply_url': 'https://stripe.example/apply/2'}

PAY_WORDS = re.compile(r'\b(?:stipend|salary|paid|unpaid|lakh|rupees)\b|[₹$]', re.I)


def script_for(card):
    settings = load_shorts_settings()
    base = _template_fallback(card, settings)
    return tighten_narration(base, card, settings['script']['max_words'])


@pytest.mark.parametrize('card', [PAID, UNPAID])
def test_generated_script_still_passes_fact_validation(card):
    script = script_for(card)
    valid, errors = validate_script(script, card)
    assert valid, errors


def test_opening_varies_and_never_repeats_one_pattern():
    # The old behaviour forced every video to open with "<company> is hiring: <role>".
    openings = {opening({**PAID, 'id': 'v%d' % i}) for i in range(24)}
    assert len(openings) > 1
    assert any(not o.startswith('Vortizo AI is hiring') for o in openings)


def test_opening_states_the_company_so_the_hook_is_attributable():
    for index in range(12):
        assert 'Vortizo AI' in opening({**PAID, 'id': 'c%d' % index})


def test_opening_never_mentions_pay_when_the_card_has_none():
    for index in range(12):
        assert not PAY_WORDS.search(opening({**UNPAID, 'id': 'u%d' % index}))


def test_engagement_tail_asks_for_a_comment_and_keeps_the_link_last():
    lines = engagement_lines(PAID)
    assert 'comment' in lines[0].lower()
    # Subscribe and the apply-link CTA share the last line to limit narration length,
    # which drives the assembled video's duration.
    assert 'subscribe' in lines[-1].lower()
    assert 'copy the application link from the description' in lines[-1].lower()


def test_engagement_tail_avoids_pay_words_without_a_stipend():
    for index in range(12):
        for line in engagement_lines({**UNPAID, 'id': 'e%d' % index}):
            assert not PAY_WORDS.search(line)


def test_narration_includes_the_audience_asks():
    spoken = ' '.join(line.text for line in script_for(PAID).voiceover_lines).lower()
    assert 'comment' in spoken and 'subscribe' in spoken


def test_spoken_deadline_matches_the_card_weekday():
    # 2026-11-20 is a Friday; the validator only accepts the card's own weekday.
    assert deadline_phrase(PAID, __import__('datetime').date(2026, 11, 18)) == 'Friday'
    # Beyond a week it reads as a date the validator also allows.
    assert deadline_phrase(PAID, __import__('datetime').date(2026, 11, 1)) == '20 Nov'


def test_spoken_pay_keeps_the_disclosed_figure():
    assert spoken_pay('INR 25,000 /monthly') == '25,000 rupees per month'
    assert spoken_pay('Unpaid') == ''


def test_titles_vary_but_stay_within_the_youtube_limit():
    titles = {video_title({**PAID, 'id': 't%d' % i}) for i in range(24)}
    assert titles == {'Data Science Intern at Vortizo AI | ₹25,000/month'}  # Pay always leads.
    assert len({video_title({**UNPAID, 'id': 'n%d' % i}) for i in range(24)}) > 1
    assert all(len(t) <= 100 for t in titles)


def test_recognizable_employers_are_published_first():
    known = {**PAID, 'id': 'k1', 'company': 'Google', 'stipend_text': '', 'deadline': None}
    unknown = {**PAID, 'id': 'u1', 'company': 'Soft Nexis Technology',
               'stipend_text': 'INR 25,000 /monthly', 'deadline': None}
    assert recognition('Google') == 1 and recognition('Soft Nexis Technology') == 0
    # A recognizable employer outranks an unknown one even when the unknown one pays.
    assert priority_key(known) < priority_key(unknown)


def test_configured_companies_extend_the_recognized_list():
    assert recognition('Spraxa Solutions') == 0
    assert recognition('Spraxa Solutions', ['spraxa solutions']) == 1
