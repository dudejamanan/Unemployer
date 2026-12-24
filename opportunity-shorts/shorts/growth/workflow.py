"""One bounded research/build step per refresh, isolated from opportunity state."""
import json
import re
from datetime import datetime,timedelta,timezone
from .store import migrate,now,update_topic,identifier
from .research import config,seed,research_topic
from .content import draft,build,validate_ready
from .model import ask
from ..priority import REMOTE_RE,DEMAND_RE
from ..editorial import spoken_pay


def maintenance(pipeline,config_dir=None):
    if not pipeline.settings.get('growth',{}).get('enabled'):return {'state':'disabled'}
    conn=pipeline.posts.conn;cfg=config(config_dir);seed(conn,cfg)
    interval=int(pipeline.settings['growth'].get('research_interval_minutes',60))
    last=conn.execute('SELECT MAX(started_at) FROM research_runs').fetchone()[0]
    if last and datetime.now(timezone.utc)-datetime.fromisoformat(last)<timedelta(minutes=interval):return {'state':'spacing'}
    from ..pipeline import IST
    if datetime.now(IST).weekday() in roundup_weekdays(pipeline.settings):
        roundup=create_roundup(pipeline)
        if roundup:
            item=conn.execute('SELECT * FROM content_items WHERE id=?',(roundup,)).fetchone()
            if item['status']=='drafted':
                run=conn.execute('INSERT INTO research_runs(topic_id,stage,status,started_at) VALUES (?,?,?,?)',(None,'roundup_build','working',now())).lastrowid;conn.commit()
                try:
                    build(conn,roundup,pipeline.settings,cfg)
                    conn.execute("UPDATE research_runs SET status='completed',completed_at=? WHERE id=?",(now(),run));conn.commit()
                    return {'state':'completed','content_id':roundup,'stage':'roundup_build'}
                except Exception as exc:
                    conn.execute("UPDATE content_items SET status='deferred',error=? WHERE id=?",(type(exc).__name__,roundup))
                    conn.execute("UPDATE research_runs SET status='deferred',completed_at=?,error=? WHERE id=?",(now(),type(exc).__name__,run));conn.commit()
                    return {'state':'deferred','content_id':roundup,'stage':'roundup_build'}
    playbook=playbook_step(pipeline,cfg)
    if playbook:return playbook
    news=tech_news_step(pipeline,cfg)
    if news:return news
    rows=conn.execute("SELECT * FROM career_topics WHERE status IN ('discovered','researching','researched','drafted','deferred') AND (retry_after IS NULL OR retry_after<=?) ORDER BY CASE status WHEN 'drafted' THEN 0 WHEN 'researched' THEN 1 ELSE 2 END,discovered_at",(now(),)).fetchall()
    from .discovery import priority
    row=min(rows,key=lambda r:priority(conn,r)) if rows else None
    if not row:return {'state':'idle'}
    stage='research' if row['status'] in ('discovered','researching','deferred') else 'draft' if row['status']=='researched' else 'build'
    run=conn.execute('INSERT INTO research_runs(topic_id,stage,status,started_at) VALUES (?,?,?,?)',(row['id'],stage,'working',now())).lastrowid;conn.commit()
    try:
        if stage=='research':research_topic(conn,row['id'],pipeline.settings,cfg,ask)
        elif stage=='draft':draft(conn,row['id'],pipeline.settings,cfg,ask)
        else:build(conn,row['content_id'],pipeline.settings,cfg)
        conn.execute("UPDATE research_runs SET status='completed',completed_at=? WHERE id=?",(now(),run));conn.commit()
        return {'state':'completed','topic_id':row['id'],'stage':stage}
    except Exception as exc:
        message=str(exc)[:350] if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
        update_topic(conn,row['id'],'deferred',error=message,retry_after=(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat())
        conn.execute("UPDATE research_runs SET status='deferred',completed_at=?,error=? WHERE id=?",(now(),message,run));conn.commit()
        return {'state':'deferred','topic_id':row['id'],'stage':stage,'reason':message}


def roundup_weekdays(settings):
    """Days (Mon=0) a Top 3 list is made; daily unless configured otherwise."""
    growth = settings.get('growth', {}) or {}
    days = growth.get('roundup_weekdays')
    if days is None:
        return {int(growth.get('roundup_weekday', 4))}
    return {int(d) for d in days}


# Each theme is a factual filter over real cards; nothing in a title or hook is
# claimed beyond what the three selected listings themselves state.
ROUNDUP_THEMES = {
    'remote': {
        'match': lambda row: bool(REMOTE_RE.search((row['title'] or '') + ' ' + (row['location'] or ''))),
        'title': '3 remote {kind} that pay',
        'hook': 'Three remote {kind} that actually pay.',
    },
    'tech': {
        'match': lambda row: bool(DEMAND_RE.search(row['title'] or '')),
        'title': '3 paid tech {kind} open now',
        'hook': 'Three paid tech {kind} you can apply to today.',
    },
    'paid': {
        'match': lambda row: True,
        'title': '3 of the best paid {kind} on our list',
        'hook': 'Three of the best paid {kind} on our list today.',
    },
}


def grouped(text):
    """15000 -> 15,000 in our own narration, so captions read cleanly."""
    return re.sub(r'(?<![\d,.])\d{4,}(?![\d,])',lambda m:format(int(m.group()),','),text)


def top_amount(row):
    figures=[int(n.replace(',','')) for n in re.findall(r'\d[\d,]*',row['stipend_text'] or '')]
    return max(figures,default=0)


def top_pay(rows):
    """Highest disclosed monthly rupee figure in the list, or '' if any is not comparable."""
    from ..editorial import display_pay
    best=0
    for row in rows:
        match=re.fullmatch(r'\u20b9([\d,]+)(?:\u2013([\d,]+))?/month',display_pay(row['stipend_text']))
        if not match:return ''
        best=max(best,int((match.group(2) or match.group(1)).replace(',','')))
    return '\u20b9'+format(best,',')+'/month'


def create_roundup(pipeline):
    from ..pipeline import IST,fact_digest
    from ..priority import priority_key,compensation
    from collector.db import row_to_card
    from ..models import ScriptDoc,OnScreenText,VoiceoverLine
    import hashlib
    conn=pipeline.posts.conn;today=datetime.now(IST).date()
    existing=conn.execute("SELECT id FROM content_items WHERE format='weekly_roundup' AND id LIKE ?",('roundup-'+today.isoformat()+'%',)).fetchone()
    if existing:return existing[0]
    # Do not repeat an opening that a list featured in the last three days.
    recent=set()
    since=(datetime.now(timezone.utc)-timedelta(days=3)).isoformat()
    for (ids,) in conn.execute("SELECT opportunity_ids FROM content_items WHERE format='weekly_roundup' AND created_at>=?",(since,)):
        recent.update(json.loads(ids or '[]'))
    # Structured sources the single-listing Shorts already publish from: ATS boards,
    # the government AICTE internship portal, and the Himalayas remote-jobs API.
    trusted=set((pipeline.settings.get('growth',{}) or {}).get('roundup_sources') or
                ('greenhouse','lever','ashby','aicte','himalayas'))
    pool=[]
    for row in sorted(pipeline.db.list(status=None,limit=10000,today=today),key=lambda r:priority_key(r,today)):
        if row['id'] in recent or row['status']=='rejected' or not row['last_seen_at']:continue
        if datetime.fromisoformat(row['last_seen_at'].replace('Z','+00:00'))<datetime.now(timezone.utc)-timedelta(hours=24):continue
        if compensation(row['stipend_text'])[0]!=2:continue
        if not row['verified'] and row['source'] not in trusted:continue
        pool.append(row)
    names=list(ROUNDUP_THEMES)
    first=today.toordinal()%len(names)
    for theme in names[first:]+names[:first]:
        spec=ROUNDUP_THEMES[theme];selected=[];companies=set()
        for row in pool:
            if row['company'].casefold() in companies or not spec['match'](row):continue
            selected.append(row);companies.add(row['company'].casefold())
            if len(selected)==3:break
        if len(selected)<3:continue
        if theme=='paid':
            selected=sorted(pool,key=lambda r:-compensation(r['stipend_text'])[1])
            chosen=[];companies=set()
            for row in selected:
                if row['company'].casefold() in companies:continue
                chosen.append(row);companies.add(row['company'].casefold())
                if len(chosen)==3:break
            selected=chosen
        # Ascending pay, so "the last one pays the most" is true by construction.
        selected.sort(key=lambda r:compensation(r['stipend_text'])[1])
        amounts=[compensation(r['stipend_text'])[1] for r in selected]
        # Only say "internships" when every pick is one.
        kind='internships' if all(re.search(r'\bintern(?:ship)?s?\b',r['title'],re.I) for r in selected) else 'roles'
        hook=spec['hook'].format(kind=kind)
        # True for the whole range: a higher floor with a lower ceiling is not "the most".
        tops=[top_amount(r) for r in selected]
        if amounts[-1]>amounts[-2] and tops[-1]>=max(tops):hook+=' Number three pays the most.'
        lines=[hook]
        for i,r in enumerate(selected,1):
            lines.append('Number '+str(i)+': '+r['title']+' at '+r['company']+', paying '+grouped(spoken_pay(r['stipend_text']) or r['stipend_text'])+'.')
        tail=['Screenshot this list. The links are in the description.','Which one are you applying to? Comment the number, and subscribe for tomorrow\u2019s list.']
        if len(' '.join(lines+tail).split())>100:
            tail=['The application links are in the description.']
        lines+=tail
        if len(' '.join(lines).split())>100:continue
        title=spec['title'].format(kind=kind)
        top=top_pay(selected)
        if top:title+=' up to '+top
        description=('A source-linked daily shortlist; no selection guarantees. Check eligibility and the deadline on each source page.\n'
                     +'\n'.join(str(i)+'. '+r['company']+' - '+r['title']+': '+r['apply_url'] for i,r in enumerate(selected,1))
                     +'\n#Internships #RemoteJobs #FresherJobs #Shorts #Unemployer')
        script=ScriptDoc(lines[0],[VoiceoverLine(l) for l in lines],OnScreenText(title,'Unemployer','','','','','Links in the description'),title,description,['#Internships','#RemoteJobs','#FresherJobs','#Shorts','#Unemployer'])
        hashes={r['id']:fact_digest(row_to_card(r)) for r in selected}
        evidence={'facts':hashes,'theme':theme,'script_hash':hashlib.sha256(json.dumps(script.to_dict(),sort_keys=True).encode()).hexdigest()}
        id='roundup-'+today.isoformat()+'-'+theme
        conn.execute('INSERT INTO content_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',(id,'weekly_roundup','opportunities',script.title,None,json.dumps(list(hashes)),'drafted',json.dumps(script.to_dict()),None,now(),None,json.dumps(evidence),None));conn.commit()
        return id
    return None


def roundup_linkedin_post(conn,item,channel_url='https://www.youtube.com/@unemployerr'):
    """LinkedIn copy for a Top 3 list: each opening with its own link, no video-only CTAs."""
    from ..editorial import display_pay
    script=json.loads(item['script'])
    hook=script['hook']
    parts=[script['title'],'',hook,'']
    for n,id in enumerate(json.loads(item['opportunity_ids']),1):
        r=conn.execute('SELECT * FROM opportunities WHERE id=?',(id,)).fetchone()
        parts.append(str(n)+'. '+r['title']+' at '+r['company']+' \u00b7 '+r['location']+' \u00b7 '+(display_pay(r['stipend_text']) or 'Pay not disclosed'))
        parts.append('   Apply: '+r['apply_url'])
    parts+=['','Check eligibility, location and the deadline on each source page. No selection guarantees.','',
            'Which one would you apply to? Tell me in the comments.','',
            'A new list every day on YouTube: '+channel_url,'','#Internships #RemoteJobs #FresherJobs #Unemployer']
    return '\n'.join(parts)


def playbook_step(pipeline,cfg):
    """Build the day's evergreen playbook, one per run."""
    from .playbooks import create
    conn=pipeline.posts.conn
    pending=conn.execute("SELECT id FROM content_items WHERE format='playbook' AND status='drafted' LIMIT 1").fetchone()
    content_id=pending['id'] if pending else create(pipeline)
    if not content_id:return None
    run=conn.execute('INSERT INTO research_runs(topic_id,stage,status,started_at) VALUES (?,?,?,?)',(None,'playbook_build','working',now())).lastrowid;conn.commit()
    try:
        build(conn,content_id,pipeline.settings,cfg);state,message='completed',None
    except Exception as exc:
        state,message='deferred',str(exc)[:350] if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
        conn.execute("UPDATE content_items SET status='deferred',error=? WHERE id=?",(message,content_id))
    conn.execute('UPDATE research_runs SET status=?,completed_at=?,error=? WHERE id=?',(state,now(),message,run));conn.commit()
    return {'state':state,'content_id':content_id,'stage':'playbook_build'}


def tech_news_step(pipeline,cfg):
    """Build a drafted announcement, otherwise draft the freshest one available."""
    settings=pipeline.settings
    news_cfg=(settings.get('growth',{}) or {}).get('tech_news',{}) or {}
    if not news_cfg.get('enabled',True):return None
    conn=pipeline.posts.conn
    pending=conn.execute("SELECT id FROM content_items WHERE format='tech_news' AND status='drafted' ORDER BY created_at DESC LIMIT 1").fetchone()
    if pending:
        run=conn.execute('INSERT INTO research_runs(topic_id,stage,status,started_at) VALUES (?,?,?,?)',(None,'tech_news_build','working',now())).lastrowid;conn.commit()
        try:
            build(conn,pending['id'],settings,cfg)
            conn.execute("UPDATE research_runs SET status='completed',completed_at=? WHERE id=?",(now(),run));conn.commit()
            return {'state':'completed','content_id':pending['id'],'stage':'tech_news_build'}
        except Exception as exc:
            message=str(exc)[:350] if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
            conn.execute("UPDATE content_items SET status='deferred',error=? WHERE id=?",(message,pending['id']))
            conn.execute("UPDATE research_runs SET status='deferred',completed_at=?,error=? WHERE id=?",(now(),message,run));conn.commit()
            return {'state':'deferred','content_id':pending['id'],'stage':'tech_news_build','reason':message}
    # Only look for new announcements when the next news slot is actually approaching.
    hours=int(news_cfg.get('every_hours',12))
    last=conn.execute("SELECT MAX(published_at) FROM content_publications WHERE format='tech_news'").fetchone()[0]
    if last and datetime.now(timezone.utc)-datetime.fromisoformat(last.replace('Z','+00:00'))<timedelta(hours=hours):
        return None
    if conn.execute("SELECT 1 FROM content_items WHERE format='tech_news' AND status='ready' LIMIT 1").fetchone():
        return None  # A built Short is already waiting for its publishing slot.
    from .technews import create
    content_id=create(pipeline)
    if not content_id:return None
    return {'state':'drafted','content_id':content_id,'stage':'tech_news_draft'}
