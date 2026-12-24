"""Tech news Shorts built only from official announcement feeds.

Every spoken claim comes from the publisher's own feed entry. Nothing is invented:
the hook restates the headline, the body quotes the announcement summary, and the
only original sentence is a clearly labelled editorial line about why it matters.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests

from .store import now, identifier, ensure_mutable
from ..models import ScriptDoc, OnScreenText, VoiceoverLine

ATOM = '{http://www.w3.org/2005/Atom}'
CAVEAT = 'Details come from the official announcement; check the source link.'

# Official vendor newsrooms, verified reachable. Owners may edit config/shorts.yaml.
DEFAULT_FEEDS = [
    {'name': 'google-ai', 'publisher': 'Google', 'url': 'https://blog.google/technology/ai/rss/'},
    {'name': 'deepmind', 'publisher': 'Google DeepMind', 'url': 'https://deepmind.google/blog/rss.xml'},
    {'name': 'openai', 'publisher': 'OpenAI', 'url': 'https://openai.com/news/rss.xml'},
    {'name': 'aws', 'publisher': 'AWS', 'url': 'https://aws.amazon.com/blogs/aws/feed/'},
    {'name': 'github', 'publisher': 'GitHub', 'url': 'https://github.blog/feed/'},
    {'name': 'huggingface', 'publisher': 'Hugging Face', 'url': 'https://huggingface.co/blog/feed.xml'},
    {'name': 'nvidia', 'publisher': 'NVIDIA', 'url': 'https://blogs.nvidia.com/feed/'},
]

WHY_IT_MATTERS = [
    (r'gemini|gpt|claude|llm|model|\bai\b|machine learning',
     'If you are job hunting, build one small thing with it, and put that on your resume.'),
    (r'cloud|aws|azure|kubernetes|server|database',
     'Learning cloud? Try it on a free project, and write down what you built.'),
    (r'github|developer|sdk|api|open.source|framework',
     'Want a portfolio idea? Ship something small with it this week.'),
    (r'chip|gpu|hardware|robot',
     'If you want to work in hardware, this is one to read before an interview.'),
]
DEFAULT_WHY = 'Worth knowing before your next tech interview.'

# Only genuine launches earn a Short; the hook says "announced", so it must be one.
LAUNCH_RE = re.compile(
    r'\b(?:introducing|introduces|announc\w*|launch\w*|releas\w*|unveil\w*|debut\w*|'
    r'now available|now in|generally available|rolling out|open.sourc\w*|upgrad\w*|'
    r'new model|new version|ships|shipping)\b', re.I)

# Operational notes, customer stories and digests are not announcements.
BLOCK_RE = re.compile(
    r'availability report|in case you missed|weekly roundup|monthly roundup|recap\b|'
    r'newsletter|webinar|case study|customer story|success story|we.re hiring|'
    r'join us|register now|podcast|interview with|year in review|'
    r'^how\b|\bdoubles? revenue\b|\bis rethinking\b|\bbuilds? more with\b|'
    r'\bwith (?:openai|codex|gemini|copilot|aws|github)\s*$', re.I)

# Feed footers and share-image captions are not part of the announcement.
BOILERPLATE_RE = re.compile(
    r'the post .*? appeared first on .*?\.|read more.*$|continue reading.*$|'
    r'this post (?:was|first) .*?\.|rotating carousel of cards.*?\.', re.I)


# Hiring and layoff coverage is reported by outlets, not announced by them.
# Deliberately narrow: a careers channel covers the labour market, not CEO
# succession or share sales. A bare "jobs" matches far too much to be useful.
HIRING_RE = re.compile(
    r'\b(?:hiring|hires|layoff\w*|laid off|job cuts|job market|jobs? report|'
    r'tech jobs|it jobs|white.collar jobs|fresher\w*|entry.level|campus hiring|'
    r'campus placement\w*|placement season|internship\w*|recruit\w*|attrition|'
    r'headcount|hiring freeze|pay hike|salary hike|appraisal\w*|'
    r'graduate hiring|work from office|return to office)\b', re.I)


def is_hiring_news(item):
    """Career-relevant reporting: hiring, layoffs, salaries, campus placements."""
    title = item.get('title', '')
    if BLOCK_RE.search(title):
        return False
    return bool(HIRING_RE.search(title))


def is_newsworthy(item):
    """Dispatch on the feed's category so the narration frames the source correctly."""
    if item.get('category') == 'hiring':
        return is_hiring_news(item)
    return is_launch(item)


