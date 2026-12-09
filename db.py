"""Turso/SQLite schema and TriWords v0.2 data operations."""
import math, os, re, sqlite3, threading, unicodedata, uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parent
DB_PATH=Path(os.getenv('LOCAL_DB_PATH',str(ROOT/'local-vocab.db')))
_READY=False
_LOCK=threading.Lock()
LANGS=('en','ja','es')
FIELDS=('term','reading','part_of_speech','meaning_zh','example','example_zh','level','topic')
SCHEMA="""
CREATE TABLE IF NOT EXISTS vocabulary (id TEXT PRIMARY KEY,language TEXT NOT NULL CHECK(language IN ('en','ja','es')),term TEXT NOT NULL,reading TEXT NOT NULL DEFAULT '',part_of_speech TEXT NOT NULL DEFAULT '',meaning_zh TEXT NOT NULL,example TEXT NOT NULL,example_zh TEXT NOT NULL,level TEXT NOT NULL DEFAULT '',topic TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL,UNIQUE(language,term));
CREATE TABLE IF NOT EXISTS daily_lessons (lesson_date TEXT NOT NULL,language TEXT NOT NULL CHECK(language IN ('en','ja','es')),word_id TEXT NOT NULL,ordinal INTEGER NOT NULL,PRIMARY KEY(lesson_date,language,ordinal),UNIQUE(lesson_date,word_id));
CREATE TABLE IF NOT EXISTS review_progress (word_id TEXT PRIMARY KEY,repetitions INTEGER NOT NULL DEFAULT 0,interval_days INTEGER NOT NULL DEFAULT 0,ease REAL NOT NULL DEFAULT 2.5,due_date TEXT NOT NULL,last_reviewed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review_history (id TEXT PRIMARY KEY,word_id TEXT NOT NULL,rating TEXT NOT NULL CHECK(rating IN ('again','hard','good','easy')),reviewed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookmarks (word_id TEXT PRIMARY KEY,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS term_registry (language TEXT NOT NULL,normalized_term TEXT NOT NULL,word_id TEXT NOT NULL,registered_at TEXT NOT NULL,PRIMARY KEY(language,normalized_term));
CREATE TABLE IF NOT EXISTS schema_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL);
"""
@contextmanager
def connection():
    url=os.getenv('TURSO_DATABASE_URL','').strip()
    if url:
        token=os.getenv('TURSO_AUTH_TOKEN','').strip()
        if not token:raise RuntimeError('缺少 TURSO_AUTH_TOKEN')
        driver=os.getenv('TURSO_DRIVER','libsql').lower()
        if driver=='libsql':
            import libsql
            c=libsql.connect(database=url,auth_token=token)
        elif driver=='turso':
            import turso_serverless
            c=turso_serverless.connect(url,auth_token=token)
        else:raise RuntimeError('TURSO_DRIVER 必須是 libsql 或 turso')
    else:
        if os.getenv('VERCEL'):raise RuntimeError('Vercel 尚未設定 TURSO_DATABASE_URL')
        DB_PATH.parent.mkdir(parents=True,exist_ok=True)
        c=sqlite3.connect(str(DB_PATH),timeout=20)
        c.execute('PRAGMA busy_timeout=20000')
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback();raise
    finally:c.close()

def now():return datetime.now(timezone.utc).isoformat()
def normalize(term):return ' '.join(unicodedata.normalize('NFKC',term).casefold().split())

# Stable multilingual sorting. Japanese kanji entries use their kana reading,
# not their Unicode code point. Kana with dakuten/handakuten follow the base kana;
# katakana and hiragana share the same gojuon ordering.
GOJUON='あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑをん'
SMALL_KANA=dict(zip('ぁぃぅぇぉゃゅょっゎゕゖ','あいうえおやゆよつわかけ'))
KANA_RE=re.compile(r'[ぁ-ゟァ-ヿｦ-ﾟ]')

def sort_key(lang,term,reading=''):
    term=str(term or '').strip()
    if lang!='ja':
        # Fold case/diacritics for English and Spanish alphabetical order,
        # while placing Spanish ñ directly after n.
        normalized=unicodedata.normalize('NFKC',term).casefold()
        out=[]
        for ch in normalized:
            if ch=='ñ':out.append('n~');continue
            out.append(''.join(x for x in unicodedata.normalize('NFD',ch) if not unicodedata.combining(x)))
        return ''.join(out)
    candidate=str(reading or '').strip()
    if not KANA_RE.search(candidate):candidate=term
    if not KANA_RE.search(candidate):
        # No usable kana reading: show this kanji entry after phonetic entries,
        # until the user fills the reading in the word editor.
        return '1'+unicodedata.normalize('NFKC',term).casefold()
    pieces=[]
    for ch in unicodedata.normalize('NFKC',candidate):
        cp=ord(ch)
        if 0x30a1<=cp<=0x30f6:ch=chr(cp-0x60)
        decomposed=unicodedata.normalize('NFD',ch)
        base=SMALL_KANA.get(decomposed[0],decomposed[0]);accents=decomposed[1:]
        if base in GOJUON:
            voiced=2 if '\u309a' in accents else 1 if '\u3099' in accents else 0
            pieces.append(f'{GOJUON.index(base):03d}{voiced}{int(decomposed[0] in SMALL_KANA)}')
        elif base=='ー':pieces.append('9990')
        else:pieces.append('998'+str(ord(base)).zfill(6))
    return '0'+''.join(pieces)

