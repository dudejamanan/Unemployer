"""Evergreen, copy-this career Shorts from an owner-written library.

Nothing is generated: the narration and cards are exactly what config/playbooks.yaml
says, and validation re-checks that before every publication.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import now
from ..models import ScriptDoc, OnScreenText, VoiceoverLine

LIBRARY = Path(__file__).resolve().parents[2] / 'config' / 'playbooks.yaml'
FORMAT = 'playbook'


def library(path=None):
    from collector.config import load_yaml
    path = Path(path or LIBRARY)
    return (load_yaml(path) or {}).get('playbooks') or [] if path.exists() else []


def compose(entry, hub_url=''):
    steps = entry['steps']
    spoken = [entry['hook']] + [step['say'] for step in steps] + [entry['close']]
    shown = [str(i) + '. ' + step['heading'] + ': ' + step['show'] for i, step in enumerate(steps, 1)]
    tags = list(entry.get('tags') or []) + ['#Shorts', '#Unemployer']
    description = '\n'.join(filter(None, [
        entry['title'], *shown, 'Original advice from Unemployer. Names and projects are examples.',
        'More openings: ' + hub_url if hub_url else '', ' '.join(tags)]))
    script = ScriptDoc(entry['hook'], [VoiceoverLine(x) for x in spoken],
                       OnScreenText(entry['title'], 'Unemployer', '', '', '', '', entry['prompt']),
                       entry['title'][:100], description, tags)
    scenes = [{'kind': 'swap', 'label': 'COPY THIS', 'heading': entry['cover'],
               'mark': entry.get('mark', ''), 'bad': entry.get('bad', ''), 'at': [0, 0]}]
    for i, step in enumerate(steps, 1):
        scenes.append({'kind': 'step', 'label': f'STEP {i} OF {len(steps)}', 'number': i,
                       'heading': step['heading'], 'body': step['show'],
                       'bubble': bool(step.get('bubble')), 'at': [i, 0]})
    # The whole answer stays on the last card, so a pause or screenshot captures all of it.
    scenes.append({'kind': 'steps_recap', 'label': 'SCREENSHOT THIS', 'heading': entry['question'],
                   'body': entry['prompt'], 'rows': [step['show'] for step in steps], 'at': [len(steps) + 1, 0]})
    return script, scenes


def _hash(script):
    return hashlib.sha256(json.dumps(script, sort_keys=True).encode()).hexdigest()


def create(pipeline, path=None, entry_id=None):
    """Draft the next unused playbook, or a named one."""
    conn = pipeline.posts.conn
    cfg = (pipeline.settings.get('growth', {}) or {}).get('playbooks', {}) or {}
    if not cfg.get('enabled', False):
        return None
    if not entry_id:
        if conn.execute("SELECT 1 FROM content_items WHERE format=? AND status IN ('drafted','ready')", (FORMAT,)).fetchone():
            return None  # One is already waiting for its slot.
        since = (datetime.now(timezone.utc) - timedelta(hours=int(cfg.get('every_hours', 20)))).isoformat()
        if conn.execute('SELECT 1 FROM content_items WHERE format=? AND created_at>=?', (FORMAT, since)).fetchone():
            return None
    for entry in library(path):
        content_id = 'playbook-' + entry['id']
        if entry_id and entry['id'] != entry_id:
            continue
        if conn.execute('SELECT 1 FROM content_items WHERE id=?', (content_id,)).fetchone():
            continue
        script, scenes = compose(entry, pipeline.settings.get('business', {}).get('hub_url', ''))
        evidence = {'entry': entry, 'script_hash': _hash(script.to_dict())}
        conn.execute('INSERT INTO content_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (content_id, FORMAT, 'career_advice', script.title, None, json.dumps(scenes), 'drafted',
                      json.dumps(script.to_dict()), None, now(), None, json.dumps(evidence), None))
        conn.commit()
        return content_id
    return None


def validate(conn, item):
    """The stored script must still be exactly what the owner's entry composes to."""
    evidence = json.loads(item['evidence_hash'] or '{}')
    script = json.loads(item['script'])
    spoken = [line['text'] for line in script['voiceover_lines']]
    entry = evidence.get('entry') or {}
    expected = [entry.get('hook')] + [s['say'] for s in entry.get('steps', [])] + [entry.get('close')]
    if evidence.get('script_hash') != _hash(script) or spoken != expected:
        raise ValueError('Playbook script changed after validation')
    return True


def linkedin_post(evidence, channel_url):
    entry = evidence['entry']
    parts = [entry['title'], '']
    if entry.get('bad'):
        parts += ['Instead of: “' + entry['bad'] + '”', '']
    for i, step in enumerate(entry['steps'], 1):
        parts += [str(i) + '. ' + step['heading'], '   ' + step['show'], '']
    parts += [entry['question'] + ' Tell me in the comments.', '',
              'One of these every day on YouTube: ' + channel_url, '',
              ' '.join(list(entry.get('tags') or []) + ['#Unemployer'])]
    return '\n'.join(parts)