def is_launch(item):
    """Keep only announcement-shaped entries, so the narration stays accurate."""
    title = item.get('title', '')
    if BLOCK_RE.search(title) or BLOCK_RE.search(item.get('summary', '')[:300]):
        return False
    return bool(LAUNCH_RE.search(title) or LAUNCH_RE.search(item.get('summary', '')[:300]))


def feeds(settings):
    configured = (settings.get('growth', {}) or {}).get('tech_news', {}) or {}
    entries = configured.get('feeds') or DEFAULT_FEEDS
    return [e for e in entries if e.get('url') and e.get('publisher')]


def _text(element, *names):
    for name in names:
        for tag in (name, ATOM + name):
            values = [(node.text or '') for node in element.findall(tag)]
            best = max(values, key=len) if values else ''
            if best.strip():
                return best
    return ''


def strip_markup(value):
    text = re.sub(r'<[^>]*>', ' ', str(value or ''))
    text = re.sub(r'&(?:nbsp|amp|quot|#39|lt|gt);', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def published_at(element):
    raw = _text(element, 'pubDate', 'updated', 'published')
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return None


def fetch(feed, settings, timeout=(5, 20)):
    """Read one configured newsroom feed; network and parse errors yield nothing."""
    agent = settings.get('collector_user_agent') or 'UnemployerResearch/1.0'
    response = requests.get(feed['url'], timeout=timeout, headers={'User-Agent': agent})
    response.raise_for_status()
    if len(response.content) > 4_000_000:
        return []
    root = ElementTree.fromstring(response.content)
    nodes = root.findall('./channel/item') or root.findall(ATOM + 'entry')
    items = []
    for node in nodes[:15]:
        link = _text(node, 'link', 'guid', 'id').strip()
        if not link:
            anchor = node.find(ATOM + 'link')
            link = anchor.get('href', '') if anchor is not None else ''
        title = strip_markup(_text(node, 'title'))
        summary = strip_markup(_text(node, 'description', 'summary', 'content'))
        parts = urlsplit(link)
        if parts.scheme != 'https' or not parts.hostname or not title:
            continue
        items.append({'title': title, 'link': link, 'summary': summary,
                      'publisher': feed['publisher'], 'domain': parts.hostname,
                      'category': feed.get('category', 'launch'),
                      'published_at': published_at(node)})
    return items


def subject(title):
    """The announcement itself, without the publisher's framing verb."""
    text = re.sub(r'^\s*(?:introducing|announcing|meet|say hello to|new)\s*[:\-]?\s*', '', title, flags=re.I)
    text = re.sub(r'\s+(?:announced|released|launched)\s*$', '', text, flags=re.I)
    return text.strip().rstrip('.') or title.strip().rstrip('.')


def is_speakable_headline(title, limit=14):
    """A headline that reads as a sentence makes a poor spoken hook."""
    return len(subject(title).split()) <= limit


ANNOUNCE_VERB_RE = re.compile(r'\bannounc\w*|\breleas\w*|\blaunch\w*|\bintroduc\w*', re.I)

# A headline that is already a full sentence cannot sit after "announced" without
# reading as "Google announced Google Search gets a major upgrade".
CLAUSE_VERB_RE = re.compile(
    r'\b(?:gets|get|is|are|was|were|has|have|adds|brings|comes|can|will|now|'
    r'goes|makes|offers|supports|expands|arrives|lands|joins|moves|opens|'
    r'becomes|returns|starts|begins|hits|tops|doubles|powers)\b', re.I)


def reads_as_clause(topic, publisher):
    """True when the headline is a sentence of its own, or repeats the publisher."""
    words = [w for w in str(topic or '').split(' ') if w]
    if not words:
        return False
    first = re.sub(r'[^A-Za-z]', '', str(publisher or '').split(' ')[0]).casefold()
    if first and re.sub(r'[^A-Za-z]', '', words[0]).casefold() == first:
        return True
    return bool(CLAUSE_VERB_RE.search(' '.join(words[:6])))


def headline_hook(item, variant=0):
    """Restate the publisher's own headline; never add a claim of our own."""
    topic = subject(item['title'])
    publisher = item['publisher']
    if item.get('category') == 'hiring':
        # An outlet reported this; saying it "announced" would misattribute the claim.
        options = [
            'Tech hiring news: {0}.'.format(topic),
            'According to {0}: {1}.'.format(publisher, topic),
            '{0} reports {1}.'.format(publisher, topic),
        ]
        return options[variant % len(options)]
    if ANNOUNCE_VERB_RE.search(topic) or reads_as_clause(topic, publisher):
        # The headline already carries its own verb or subject; adding ours would
        # read as doubled ("announced ... announced") or as a mangled clause.
        options = [
            'Big news in tech: {0}.'.format(topic),
            'Straight from {0}: {1}.'.format(publisher, topic),
            '{0}. That is from {1}.'.format(topic, publisher),
        ]
    else:
        options = [
            '{0} just announced {1}.'.format(publisher, topic),
            'New from {0}: {1}.'.format(publisher, topic),
            '{0} just announced {1}. Here is what it does.'.format(publisher, topic),
        ]
    return options[variant % len(options)]


def why_it_matters(item):
    haystack = (item['title'] + ' ' + item['summary']).casefold()
    return next((line for pattern, line in WHY_IT_MATTERS if re.search(pattern, haystack)), DEFAULT_WHY)


def excerpt_sentences(summary, limit=45):
    """A contiguous opening excerpt of the publisher's summary, never reworded."""
    summary = re.sub(r'\s+', ' ', BOILERPLATE_RE.sub(' ', str(summary or ''))).strip()
    taken, used = [], 0
    for sentence in re.split(r'(?<=[.!?])\s+', summary):
        sentence = sentence.strip()
        if len(sentence.split()) < 4:
            continue
        if used + len(sentence.split()) > limit:
            break
        if not sentence.endswith(('.', '!', '?')):
            sentence += '.'
        taken.append(sentence)
        used += len(sentence.split())
        if len(taken) == 2:
            break
    return taken


def numbers(value):
    return set(re.findall(r'\d+(?:,\d{3})*(?:\.\d+)?', re.sub(r'https?://\S+', '', str(value))))


def news_title(item, variant=0):
    topic = subject(item['title'])
    options = ['{0} | Tech news in 30 seconds'.format(topic)]
    if not reads_as_clause(topic, item['publisher']):
        # Otherwise the title doubles the brand ("Google: Google Search gets ...")
        # or wedges a whole clause after "announced".
        options += ['{0}: {1}'.format(item['publisher'], topic),
                    '{0} announced {1} | Tech news'.format(item['publisher'], topic)]
    else:
        options += ['{0} | {1} news'.format(topic, item['publisher'])]
    for index in range(len(options)):
        candidate = options[(variant + index) % len(options)]
        if len(candidate) <= 100:
            return candidate
    return topic[:97] + '...'


def emphasis(topic):
    """The product name at the front of a headline: up to two words, no connectives."""
    words = topic.split()[:2]
    if len(words) == 2 and (re.search(r'\d', words[0]) or not words[1][:1].isupper() and not words[1][:1].isdigit()):
        words = words[:1]
    return ' '.join(words)


def split_sentence(sentence, limit=11):
    """Split a long line for two cards near a natural pause; the wording is untouched."""
    words = sentence.split()
    if len(words) <= limit:
        return sentence, '', 0
    middle = len(words) / 2
    breaks = [i for i in range(3, len(words) - 2) if words[i - 1][-1] in ',;:'
              or words[i].casefold() in ('and', 'to', 'that', 'with', 'for', 'while', 'so', 'by', 'in', 'which')]
    at = min(breaks, key=lambda i: abs(i - middle)) if breaks else round(middle)
    return ' '.join(words[:at]), ' '.join(words[at:]), at


# What a student audience in India will stop for, as opposed to what a vendor blog posts.
INTEREST = [
    (r'\b(?:chatgpt|gemini|claude|gpt|copilot|whatsapp|instagram|youtube|android|iphone)\b', 4),
    (r'\b(?:fresher\w*|intern\w*|campus|placement\w*|layoffs?|hiring|salary|jobs?)\b', 4),
    (r'\b(?:free|students?|india|indian)\b', 3),
    (r'\b(?:app|video|voice|image|agent|coding|code|search)\b', 2),
    (r'\b(?:enterprise|partner\w*|customers?|governance|compliance|datacent\w*|region)\b', -3),
]


def interest(item):
    title = item.get('title', '')
    summary = item.get('summary', '')[:300]
    return sum(weight * (2 if re.search(pattern, title, re.I) else 1)
               for pattern, weight in INTEREST if re.search(pattern, title + ' ' + summary, re.I))


def compose(item, variant=0, hub_url=''):
    """Build the script and the evidence record that validation later re-checks."""
    if not is_newsworthy(item):
        raise ValueError('Entry is not an announcement or career story worth covering')
    hiring = item.get('category') == 'hiring'
    if not is_speakable_headline(item['title'], 18 if hiring else 14):
        raise ValueError('Headline is too long to use as a spoken hook')
    body = excerpt_sentences(item['summary'], 35 if hiring else 45)
    if not body:
        raise ValueError('Announcement summary is too short to support a script')
    hook = headline_hook(item, variant)
    why = ('Keep this in mind when you choose what to prepare for.'
           if hiring else why_it_matters(item))
    # One ask, not three: the closing seconds are where viewers leave.
    question = 'Is this good or bad for freshers?' if hiring else 'Would you use this?'
    tail = [question + ' Tell me in the comments. The source is in the description.']
    spoken = [hook] + body + [why] + tail
    words = len(' '.join(spoken).split())
    if not 35 <= words <= 105:
        raise ValueError('Tech news narration length {0} is unsuitable'.format(words))
    evidence = ' '.join([item['title'], item['summary'], item['publisher']])
    unsupported = numbers(' '.join(spoken)) - numbers(evidence)
    if unsupported:
        raise ValueError('Unsupported numbers in narration: ' + ', '.join(sorted(unsupported)))
    stamp = item['published_at'].astimezone(timezone.utc).date().isoformat() if item['published_at'] else ''
    description = '\n'.join(filter(None, [
        subject(item['title']),
        '',
        'Source: ' + item['publisher'] + (' (' + stamp + ')' if stamp else ''),
        item['link'],
        '',
        CAVEAT,
        'More openings: ' + hub_url if hub_url else '',
        '#TechNews #AI #Shorts #Unemployer',
    ]))
    script = ScriptDoc(hook, [VoiceoverLine(x) for x in spoken],
                       OnScreenText(subject(item['title'])[:80], item['publisher'], '', '', '', '',
                                    'Source link in description'),
                       news_title(item, variant), description,
                       ['#TechNews', '#AI', '#Shorts', '#Unemployer'])
    label = 'HIRING NEWS' if hiring else 'TECH NEWS'
    topic = subject(item['title'])
    scenes = [{'kind': 'news_cover', 'label': label, 'publisher': item['publisher'], 'heading': topic,
               'mark': emphasis(topic), 'at': [0, 0]}]
    for line, sentence in enumerate(body, 1):
        first, second, offset = split_sentence(sentence)
        point = {'kind': 'point', 'label': label, 'source_domain': item['domain'], 'source_date': stamp}
        scenes.append({**point, 'body': first, 'at': [line, 0]})
        if second:
            scenes.append({**point, 'past': first, 'body': second, 'at': [line, offset]})
    scenes += [
        {'kind': 'point', 'label': 'OUR TAKE', 'body': why, 'at': [len(body) + 1, 0]},
        {'kind': 'question', 'label': 'YOUR TURN', 'heading': question, 'mark': question.split()[-1],
         'body': 'Comment below', 'at': [len(body) + 2, 0]},
    ]
    return script, scenes, {'link': item['link'], 'domain': item['domain'],
                            'publisher': item['publisher'], 'title': item['title'],
                            'summary': item['summary'], 'published_at': stamp,
                            'category': item.get('category', 'launch'), 'spoken': spoken}


def create(pipeline, config_dir=None):
    """Draft one Short from the freshest unused official announcement."""
    settings = pipeline.settings
    cfg = (settings.get('growth', {}) or {}).get('tech_news', {}) or {}
    if not cfg.get('enabled', True):
        return None
    conn = pipeline.posts.conn
    max_age = int(cfg.get('max_age_hours', 48))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age)
    candidates, errors = [], []
    for feed in feeds(settings):
        try:
            candidates.extend(fetch(feed, settings))
        except Exception as exc:  # noqa: BLE001 - one unavailable newsroom must not stop the rest
            errors.append(feed['name'] + ': ' + type(exc).__name__)
    fresh = [c for c in candidates
             if c['published_at'] and c['published_at'] >= cutoff and len(c['summary'].split()) >= 18]
    # Most interesting first, losing a point every eight hours so news stays news.
    age = lambda c: (datetime.now(timezone.utc) - c['published_at']).total_seconds() / 3600
    fresh.sort(key=lambda c: interest(c) - age(c) / 8, reverse=True)
    for item in fresh:
        content_id = 'technews-' + identifier(item['link'])
        if conn.execute('SELECT 1 FROM content_items WHERE id=?', (content_id,)).fetchone():
            continue
        variant = int(hashlib.sha256(item['link'].encode()).hexdigest()[:8], 16)
        try:
            script, scenes, evidence = compose(
                item, variant, settings.get('business', {}).get('hub_url', ''))
        except ValueError:
            continue
        evidence['script_hash'] = hashlib.sha256(
            json.dumps(script.to_dict(), sort_keys=True).encode()).hexdigest()
        conn.execute('INSERT INTO content_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (content_id, 'tech_news', 'tech_news', script.title, None,
                      json.dumps(scenes), 'drafted', json.dumps(script.to_dict()), None,
                      now(), None, json.dumps(evidence), None))
        conn.commit()
        return content_id
    return None