def _install_sort_schema(c):
    """Idempotent, bounded DDL, safe for partial v0.2.5 migrations."""
    columns={r[1] for r in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
    if 'sort_key' not in columns:
        try:
            c.execute("ALTER TABLE vocabulary ADD COLUMN sort_key TEXT NOT NULL DEFAULT ''")
        except Exception:
            latest={r[1] for r in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
            if 'sort_key' not in latest:
                raise
    c.execute('CREATE INDEX IF NOT EXISTS idx_vocab_lang_sort ON vocabulary(language,sort_key,id)')
    c.execute("INSERT OR REPLACE INTO schema_metadata(key,value) VALUES('schema_version','4')")

def _install_delete_schema(c):
    """Small, idempotent v0.2.6 migration; no word-history backfill."""
    columns={row[1] for row in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
    for name,definition in (
        ('deleted_from_status',"TEXT NOT NULL DEFAULT ''"),
        ('deleted_at',"TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            try:c.execute(f'ALTER TABLE vocabulary ADD COLUMN {name} {definition}')
            except Exception:
                current={row[1] for row in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
                if name not in current:raise
    c.execute("INSERT OR REPLACE INTO schema_metadata(key,value) VALUES('schema_version','5')")


def _upgrade_from_v025_fast():
    """Newer databases already have v0.2.5 schema, add just tombstone columns."""
    with connection() as c:
        _install_delete_schema(c)
        _install_graduation_schema(c)

def _upgrade_from_v024_fast():
    """Avoid replaying v0.2 legacy DDL or a large backfill for version 3."""
    with connection() as c:
        _install_sort_schema(c)
        _install_delete_schema(c)
        _install_graduation_schema(c)

def _install_graduation_schema(c):
    """v1.0: additive migration; never touch previous reviews or due dates."""
    columns={r[1] for r in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
    for name,definition in (
        ('graduation_pending','INTEGER NOT NULL DEFAULT 0'),
        ('graduated_at',"TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            try:c.execute(f'ALTER TABLE vocabulary ADD COLUMN {name} {definition}')
            except Exception:
                if name not in {r[1] for r in c.execute('PRAGMA table_info(vocabulary)').fetchall()}:raise
    c.execute('CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_vocab_graduation_pending ON vocabulary(graduation_pending,status)')
    c.execute("INSERT OR REPLACE INTO schema_metadata(key,value) VALUES('schema_version','6')")


def _upgrade_to_v1_fast():
    with connection() as c:
        _install_graduation_schema(c)


def backfill_sort_keys(batch_size=25):
    """Backfill one small batch outside HTTP requests (GitHub Action).

    Leaves other columns, review history and scheduling unchanged. May be rerun
    safely after partial progress or a temporarily interrupted job.
    """
    if not 1<=int(batch_size)<=50:
        raise ValueError('batch_size must be between 1 and 50')
    with connection() as c:
        rows=c.execute('SELECT id,language,term,reading FROM vocabulary WHERE sort_key=? ORDER BY id LIMIT ?',('',batch_size)).fetchall()
        if not rows:
            return 0
        clauses=' '.join('WHEN ? THEN ?' for _ in rows)
        ids=','.join('?' for _ in rows)
        args=[]
        for wid,lang,term,reading in rows:
            args.extend((wid,sort_key(lang,term,reading)))
        args.extend(wid for wid,*_ in rows)
        c.execute('UPDATE vocabulary SET sort_key=CASE id '+clauses+' END WHERE id IN ('+ids+')',args)
        return len(rows)

class DuplicateTerm(ValueError):
    def __init__(self,word_id,term):
        self.word_id=word_id
        super().__init__(f'「{term}」已存在或曾經存在於詞庫，不能重複新增')

def init_db():
    """Non-destructive migration: old lessons, progress, bookmarks remain intact."""
    global _READY
    with connection() as c:
        for statement in SCHEMA.split(';'):
            if statement.strip():c.execute(statement)
        version=c.execute("SELECT value FROM schema_metadata WHERE key='schema_version'").fetchone()
        if version and version[0]=='6':
            _READY=True
            return
        if version and version[0]=='5':
            _install_graduation_schema(c)
            _READY=True
            return
        if version and version[0]=='4':
            _install_delete_schema(c)
            _install_graduation_schema(c)
            _READY=True
            return
        if not version or version[0] not in ('2','3'):
            columns={row[1] for row in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
            additions={'normalized_term':"TEXT NOT NULL DEFAULT ''",'source':"TEXT NOT NULL DEFAULT 'daily'",'status':"TEXT NOT NULL DEFAULT 'active'",'context_sentence':"TEXT NOT NULL DEFAULT ''",'known_at':"TEXT NOT NULL DEFAULT ''",'updated_at':"TEXT NOT NULL DEFAULT ''"}
            for key,definition in additions.items():
                if key not in columns:
                    try:c.execute(f'ALTER TABLE vocabulary ADD COLUMN {key} {definition}')
                    except Exception:
                        if key not in {r[1] for r in c.execute('PRAGMA table_info(vocabulary)').fetchall()}:raise
            legacy=c.execute('SELECT id,language,term,normalized_term FROM vocabulary').fetchall()
            encountered={}
            for wid,lang,term,stored in legacy:
                norm=normalize(term)
                if not norm:raise RuntimeError(f'資料庫有空白詞彙 {wid}')
                if (lang,norm) in encountered and encountered[(lang,norm)]!=wid:
                    raise RuntimeError(f'舊資料存在標準化重複：{lang}/{term}。為保護複習歷史，請人工合併後再升級。')
                encountered[(lang,norm)]=wid
                if stored!=norm:c.execute('UPDATE vocabulary SET normalized_term=? WHERE id=?',(norm,wid))
                existing=c.execute('SELECT word_id FROM term_registry WHERE language=? AND normalized_term=?',(lang,norm)).fetchone()
                if existing and existing[0]!=wid:raise RuntimeError(f'詞彙保留鍵衝突：{lang}/{term}')
                c.execute('INSERT OR IGNORE INTO term_registry(language,normalized_term,word_id,registered_at) VALUES(?,?,?,?)',(lang,norm,wid,now()))
            c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_vocabulary_norm ON vocabulary(language,normalized_term)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_vocab_status ON vocabulary(status,created_at)')
        # v0.2.4: independent review modes, same historical due dates and scoring.
        columns={row[1] for row in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
        for column,definition in (
            ('review_mode',"TEXT NOT NULL DEFAULT 'normal' CHECK(review_mode IN ('normal','focus','sleep'))"),
            ('sleep_started_on',"TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in columns:
                try:
                    c.execute(f'ALTER TABLE vocabulary ADD COLUMN {column} {definition}')
                except Exception:
                    # Another Vercel instance may have upgraded the column first.
                    latest={row[1] for row in c.execute('PRAGMA table_info(vocabulary)').fetchall()}
                    if column not in latest:raise
        c.execute("CREATE INDEX IF NOT EXISTS idx_vocab_review_mode ON vocabulary(status,review_mode,language)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_review_due ON review_progress(due_date,word_id)")
        c.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS review_daily_completed (day TEXT NOT NULL,word_id TEXT NOT NULL,reviewed_at TEXT NOT NULL,PRIMARY KEY(day,word_id))")
        # Legacy daily_review_limit values, if present, are intentionally ignored.
        # No new daily cap is created; retain the table for future settings.
        # v0.2.5.1: only install the sort-key column/index during web requests.
        # Backfilling hundreds/thousands of existing words must NOT occur during
        # Vercel's request lifecycle; run repair_sort_keys.py using GitHub Actions.
        _install_sort_schema(c)
        _install_delete_schema(c)
        _install_graduation_schema(c)
    _READY=True

def ensure_ready():
    """Fast readiness check for serverless invocations.

    The v0.2 migration already created all tables. On a new Vercel
    instance, check the schema version with ONE remote statement instead
    of rerunning seven CREATE TABLE statements for every cold instance.
    If the schema has not yet been migrated, run the original safe upgrade.
    """
    global _READY
    if _READY:
        return
    with _LOCK:
        if _READY:
            return
        row = None
        try:
            with connection() as c:
                row = c.execute(
                    "SELECT value FROM schema_metadata WHERE key='schema_version'"
                ).fetchone()
        except Exception as exc:
            # Only an absent metadata table is a migration signal.
            # Authentication/network/SQL errors must not trigger DDL attempts.
            msg = str(exc).lower()
            if not any(fragment in msg for fragment in (
                'no such table', 'table not found', 'does not exist', 'unknown table'
            )):
                raise
        else:
            if row and row[0] == '6':
                _READY = True
                return
        if row and row[0] == '5':
            _upgrade_to_v1_fast()
            _READY = True
            return
        if row and row[0] == '4':
            _upgrade_from_v025_fast()
            _READY = True
            return
        if row and row[0] == '3':
            _upgrade_from_v024_fast()
            _READY = True
            return
        init_db()

def reserve(c,lang,term,wid):
    key=normalize(term)
    if not key:raise ValueError('單字不得為空白')
    row=c.execute('SELECT word_id FROM term_registry WHERE language=? AND normalized_term=?',(lang,key)).fetchone()
    if row:
        if row[0]==wid:return key
        raise DuplicateTerm(row[0],term)
    c.execute('INSERT INTO term_registry(language,normalized_term,word_id,registered_at) VALUES(?,?,?,?)',(lang,key,wid,now()))
    return key

WORDS=('id','language','term','reading','part_of_speech','meaning_zh','example','example_zh','level','topic','created_at','source','status','context_sentence','known_at','review_mode','sleep_started_on','graduation_pending','graduated_at')
COLUMNS=WORDS+('bookmarked','repetitions','interval_days','ease','due_date')
QSELECT=','.join('v.'+x for x in WORDS)+",CASE WHEN b.word_id IS NULL THEN 0 ELSE 1 END,COALESCE(r.repetitions,0),COALESCE(r.interval_days,0),COALESCE(r.ease,2.5),r.due_date"
QFROM=' FROM vocabulary v LEFT JOIN bookmarks b ON v.id=b.word_id LEFT JOIN review_progress r ON r.word_id=v.id'
def dicts(cursor):return [dict(zip(COLUMNS,row)) for row in cursor.fetchall()]
def mastery(w,today):
    """Transparent heuristic, not a scientifically calibrated recall probability."""
    if w['status']=='known':return 100
    if w['status']!='active' or not w.get('due_date'):return 0
    reps=max(0,int(w['repetitions']));days=max(0,int(w['interval_days']));ease=float(w['ease'])
    score=12*min(reps,5)+7*math.log2(1+days)+6*max(0,min(1,ease-1.8))
    overdue=max(0,(date.fromisoformat(today)-date.fromisoformat(w['due_date'])).days)
    return max(0,min(99,round(score-min(45,overdue*2))))
def decorate(rows,today):
    for row in rows:row['mastery_percent']=mastery(row,today)
    return rows

def fetch_lesson(day,lang=None):
    with connection() as c:
        q=f"SELECT {QSELECT}{QFROM} JOIN daily_lessons d ON d.word_id=v.id WHERE d.lesson_date=? AND v.status='active' AND v.review_mode!='sleep'"
        args=[day]
        if lang:q+=' AND d.language=?';args.append(lang)
        q+=" ORDER BY CASE d.language WHEN 'en' THEN 0 WHEN 'ja' THEN 1 ELSE 2 END,d.ordinal"
        return decorate(dicts(c.execute(q,args)),day)
def fetch_due(today,lang=None,limit=50):
    """One server-side batch: reserve 80/20 focus/normal slots, then fill vacancies.

    The ratio is loaded from app_settings within the same SQL statement. Priority
    never changes scheduling, and sleeping/known/deleted words are excluded.
    """
    limit=int(limit)
    if not 1 <= limit <= 50:raise ValueError('每批複習須為1至50詞')
    language_clause=' AND v.language=?' if lang else ''
    args=[today]
    if lang:args.append(lang)
    # ROW_NUMBER ranks all due words in each mode; winners chooses a first tier
    # (reserved quota) and uses remaining rows only to fill unused slots.
    sql=f"""
    WITH settings AS (
       SELECT COALESCE((SELECT CAST(value AS INTEGER) FROM app_settings
           WHERE key='review_focus_percent'),80) AS focus_percent
    ), ranked AS (
       SELECT v.id, v.review_mode,
           ROW_NUMBER() OVER (PARTITION BY v.review_mode
             ORDER BY r.due_date ASC,v.language ASC,v.term ASC,v.id ASC) AS rank_in_mode
       FROM vocabulary v JOIN review_progress r ON r.word_id=v.id
       WHERE v.status='active' AND v.review_mode IN ('focus','normal')
         AND r.due_date<=?{language_clause}
    ), chosen AS (
       SELECT ranked.id,
           CASE WHEN ranked.review_mode='focus' AND ranked.rank_in_mode <=
                     ((? * settings.focus_percent + 99) / 100)
                THEN 0
                WHEN ranked.review_mode='normal' AND ranked.rank_in_mode <=
                     (? - ((? * settings.focus_percent + 99) / 100))
                THEN 0 ELSE 1 END AS priority_tier
       FROM ranked CROSS JOIN settings
    )
    SELECT {QSELECT}{QFROM} JOIN chosen ON chosen.id=v.id
    ORDER BY chosen.priority_tier ASC,
      CASE v.review_mode WHEN 'focus' THEN 0 ELSE 1 END,
      r.due_date ASC,v.language ASC,v.term ASC,v.id ASC
    LIMIT ?
    """
    args.extend([limit,limit,limit,limit])
    with connection() as c:
        return decorate(dicts(c.execute(sql,args)),today)


def _library_where(lang=None,query='',starred=False,status='active',review_mode='all'):
    q=' WHERE 1=1';args=[]
    if status!='all':q+=' AND v.status=?';args.append(status)
    else:q+=" AND v.status!='deleted'"
    if lang:q+=' AND v.language=?';args.append(lang)
    if query:q+=' AND (v.term LIKE ? OR v.meaning_zh LIKE ? OR v.example LIKE ?)';args.extend(['%'+query+'%']*3)
    if starred:q+=' AND b.word_id IS NOT NULL'
    if review_mode=='graduation':q+=" AND v.status='active' AND v.graduation_pending=1"
    elif review_mode!='all':q+=' AND v.status=\'active\' AND v.review_mode=?';args.append(review_mode)
    return q,args

LIBRARY_SORTS={
    'newest':'v.created_at DESC,v.id DESC',
    'oldest':'v.created_at ASC,v.id ASC',
    'alpha_asc':"CASE v.language WHEN 'en' THEN 0 WHEN 'ja' THEN 1 ELSE 2 END,v.sort_key ASC,v.term ASC,v.id ASC",
    'alpha_desc':"CASE v.language WHEN 'en' THEN 0 WHEN 'ja' THEN 1 ELSE 2 END,v.sort_key DESC,v.term DESC,v.id DESC",
    'due_asc':"CASE WHEN r.due_date IS NULL THEN 1 ELSE 0 END,r.due_date ASC,v.id ASC",
    'due_desc':"CASE WHEN r.due_date IS NULL THEN 1 ELSE 0 END,r.due_date DESC,v.id ASC",
    'repetitions_asc':'COALESCE(r.repetitions,0) ASC,v.created_at DESC,v.id ASC',
    'repetitions_desc':'COALESCE(r.repetitions,0) DESC,v.created_at DESC,v.id ASC',
    'priority':"CASE v.review_mode WHEN 'focus' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,v.created_at DESC,v.id ASC",
    # Sort existing free-text part_of_speech globally, BEFORE pagination. Empty
    # labels are always last; original spellings are preserved for editing.
    'pos_asc':"CASE WHEN TRIM(COALESCE(v.part_of_speech,''))='' THEN 1 ELSE 0 END, LOWER(TRIM(v.part_of_speech)) COLLATE NOCASE ASC, v.sort_key ASC, v.id ASC",
    'pos_desc':"CASE WHEN TRIM(COALESCE(v.part_of_speech,''))='' THEN 1 ELSE 0 END, LOWER(TRIM(v.part_of_speech)) COLLATE NOCASE DESC, v.sort_key ASC, v.id ASC",
}

def mastery_sort_expression():
    # Matches the heuristic reported on the vocabulary card. Day difference is
    # integer calendar days, not clock-time; known=100, pending=0.
    reps='MAX(0,COALESCE(r.repetitions,0))'
    days='MAX(0,COALESCE(r.interval_days,0))'
    ease='COALESCE(r.ease,2.5)'
    overdue="MAX(0,CAST(julianday(?) - julianday(r.due_date) AS INTEGER))"
    score=f'12*MIN({reps},5)+7*LOG2(1+{days})+6*MAX(0,MIN(1,{ease}-1.8))-MIN(45,{overdue}*2)'
    return f"CASE WHEN v.status='known' THEN 100 WHEN v.status!='active' OR r.due_date IS NULL THEN 0 ELSE MAX(0,MIN(99,ROUND({score}))) END"

def fetch_library(lang=None,query='',starred=False,limit=100,offset=0,status='active',today=None,review_mode='all',sort='newest'):
    if sort not in (*LIBRARY_SORTS,'mastery_asc','mastery_desc'):
        raise ValueError('不支援的詞庫排序方式')
    day=today or date.today().isoformat()
    with connection() as c:
        clause,args=_library_where(lang,query,starred,status,review_mode)
        ordering=LIBRARY_SORTS.get(sort)
        if sort in ('mastery_asc','mastery_desc'):
            ordering=mastery_sort_expression()+(' ASC' if sort=='mastery_asc' else ' DESC')+',v.id ASC'
            args.append(day)
        q=f'SELECT {QSELECT}{QFROM}'+clause+' ORDER BY '+ordering+' LIMIT ? OFFSET ?'
        args.extend([limit,offset])
        return decorate(dicts(c.execute(q,args)),day)

def matching_active_ids(lang=None,query='',starred=False,status='active',review_mode='all',max_items=5000):
    with connection() as c:
        clause,args=_library_where(lang,query,starred,status,review_mode)
        query_text='SELECT v.id FROM vocabulary v LEFT JOIN bookmarks b ON b.word_id=v.id'+clause+" AND v.status='active' ORDER BY v.created_at DESC,v.id LIMIT ?"
        rows=c.execute(query_text,(*args,max_items+1)).fetchall()
    if len(rows)>max_items:raise ValueError(f'符合條件的詞彙超過{max_items}個，請先縮小篩選範圍')
    return [r[0] for r in rows]

REVIEW_MODES=('focus','normal','sleep')

FOCUS_PERCENTS=(50,60,70,80,90)

def get_review_settings(day):
    """Unlimited daily reviews; 50 per batch; configurable focus allocation."""
    with connection() as c:
        row=c.execute("""SELECT
            (SELECT count(*) FROM review_daily_completed WHERE day=?),
            COALESCE((SELECT CAST(value AS INTEGER) FROM app_settings
              WHERE key='review_focus_percent'),80)""",(day,)).fetchone()
    return {'review_done_today':int(row[0]),'review_batch_size':50,
            'focus_percent':int(row[1])}

def set_review_focus_percent(percent):
    if type(percent) is not int or percent not in FOCUS_PERCENTS:
        raise ValueError('重點複習比例只支援50、60、70、80或90%')
    with connection() as c:
        c.execute("INSERT INTO app_settings(key,value) VALUES('review_focus_percent',?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(percent),))
    return {'focus_percent':percent,'normal_percent':100-percent}

def set_review_modes_bulk(word_ids,mode,dry_run=False):
    """Atomic, same-mode bulk update. Never alter due_date/review history."""
    if mode not in (*REVIEW_MODES,'known'):raise ValueError('無效的學習狀態')
    ids=list(dict.fromkeys(word_ids))
    if not 1<=len(ids)<=5000:raise ValueError('每次須選取1至5000個詞彙')
    if any(not isinstance(wid,str) or not (1<=len(wid)<=120) for wid in ids):raise ValueError('詞彙 ID 格式錯誤')
    with connection() as c:
        found=[]
        for offset in range(0,len(ids),300):
            chunk=ids[offset:offset+300]
            found.extend(c.execute('SELECT id,status FROM vocabulary WHERE id IN ('+','.join('?' for _ in chunk)+')',chunk).fetchall())
        if len(found)!=len(ids) or any(status!='active' for _,status in found):
            raise ValueError('部分單字已刪除、不在學習中或已認識；請重新選擇學習中詞彙')
        if not dry_run:
            stamp=now()
            for offset in range(0,len(ids),250):
                chunk=ids[offset:offset+250];w='('+','.join('?' for _ in chunk)+')'
                if mode=='known':
                    c.execute(f"UPDATE vocabulary SET status='known',known_at=?,graduation_pending=0,updated_at=? WHERE id IN {w}",[stamp,stamp,*chunk])
                else:
                    c.execute(f"UPDATE vocabulary SET review_mode=?,graduation_pending=0,sleep_started_on=CASE WHEN ?='sleep' THEN CASE WHEN review_mode='sleep' THEN sleep_started_on ELSE ? END ELSE '' END,updated_at=? WHERE id IN {w}",[mode,mode,stamp,stamp,*chunk])
    return {'selected':len(ids),'mode':mode,'dry_run':dry_run}

def _validate_bulk_delete_ids(word_ids,max_items=500):
    if not isinstance(word_ids,list) or not 1<=len(word_ids)<=max_items:
        raise ValueError(f'每次只能選取1至{max_items}個詞彙')
    if any(not isinstance(wid,str) or not (1<=len(wid)<=120) for wid in word_ids):
        raise ValueError('詞彙 ID 格式錯誤')
    if len(set(word_ids))!=len(word_ids):
        raise ValueError('請勿重複提交相同詞彙')
    return word_ids


def _delete_selected_info(c,ids,expected):
    rows=[]
    for offset in range(0,len(ids),100):
        part=ids[offset:offset+100]
        rows.extend(c.execute(
            'SELECT id,language,term,status FROM vocabulary WHERE id IN ('+
            ','.join('?' for _ in part)+')',part).fetchall())
    if len(rows)!=len(ids) or any(r[3] not in expected for r in rows):
        raise ValueError('部分詞彙已不存在或狀態改變；請重新整理後再試')
    counts={lang:sum(row[1]==lang for row in rows) for lang in LANGS}
    preview=[{'language':row[1],'term':row[2]} for row in rows[:10]]
    return {'selected':len(ids),'by_language':counts,'examples':preview}


def delete_words_bulk(word_ids,dry_run=False):
    """Reversible delete: hide cards, keep all history and no-repeat registry.

    The row's former status is saved; re-importing into ANOTHER language is
    allowed because registry reservations are keyed by language. Keeping the
    same-language historical alias preserves TriWords permanent deduplication.
    """
    ids=_validate_bulk_delete_ids(word_ids)
    with connection() as c:
        result=_delete_selected_info(c,ids,('active','known','pending'))
        if not dry_run:
            stamp=now()
            for offset in range(0,len(ids),100):
                part=ids[offset:offset+100]
                marks=','.join('?' for _ in part)
                c.execute(
                    "UPDATE vocabulary SET deleted_from_status=status,status='deleted',"
                    "deleted_at=?,updated_at=? WHERE id IN ("+marks+") AND status IN ('active','known','pending')",
                    [stamp,stamp,*part])
    return {**result,'dry_run':bool(dry_run),'reversible':True}


def restore_words_bulk(word_ids,dry_run=False):
    """Restore tombstoned words without changing due dates or review history."""
    ids=_validate_bulk_delete_ids(word_ids)
    with connection() as c:
        result=_delete_selected_info(c,ids,('deleted',))
        if not dry_run:
            stamp=now()
            for offset in range(0,len(ids),100):
                part=ids[offset:offset+100]
                marks=','.join('?' for _ in part)
                c.execute(
                    "UPDATE vocabulary SET status=CASE "
                    "WHEN deleted_from_status IN ('active','known','pending') THEN deleted_from_status "
                    "ELSE 'pending' END,deleted_from_status='',deleted_at='',updated_at=? "
                    "WHERE id IN ("+marks+") AND status='deleted'",
                    [stamp,*part])
    return {**result,'dry_run':bool(dry_run),'restored':not dry_run}


def fetch_pending(limit=100):
    with connection() as c:
        return decorate(dicts(c.execute(f"SELECT {QSELECT}{QFROM} WHERE v.status='pending' ORDER BY v.created_at,v.id LIMIT ?",(limit,))),date.today().isoformat())
def get_word(wid,today=None):
    with connection() as c:
        rows=dicts(c.execute(f'SELECT {QSELECT}{QFROM} WHERE v.id=?',(wid,)))
        return decorate(rows,today or date.today().isoformat())[0] if rows else None

def registry_keys(lang):
    with connection() as c:return {r[0] for r in c.execute('SELECT normalized_term FROM term_registry WHERE language=?',(lang,)).fetchall()}
def recent_terms(lang,limit=180):
    with connection() as c:
        return [r[0] for r in c.execute('SELECT v.term FROM term_registry k JOIN vocabulary v ON v.id=k.word_id WHERE k.language=? ORDER BY k.registered_at DESC LIMIT ?',(lang,limit)).fetchall()]

def start_review(c,wid,today):
    c.execute('INSERT OR IGNORE INTO review_progress(word_id,repetitions,interval_days,ease,due_date,last_reviewed_at) VALUES(?,0,0,2.5,?,?)',(wid,today,now()))

def add_manual(lang,term,mode,context='',values=None,today=None):
    if lang not in LANGS or mode not in ('ai','manual'):raise ValueError('語言或錄入方式不正確')
    values=values or {}
    if mode=='manual' and not str(values.get('meaning_zh','')).strip():raise ValueError('手動錄入必須提供中文釋義')
    wid=str(uuid.uuid4());created=now()
    contents={k:str(values.get(k,'')).strip() for k in FIELDS};contents['term']=term.strip()
    with connection() as c:
        norm=reserve(c,lang,term,wid)
        status='pending' if mode=='ai' else 'active'
        c.execute('INSERT INTO vocabulary(id,language,term,reading,part_of_speech,meaning_zh,example,example_zh,level,topic,created_at,normalized_term,source,status,context_sentence,updated_at,sort_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (wid,lang,*(contents[k] for k in FIELDS),created,norm,'manual',status,context.strip(),created,sort_key(lang,contents['term'],contents['reading'])))
        if status=='active':start_review(c,wid,today or date.today().isoformat())
    return wid,status

def bulk_add_pending(entries):
    """Save up to 100 language/term pairs in one transaction, without AI calls.

    Existing and same-import duplicates are reported, not overwritten. Registry
    and vocabulary writes are both committed or both rolled back on error.
    Uses grouped SQL to avoid an HTTP round-trip per imported word on Turso.
    """
    if not 1 <= len(entries) <= 100:
        raise ValueError('每次只能匯入1至100個單字')
    candidates=[];skipped=[];seen=set()
    base=datetime.now(timezone.utc)
    for i,item in enumerate(entries,1):
        lang=item.get('language')
        term=item.get('term','')
        if lang not in LANGS or not isinstance(term,str):
            raise ValueError(f'第{i}行的語言或詞彙無效')
        term=term.strip()
        if not term or len(term)>120:
            raise ValueError(f'第{i}行的單字必須為1至120個字元')
        normalized=normalize(term)
        if not normalized:
            raise ValueError(f'第{i}行的單字不得為空白')
        key=(lang,normalized)
        if key in seen:
            skipped.append({'row':i,'language':lang,'term':term,'reason':'這一批已有相同詞彙'})
            continue
        seen.add(key)
        # Preserve the order of the submitted words for the FIFO five-word AI queue.
        stamp=(base+timedelta(microseconds=i)).isoformat()
        candidates.append((i,lang,term,normalized,str(uuid.uuid4()),stamp))

    inserted_ids=set()
    with connection() as c:
        # Keep comfortably below older SQLite 999-parameter limits.
        for offset in range(0,len(candidates),75):
            group=candidates[offset:offset+75]
            placeholders=','.join('(?,?,?,?)' for _ in group)
            sql=('INSERT OR IGNORE INTO term_registry'
                 '(language,normalized_term,word_id,registered_at) VALUES '
                 + placeholders + ' RETURNING word_id')
            params=[]
            for _,lang,term,norm,wid,stamp in group:
                params.extend((lang,norm,wid,stamp))
            inserted_ids.update(row[0] for row in c.execute(sql,params).fetchall())

        additions=[]
        for i,lang,term,norm,wid,stamp in candidates:
            if wid in inserted_ids:
                additions.append((wid,lang,term,*(['']*7),stamp,norm,'manual','pending','',stamp,sort_key(lang,term)))
            else:
                skipped.append({'row':i,'language':lang,'term':term,'reason':'詞庫已有此詞（包括已認識詞）'})
        columns='id,language,term,reading,part_of_speech,meaning_zh,example,example_zh,level,topic,created_at,normalized_term,source,status,context_sentence,updated_at,sort_key'
        for offset in range(0,len(additions),20):
            group=additions[offset:offset+20]
            placeholders=','.join('('+','.join('?' for _ in range(17))+')' for _ in group)
            params=[val for row in group for val in row]
            c.execute('INSERT INTO vocabulary('+columns+') VALUES '+placeholders,params)

    skipped.sort(key=lambda r:r['row'])
    return {'added':len(additions),'skipped':len(skipped),
            'input_count':len(entries),'skipped_items':skipped}

def update_word(wid,values,context=None,activate=False,today=None):
    if set(values)-set(FIELDS):raise ValueError('包含不支援的編輯欄位')
    with connection() as c:
        old=c.execute('SELECT language,term,normalized_term,status,meaning_zh,reading FROM vocabulary WHERE id=?',(wid,)).fetchone()
        if not old:raise KeyError('詞彙不存在')
        lang,term,old_norm,status,old_meaning,old_reading=old
        if status=='deleted':raise KeyError('回收區詞彙請先還原')
        new_term=str(values.get('term',term)).strip()
        if not new_term:raise ValueError('單字不得留空')
        norm=normalize(new_term)
        if norm!=old_norm:reserve(c,lang,new_term,wid) # never release old spelling
        updates={'term':new_term,'normalized_term':norm,'updated_at':now(), 'sort_key':sort_key(lang,new_term,values.get('reading',old_reading))}
        updates.update({k:str(v).strip() for k,v in values.items() if k!='term'})
        if context is not None:updates['context_sentence']=context.strip()
        if activate and status=='pending':
            if not str(updates.get('meaning_zh',old_meaning)).strip():raise ValueError('需要中文釋義才能開始背誦')
            updates['status']='active';start_review(c,wid,today or date.today().isoformat())
        clauses=','.join(k+'=?' for k in updates)
        c.execute(f'UPDATE vocabulary SET {clauses} WHERE id=?',(*updates.values(),wid))
    return wid

def mark_known(wid):
    with connection() as c:
        if not c.execute("SELECT 1 FROM vocabulary WHERE id=? AND status!='deleted'",(wid,)).fetchone():raise KeyError('詞彙不存在')
        c.execute("UPDATE vocabulary SET status='known',known_at=?,graduation_pending=0,updated_at=? WHERE id=?",(now(),now(),wid))
    return wid

def requeue(wid):
    with connection() as c:
        if not c.execute("SELECT 1 FROM vocabulary WHERE id=? AND status!='deleted'",(wid,)).fetchone():raise KeyError('詞彙不存在')
        c.execute("UPDATE vocabulary SET status='pending',review_mode='normal',graduation_pending=0,sleep_started_on='',known_at='',updated_at=? WHERE id=?",(now(),wid))
        c.execute('DELETE FROM review_progress WHERE word_id=?',(wid,)) # preserve history for auditing
    return wid

def save_ai_completed(items,expected,day):
    """Atomic ten-word batch commit; verify each original term remains pending.

    Used by both the Vercel manual endpoint and the GitHub batch worker.
    Never overwrite edited, deleted, or already-completed words.
    """
    if not 1<=len(expected)<=10 or len({wid for wid,_,_ in expected})!=len(expected):
        raise ValueError('每批必須是1至10個不重複的詞彙')
    with connection() as c:
        placeholders=','.join('?' for _ in expected)
        rows=c.execute(f'SELECT id,language,term,status FROM vocabulary WHERE id IN ({placeholders})',
                       tuple(wid for wid,_,_ in expected)).fetchall()
        existing={row[0]:(row[1],row[2],row[3]) for row in rows}
        if any(existing.get(wid)!=(lang,term,'pending') for wid,lang,term in expected):
            raise RuntimeError('生字清單已有變化，已保留該批資料，請稍後重試')
        for wid,lang,term in expected:
            d=items[wid]
            c.execute("UPDATE vocabulary SET reading=?,part_of_speech=?,meaning_zh=?,example=?,example_zh=?,level=?,topic=?,status='active',known_at='',updated_at=?,sort_key=? WHERE id=? AND status='pending'",
                      (d['reading'],d['part_of_speech'],d['meaning_zh'],d['example'],d['example_zh'],d['level'],d['topic'],now(),sort_key(lang,term,d['reading']),wid))
            start_review(c,wid,day)
    return len(expected)

def save_daily(day,lang,words):
    if len(words)!=10:raise ValueError('每個語言每日應有10詞')
    with connection() as c:
        count=c.execute('SELECT count(*) FROM daily_lessons WHERE lesson_date=? AND language=?',(day,lang)).fetchone()[0]
        if count==10:return 'skip'
        if count:raise RuntimeError('該日詞包不完整；為保護既有資料不自動覆蓋')
        for i,w in enumerate(words,1):
            wid=str(uuid.uuid4());norm=reserve(c,lang,w['term'],wid);created=now()
            c.execute('INSERT INTO vocabulary(id,language,term,reading,part_of_speech,meaning_zh,example,example_zh,level,topic,created_at,normalized_term,source,status,updated_at,sort_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (wid,lang,*(w[k] for k in FIELDS),created,norm,'daily','active',created,sort_key(lang,w['term'],w['reading'])))
            c.execute('INSERT INTO daily_lessons(lesson_date,language,word_id,ordinal) VALUES(?,?,?,?)',(day,lang,wid,i))
    return 'saved'

def set_bookmark(wid,enabled):
    with connection() as c:
        if not c.execute("SELECT 1 FROM vocabulary WHERE id=? AND status!='deleted'",(wid,)).fetchone():raise KeyError('詞彙不存在')
        if enabled:c.execute('INSERT OR IGNORE INTO bookmarks(word_id,created_at) VALUES(?,?)',(wid,now()))
        else:c.execute('DELETE FROM bookmarks WHERE word_id=?',(wid,))
    return {'id':wid,'bookmarked':enabled}

def calculate_next(previous,rating,today):
    reps=int(previous[0]) if previous else 0;prior=int(previous[1]) if previous else 0;ease=float(previous[2]) if previous else 2.5
    if rating=='again':reps,interval,ease=0,1,max(1.3,ease-0.2)
    elif rating=='hard':reps,interval,ease=reps+1,max(1,round(prior*1.25)) if prior else 1,max(1.3,ease-0.15)
    elif rating=='good':
        reps+=1;interval=1 if reps==1 else (6 if reps==2 else max(1,round(prior*ease)))
    elif rating=='easy':
        reps+=1;ease+=0.15;interval=4 if reps==1 else max(5,round(max(prior,1)*ease*1.3))
    else:raise ValueError('未知評分')
    return reps,interval,round(ease,3),(date.fromisoformat(today)+timedelta(days=interval)).isoformat()

def _long_interval_success(previous_reviewed_at,stamp):
    """Require 30 *actual* elapsed days, not a forecast interval or due date.

    A recent intervening review disqualifies graduation even when an older good
    review happened over 30 days ago. Old date-only records are supported.
    """
    if not previous_reviewed_at:return False
    try:
        earlier=datetime.fromisoformat(str(previous_reviewed_at).replace('Z','+00:00'))
        later=datetime.fromisoformat(stamp)
        if earlier.tzinfo is not None and later.tzinfo is not None:
            return later-earlier>=timedelta(days=30)
        return later.date()-earlier.date()>=timedelta(days=30)
    except (ValueError,TypeError):return False


def review_word(wid,rating,request_id,today,source='today'):
    if rating not in ('again','hard','good','easy'):raise ValueError('未知評分')
    if source not in ('today','review'):raise ValueError('無效的複習來源')
    if not request_id or len(request_id)>120:raise ValueError('request_id 格式不正確')
    with connection() as c:
        row=c.execute('SELECT status,review_mode,term FROM vocabulary WHERE id=?',(wid,)).fetchone()
        if not row:raise KeyError('詞彙不存在')
        if row[0]!='active':raise ValueError('待補全／已認識單字不可評分')
        if c.execute('SELECT 1 FROM review_history WHERE id=?',(request_id,)).fetchone():
            old=c.execute('SELECT due_date,interval_days FROM review_progress WHERE word_id=?',(wid,)).fetchone()
            return {'word_id':wid,'due_date':old[0] if old else None,
                    'interval_days':old[1] if old else None,'duplicate':True,'graduated':False}
        if source=='review':
            eligibility=c.execute('SELECT v.review_mode,r.due_date FROM vocabulary v LEFT JOIN review_progress r ON r.word_id=v.id WHERE v.id=?',(wid,)).fetchone()
            if not eligibility or eligibility[0]=='sleep' or not eligibility[1] or eligibility[1]>today:
                raise ValueError('此詞彙目前不在可複習清單中')
        prev=c.execute('SELECT repetitions,interval_days,ease,last_reviewed_at FROM review_progress WHERE word_id=?',(wid,)).fetchone()
        reps,interval,ease,due=calculate_next(prev,rating,today)
        stamp=now()
        # Only the final successful review after >=30 real days can graduate a
        # focus word. A high score/long scheduled interval alone is insufficient.
        projected=12*min(reps,5)+7*math.log2(1+interval)+6*max(0,min(1,ease-1.8))
        graduated=(row[1]=='focus' and rating in ('good','easy') and reps>=5
                   and min(99,round(projected))>=90
                   and prev is not None and _long_interval_success(prev[3],stamp))
        c.execute('INSERT INTO review_progress(word_id,repetitions,interval_days,ease,due_date,last_reviewed_at) VALUES(?,?,?,?,?,?) ON CONFLICT(word_id) DO UPDATE SET repetitions=excluded.repetitions,interval_days=excluded.interval_days,ease=excluded.ease,due_date=excluded.due_date,last_reviewed_at=excluded.last_reviewed_at',(wid,reps,interval,ease,due,stamp))
        c.execute('INSERT INTO review_history(id,word_id,rating,reviewed_at) VALUES(?,?,?,?)',(request_id,wid,rating,stamp))
        if graduated:
            c.execute("UPDATE vocabulary SET review_mode='normal',graduation_pending=1,graduated_at=?,updated_at=? WHERE id=? AND status='active' AND review_mode='focus'",(stamp,stamp,wid))
        if source=='review':
            c.execute('INSERT OR IGNORE INTO review_daily_completed(day,word_id,reviewed_at) VALUES(?,?,?)',(today,wid,stamp))
    return {'word_id':wid,'due_date':due,'interval_days':interval,
            'duplicate':False,'graduated':graduated,'graduation_pending':graduated,
            'term':row[2] if graduated else None}


def decide_graduation(wid,choice):
    """User alone decides whether a graduated word becomes 'known'."""
    if choice not in ('known','keep'):raise ValueError('畢業決定只支援 known 或 keep')
    with connection() as c:
        row=c.execute('SELECT status,graduation_pending FROM vocabulary WHERE id=?',(wid,)).fetchone()
        if not row:raise KeyError('詞彙不存在')
        if row[0]!='active' or not row[1]:raise ValueError('這個詞目前不在待確認畢業清單')
        stamp=now()
        if choice=='known':
            c.execute("UPDATE vocabulary SET status='known',known_at=?,graduation_pending=0,updated_at=? WHERE id=?",(stamp,stamp,wid))
        else:
            c.execute('UPDATE vocabulary SET graduation_pending=0,updated_at=? WHERE id=?',(stamp,wid))
    return {'word_id':wid,'choice':choice}


def today_stats(today):
    """One remote SQL round trip for dashboard and daily review statistics."""
    statement = """
    SELECT
      (SELECT count(*) FROM daily_lessons d JOIN vocabulary v ON v.id=d.word_id
         WHERE d.lesson_date=? AND v.status='active' AND v.review_mode!='sleep'),
      (SELECT count(*) FROM review_progress r JOIN vocabulary v ON v.id=r.word_id
         WHERE r.due_date<=? AND v.status='active' AND v.review_mode!='sleep'),
      (SELECT count(DISTINCT h.word_id) FROM review_history h
         JOIN daily_lessons d ON d.word_id=h.word_id WHERE d.lesson_date=?),
      (SELECT count(*) FROM vocabulary WHERE status='pending'),
      (SELECT count(*) FROM vocabulary WHERE status='known'),
      (SELECT count(*) FROM review_progress r JOIN vocabulary v ON v.id=r.word_id
         WHERE r.due_date<=? AND v.status='active' AND v.review_mode='focus'),
      (SELECT count(*) FROM review_progress r JOIN vocabulary v ON v.id=r.word_id
         WHERE r.due_date<=? AND v.status='active' AND v.review_mode='normal'),
      (SELECT count(*) FROM vocabulary WHERE status='active' AND review_mode='sleep'),
      (SELECT count(*) FROM vocabulary WHERE status='active'),
      (SELECT count(*) FROM review_daily_completed WHERE day=?),
      (SELECT count(*) FROM vocabulary WHERE status='active' AND graduation_pending=1)
    """
    with connection() as c:
        row=c.execute(statement, (today,today,today,today,today,today)).fetchone()
    data=dict(zip(('new_words','due_reviews','studied_today','pending','known',
                   'focus_due','normal_due','sleeping','active_total',
                   'review_done_today','graduation_pending_count'),row))
    return data

def daily_counts(day):
    """Counts assigned daily words regardless of active/known status."""
    with connection() as c:
        rows=c.execute('SELECT language,count(*) FROM daily_lessons WHERE lesson_date=? GROUP BY language',(day,)).fetchall()
    out={lang:0 for lang in LANGS}
    for lang,count in rows:
        if lang in out:out[lang]=int(count)
    return out

def reserve_daily_dispatch(day,stamp,cooldown_seconds=600):
    """Atomic cooldown stored in Turso, not a serverless process local variable."""
    with connection() as c:
        c.execute('CREATE TABLE IF NOT EXISTS daily_dispatch_guard (lesson_date TEXT PRIMARY KEY,requested_at INTEGER NOT NULL)')
        rows=c.execute('''
            INSERT INTO daily_dispatch_guard (lesson_date,requested_at) VALUES (?,?)
            ON CONFLICT (lesson_date) DO UPDATE SET requested_at=excluded.requested_at
              WHERE daily_dispatch_guard.requested_at <= ?
            RETURNING requested_at
        ''',(day,stamp,stamp-cooldown_seconds)).fetchall()
        return bool(rows)

def release_daily_dispatch(day,stamp):
    with connection() as c:
        c.execute('DELETE FROM daily_dispatch_guard WHERE lesson_date=? AND requested_at=?',(day,stamp))



# v1.2: Durable, user-triggered batch completion. No scheduled run is created.
_BULK_READY=False
_BULK_LOCK=threading.Lock()

class BulkJobConflict(ValueError):
    pass

def ensure_bulk_schema():
    """Small additive schema, installed only when bulk generation is used."""
    global _BULK_READY
    if _BULK_READY:return
    with _BULK_LOCK:
        if _BULK_READY:return
        with connection() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS bulk_generation_jobs (
                id TEXT PRIMARY KEY,
                requested INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','failed','completed','cancelled','cancelling')),
                lock_key TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS bulk_generation_items (
                job_id TEXT NOT NULL, word_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                PRIMARY KEY(job_id,ordinal), UNIQUE(job_id,word_id)
            )""")
            c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_bulk_one_active
                ON bulk_generation_jobs(lock_key)
                WHERE status IN ('queued','running','failed','cancelling')""")
        _BULK_READY=True

def _bulk_summary(c,jobrow):
    if not jobrow:return None
    jid,requested,status,created,updated,error,attempts=jobrow
    rows=c.execute("""SELECT v.status, COUNT(*) FROM bulk_generation_items i
       JOIN vocabulary v ON v.id=i.word_id WHERE i.job_id=? GROUP BY v.status""",(jid,)).fetchall()
    counts={k:int(v) for k,v in rows}
    remaining=counts.get('pending',0)
    completed=counts.get('active',0)
    skipped=max(0,requested-completed-remaining)
    return {'id':jid,'requested':int(requested),'status':status,'completed':completed,
            'remaining':remaining,'skipped':skipped,'attempts':attempts,'error':error,
            'created_at':created,'updated_at':updated}

def latest_bulk_job():
    ensure_bulk_schema()
    with connection() as c:
        row=c.execute("""SELECT id,requested,status,created_at,updated_at,error,attempts
          FROM bulk_generation_jobs ORDER BY
             CASE WHEN status IN ('queued','running','failed','cancelling') THEN 0 ELSE 1 END,
             created_at DESC LIMIT 1""").fetchone()
        return _bulk_summary(c,row)

def bulk_job_active():
    ensure_bulk_schema()
    with connection() as c:
        return bool(c.execute("SELECT 1 FROM bulk_generation_jobs WHERE status IN ('queued','running','cancelling') LIMIT 1").fetchone())

def create_bulk_job(count):
    if count not in (10,50,100):raise ValueError('一次只能選10、50或100詞')
    ensure_bulk_schema()
    jid=str(uuid.uuid4())
    with connection() as c:
        existing=c.execute("SELECT id FROM bulk_generation_jobs WHERE status IN ('queued','running','failed','cancelling') LIMIT 1").fetchone()
        if existing:raise BulkJobConflict('仍有進行中或未完成的大量生成工作，請先查看進度、繼續或取消')
        ids=[row[0] for row in c.execute("SELECT id FROM vocabulary WHERE status='pending' ORDER BY created_at,id LIMIT ?",(count,)).fetchall()]
        if not ids:return None
        try:
            c.execute("INSERT INTO bulk_generation_jobs(id,requested,status,created_at,updated_at) VALUES(?,?,'queued',?,?)",(jid,len(ids),now(),now()))
        except Exception as exc:
            if 'unique' in str(exc).lower():raise BulkJobConflict('已有另一個大量生成任務，請先刷新進度') from exc
            raise
        # One SQL statement instead of up to 100 remote INSERT round trips.
        # This is important on Vercel, where Turso latency multiplies per request.
        c.execute('''INSERT INTO bulk_generation_items(job_id,word_id,ordinal)
           SELECT ?, id, ROW_NUMBER() OVER (ORDER BY created_at,id)
           FROM vocabulary WHERE status='pending'
           ORDER BY created_at,id LIMIT ?''',(jid,len(ids)))
        actual=c.execute('SELECT count(*) FROM bulk_generation_items WHERE job_id=?',(jid,)).fetchone()[0]
        if actual!=len(ids):
            raise RuntimeError('建立工作期間生字庫已改變；未建立不完整工作，請重新提交')
    return {'id':jid,'requested':len(ids)}

def claim_bulk_job(jid):
    ensure_bulk_schema()
    with connection() as c:
        rows=c.execute("UPDATE bulk_generation_jobs SET status='running',attempts=attempts+1,updated_at=? WHERE id=? AND status='queued' RETURNING id",(now(),jid)).fetchall()
        return bool(rows)

def next_bulk_batch(jid,limit=10):
    if not 1<=limit<=10:raise ValueError('bulk batch limit is 1..10')
    ensure_bulk_schema()
    with connection() as c:
        row=c.execute('SELECT status FROM bulk_generation_jobs WHERE id=?',(jid,)).fetchone()
        if not row or row[0]!='running':return []
        ids=[r[0] for r in c.execute("""SELECT i.word_id FROM bulk_generation_items i
              JOIN vocabulary v ON v.id=i.word_id
              WHERE i.job_id=? AND v.status='pending' ORDER BY i.ordinal LIMIT ?""",(jid,limit)).fetchall()]
        if not ids:return []
        placeholders=','.join('?' for _ in ids)
        # Keep the original job order while decorating words for Gemini.
        rows=dicts(c.execute(f'SELECT {QSELECT}{QFROM} WHERE v.id IN ({placeholders})',tuple(ids)))
        by_id={r['id']:r for r in decorate(rows,date.today().isoformat())}
        return [by_id[wid] for wid in ids if wid in by_id]

def set_bulk_job_status(jid,status,error=''):
    if status not in ('completed','failed'):raise ValueError('invalid bulk terminal status')
    ensure_bulk_schema()
    with connection() as c:
        c.execute("UPDATE bulk_generation_jobs SET status=?,error=?,updated_at=? WHERE id=? AND status='running'",(status,str(error)[:800],now(),jid))

def fail_bulk_job(jid,error):
    ensure_bulk_schema()
    with connection() as c:
        c.execute("UPDATE bulk_generation_jobs SET status='failed',error=?,updated_at=? WHERE id=? AND status='queued'",(str(error)[:800],now(),jid))

def resume_bulk_job(jid):
    ensure_bulk_schema()
    with connection() as c:
        row=c.execute('SELECT status FROM bulk_generation_jobs WHERE id=?',(jid,)).fetchone()
        if not row:raise KeyError('找不到大量生成工作')
        if row[0]!='failed':raise ValueError('只有失敗的工作可以重新提交')
        c.execute("UPDATE bulk_generation_jobs SET status='queued',error='',updated_at=? WHERE id=? AND status='failed'",(now(),jid))

def cancel_bulk_job(jid):
    ensure_bulk_schema()
    with connection() as c:
        row=c.execute('SELECT status FROM bulk_generation_jobs WHERE id=?',(jid,)).fetchone()
        if not row:raise KeyError('找不到大量生成工作')
        if row[0] not in ('failed','queued','running','cancelling'):raise ValueError('這個工作已完成或取消')
        if row[0]=='running':
            c.execute("UPDATE bulk_generation_jobs SET status='cancelling',updated_at=? WHERE id=?",(now(),jid))
        elif row[0]!='cancelling':
            c.execute("UPDATE bulk_generation_jobs SET status='cancelled',updated_at=? WHERE id=?",(now(),jid))

def finish_bulk_cancellation(jid):
    ensure_bulk_schema()
    with connection() as c:
        c.execute("UPDATE bulk_generation_jobs SET status='cancelled',updated_at=? WHERE id=? AND status='cancelling'",(now(),jid))