def validate(conn, item):
    """Re-check the stored announcement evidence before the video is published."""
    evidence = json.loads(item['evidence_hash'] or '{}')
    script = json.loads(item['script'])
    if evidence.get('script_hash') != hashlib.sha256(
            json.dumps(script, sort_keys=True).encode()).hexdigest():
        raise ValueError('Tech news script changed after evidence validation')
    spoken = [line['text'] for line in script['voiceover_lines']]
    if spoken != evidence.get('spoken'):
        raise ValueError('Tech news narration no longer matches the validated announcement')
    source = ' '.join([evidence.get('title', ''), evidence.get('summary', ''),
                       evidence.get('publisher', '')])
    unsupported = numbers(' '.join(spoken)) - numbers(source)
    if unsupported:
        raise ValueError('Narration contains unsupported numbers: ' + ', '.join(sorted(unsupported)))
    link = evidence.get('link', '')
    if urlsplit(link).scheme != 'https':
        raise ValueError('Announcement source link is unsafe')
    if link not in script['description']:
        raise ValueError('Description must credit the official announcement link')
    return True


def linkedin_post(evidence, hub_url=''):
    """LinkedIn copy from the same validated announcement, without video-only CTAs."""
    spoken = list(evidence.get('spoken') or [])
    if not spoken:
        raise ValueError('Validated narration is required for a LinkedIn post')
    hook = spoken[0]
    # Drop the three spoken CTAs; they refer to a video and its description.
    body = [line for line in spoken[1:] if not re.match(
        r'(?:would you use this|is this good or bad|subscribe|the official source link)', line, re.I)]
    stamp = evidence.get('published_at') or ''
    parts = [hook, '', '\n'.join(body), '',
             'Source: ' + evidence.get('publisher', '') + (' (' + stamp + ')' if stamp else ''),
             evidence.get('link', ''), '',
             'Which of these are you actually going to try?']
    if hub_url:
        parts += ['', 'Verified early-career openings: ' + hub_url]
    parts += ['', '#TechNews #AI #CareerGrowth #Unemployer']
    return '\n'.join(part for part in parts if part is not None).strip()
