"""Single-user FastAPI web app. Run with: uvicorn app:app --reload."""
import base64
import json
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, quote
from urllib.request import Request as UrlRequest, urlopen
from urllib.error import HTTPError, URLError
import re
from zoneinfo import ZoneInfo
from typing import Literal

from fastapi import FastAPI, Depends, HTTPException, Request, Response, Cookie
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db

ROOT = Path(__file__).resolve().parent
app = FastAPI(title="三語日課 API", docs_url=None, redoc_url=None)
# Vercel serves public/static/* via its CDN. Do not force a public/ directory
# to exist inside the Python function bundle at import time.
if not os.getenv('VERCEL'):
    app.mount('/static', StaticFiles(directory=str(ROOT / 'public')), name='static')

def current_date():
    return datetime.now(ZoneInfo(os.getenv('APP_TIMEZONE','Asia/Hong_Kong'))).date().isoformat()

def credentials():
    pwd = os.getenv('APP_PASSWORD', '')
    secret = os.getenv('SESSION_SECRET', '')
    if len(pwd)<12 or len(secret)<32:
        raise HTTPException(503,'尚未設定 APP_PASSWORD（至少12字元）及 SESSION_SECRET（至少32字元）')
    return pwd, secret

def signed_cookie(secret, max_age=30*86400):
    stamp=str(int(time.time()+max_age))
    digest=hmac.new(secret.encode(), stamp.encode(), hashlib.sha256).hexdigest()
    return f'{stamp}.{digest}'

def read_cookie(value, secret):
    try:
        stamp,mac=value.split('.',1)
        if not stamp.isdecimal() or int(stamp)<time.time(): return False
        expect=hmac.new(secret.encode(),stamp.encode(),hashlib.sha256).hexdigest()
        return hmac.compare_digest(expect,mac)
    except Exception: return False

def auth(session: str|None=Cookie(None,alias='tri_session')):
    _, secret=credentials()
    if not session or not read_cookie(session, secret):
        raise HTTPException(401,'請先登入')
    return True

def same_origin(request:Request):
    origin=request.headers.get('origin','')
    if origin and urlparse(origin).netloc != request.headers.get('host',''):
        raise HTTPException(403,'跨網域操作已拒絕')
    if request.headers.get('sec-fetch-site') not in (None,'same-origin','none'):
        raise HTTPException(403,'跨網站操作已拒絕')

class Login(BaseModel):
    password: str

class Review(BaseModel):
    word_id: str
    rating: Literal['again','hard','good','easy']
    request_id: str = Field(min_length=1,max_length=120)
    source: Literal['today','review'] = 'today'

class BulkReviewMode(BaseModel):
    ids: list[str] = Field(min_length=1,max_length=5000)
    mode: Literal['focus','normal','sleep','known']
    dry_run: bool = False

class BulkWordDelete(BaseModel):
    ids: list[str] = Field(min_length=1,max_length=500)
    dry_run: bool = False

class ReviewFocusSetting(BaseModel):
    focus_percent: Literal[50,60,70,80,90]

class GraduationChoice(BaseModel):
    choice: Literal['known','keep']

class Bookmark(BaseModel):
    enabled: bool

class ManualWord(BaseModel):
    language: Literal['en','ja','es']
    term: str = Field(min_length=1,max_length=120)
    mode: Literal['ai','manual']
    context_sentence: str = Field(default='',max_length=1200)
    reading: str = Field(default='',max_length=1000)
    part_of_speech: str = Field(default='',max_length=1000)
    meaning_zh: str = Field(default='',max_length=1000)
    example: str = Field(default='',max_length=1000)
    example_zh: str = Field(default='',max_length=1000)
    level: str = Field(default='',max_length=1000)
    topic: str = Field(default='',max_length=1000)

class BulkWord(BaseModel):
    language: Literal['en','ja','es']
    term: str = Field(min_length=1,max_length=120)

class BulkImport(BaseModel):
    # AI generation is capped at ten per request; bulk import stays at 100.
    items: list[BulkWord] = Field(min_length=1,max_length=100)

class WordEdit(BaseModel):
    term: str | None = Field(default=None,min_length=1,max_length=120)
    reading: str | None = Field(default=None,max_length=1000)
    part_of_speech: str | None = Field(default=None,max_length=1000)
    meaning_zh: str | None = Field(default=None,max_length=1000)
    example: str | None = Field(default=None,max_length=1000)
    example_zh: str | None = Field(default=None,max_length=1000)
    level: str | None = Field(default=None,max_length=1000)
    topic: str | None = Field(default=None,max_length=1000)
    context_sentence: str | None = Field(default=None,max_length=1200)
    activate: bool = False

def ready():
    db.ensure_ready()

@app.middleware('http')
async def no_api_cache(request:Request,call_next):
    response=await call_next(request)
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control']='no-store'
    return response

@app.get('/')
def index():
    return FileResponse(ROOT/'public'/'index.html')

@app.get('/health')
def health(): return {'ok':True}

@app.post('/api/login')
def login(data:Login, response:Response, request:Request):
    same_origin(request)
    password,secret=credentials()
    if not hmac.compare_digest(data.password,password):
        raise HTTPException(401,'密碼錯誤')
    secure=request.headers.get('x-forwarded-proto',request.url.scheme)=='https'
    response.set_cookie('tri_session',signed_cookie(secret),max_age=30*86400,httponly=True,secure=secure,samesite='strict',path='/')
    return {'ok':True}

@app.post('/api/logout')
def logout(response:Response, request:Request):
    same_origin(request)
    response.delete_cookie('tri_session', path='/',samesite='strict')
    return {'ok':True}

@app.get('/api/me')
def me(_=Depends(auth)):
    return {'ok':True,'today':current_date(), 'timezone':os.getenv('APP_TIMEZONE','Asia/Hong_Kong')}

def valid_lang(lang):
    if lang not in ('en','ja','es',None): raise HTTPException(400,'不支援的語言')
    return lang

@app.get('/api/dashboard')
def dashboard(_=Depends(auth), __=Depends(ready)):
    return {'date':current_date(), **db.today_stats(current_date())}

@app.get('/api/lesson')
def lesson(date:str|None=None,lang:str|None=None,_=Depends(auth), __=Depends(ready)):
    valid_lang(lang)
    requested=date or current_date()
    try: datetime.strptime(requested,'%Y-%m-%d')
    except ValueError: raise HTTPException(400,'日期必須為 YYYY-MM-DD')
    if len(requested)!=10: raise HTTPException(400,'日期必須為 YYYY-MM-DD')
    return {'date':requested,'words':db.fetch_lesson(requested,lang)}

@app.get('/api/reviews')
def reviews(lang:str|None=None,limit:int=50,_=Depends(auth), __=Depends(ready)):
    valid_lang(lang)
    if limit<1 or limit>50:raise HTTPException(400,'每批複習須為1至50詞')
    return {'date':current_date(),'words':db.fetch_due(current_date(),lang,limit)}

@app.get('/api/library')
def library(lang:str|None=None,q:str='',bookmarked:bool=False,limit:int=100,offset:int=0,status:str='active',mode:str='all',sort:str='newest',_=Depends(auth), __=Depends(ready)):
    valid_lang(lang)
    if len(q)>100: raise HTTPException(400,'搜尋字詞過長')
    if limit<1 or limit>250 or offset<0 or offset>100000: raise HTTPException(400,'分頁參數不正確')
    if status not in ('active','known','pending','deleted','all'): raise HTTPException(400,'詞庫狀態不正確')
    if mode not in ('all','normal','focus','sleep','graduation'):raise HTTPException(400,'複習模式不正確')
    if sort not in (*db.LIBRARY_SORTS,'mastery_asc','mastery_desc'):raise HTTPException(400,'不支援的詞庫排序方式')
    return {'words':db.fetch_library(lang,q,bookmarked,limit,offset,status,current_date(),mode,sort)}

@app.get('/api/library/selection')
def library_selection(lang:str|None=None,q:str='',bookmarked:bool=False,status:str='active',mode:str='all',_=Depends(auth), __=Depends(ready)):
    valid_lang(lang)
    if len(q)>100 or status not in ('active','known','pending','all') or mode not in ('all','normal','focus','sleep','graduation'):
        raise HTTPException(400,'篩選參數不正確')
    try:ids=db.matching_active_ids(lang,q,bookmarked,status,mode)
    except ValueError as exc:raise HTTPException(400,str(exc))
    return {'ids':ids,'count':len(ids)}

@app.get('/api/review/settings')
def review_settings(_=Depends(auth), __=Depends(ready)):
    return db.get_review_settings(current_date())

@app.post('/api/review/settings')
def update_review_settings(data:ReviewFocusSetting,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:return db.set_review_focus_percent(data.focus_percent)
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.post('/api/words/review-mode/bulk')
def bulk_review_mode(data:BulkReviewMode,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:return db.set_review_modes_bulk(data.ids,data.mode,data.dry_run)
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.post('/api/words/delete/bulk')
def bulk_delete_words(data:BulkWordDelete,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:return db.delete_words_bulk(data.ids,data.dry_run)
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.post('/api/words/restore/bulk')
def bulk_restore_words(data:BulkWordDelete,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:return db.restore_words_bulk(data.ids,data.dry_run)
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.post('/api/review')
def review(data:Review,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try: return db.review_word(data.word_id,data.rating,data.request_id,current_date(),data.source)
    except KeyError: raise HTTPException(404,'詞彙不存在')
    except ValueError as e: raise HTTPException(400,str(e))

@app.post('/api/words/{word_id}/graduation')
def graduation_decision(word_id:str,data:GraduationChoice,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:result=db.decide_graduation(word_id,data.choice)
    except KeyError:raise HTTPException(404,'詞彙不存在')
    except ValueError as exc:raise HTTPException(409,str(exc))
    return {**result,'word':db.get_word(word_id,current_date())}

@app.post('/api/bookmark/{word_id}')
def bookmark(word_id:str, data:Bookmark, request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try: return db.set_bookmark(word_id,data.enabled)
    except KeyError: raise HTTPException(404,'詞彙不存在')

@app.get('/api/pending')
def pending(_=Depends(auth), __=Depends(ready)):
    words=db.fetch_pending(150)
    return {'words':words,'batch_count':min(10,len(words))}

@app.get('/api/words/{word_id}')
def get_word(word_id:str,_=Depends(auth), __=Depends(ready)):
    word=db.get_word(word_id,current_date())
    if not word:raise HTTPException(404,'找不到這個詞彙')
    return {'word':word}

@app.post('/api/words')
def add_word(data:ManualWord,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    fields={name:getattr(data,name) for name in db.FIELDS if name!='term'}
    try:
        word_id,status=db.add_manual(data.language,data.term,data.mode,data.context_sentence,fields,current_date())
    except db.DuplicateTerm as exc:
        raise HTTPException(409,{'message':str(exc),'existing_word_id':exc.word_id})
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    return {'word':db.get_word(word_id,current_date()),'status':status}

@app.post('/api/words/bulk')
def bulk_words(data:BulkImport,request:Request,_=Depends(auth), __=Depends(ready)):
    """Import 1–100 language/term pairs into pending only; no Gemini request."""
    same_origin(request)
    try:
        return db.bulk_add_pending([item.model_dump() for item in data.items])
    except ValueError as exc:
        raise HTTPException(400,str(exc))

@app.patch('/api/words/{word_id}')
def edit_word(word_id:str,data:WordEdit,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    supplied=data.model_dump(exclude_unset=True)
    activate=bool(supplied.pop('activate',False))
    context=supplied.pop('context_sentence',None)
    fields={name:value for name,value in supplied.items() if value is not None}
    try:
        db.update_word(word_id,fields,context,activate,current_date())
    except db.DuplicateTerm as exc:
        raise HTTPException(409,{'message':str(exc),'existing_word_id':exc.word_id})
    except KeyError:raise HTTPException(404,'詞彙不存在')
    except ValueError as exc:raise HTTPException(400,str(exc))
    return {'word':db.get_word(word_id,current_date())}

@app.post('/api/words/{word_id}/known')
def mark_known(word_id:str,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:db.mark_known(word_id)
    except KeyError:raise HTTPException(404,'詞彙不存在')
    return {'word':db.get_word(word_id,current_date())}

@app.post('/api/words/{word_id}/requeue')
def requeue_word(word_id:str,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:db.requeue(word_id)
    except KeyError:raise HTTPException(404,'詞彙不存在')
    return {'word':db.get_word(word_id,current_date())}


def complete_with_gemini(words):
    """One API request for up to ten pending words, in any languages.

    IDs and original terms must match exactly; a partial/invalid response writes NOTHING.
    """
    key=os.getenv('GEMINI_API_KEY','').strip()
    if not key:raise HTTPException(503,'Vercel 尚未設定 GEMINI_API_KEY，請在環境變數加入並重新部署')
    from google import genai
    from google.genai import types,errors
    original={w['id']:w for w in words}
    prompts=[{'id':w['id'],'language':w['language'],'term':w['term'],'source_sentence':w['context_sentence']} for w in words]
    instruction=("You are a multilingual vocabulary educator. Complete EACH of the following flashcards. "
      "Preserve EXACT id, language and term; do not translate or correct the original term. "
      "Context sentence may be empty; if present, prefer the meaning in that context. "
      "Return exactly one JSON object {\"items\": [{\"id\":\"...\",\"language\":\"en|ja|es\",\"term\":\"...\","
      "\"reading\":\"...\",\"part_of_speech\":\"...\",\"meaning_zh\":\"...\",\"example\":\"...\",\"example_zh\":\"...\",\"level\":\"...\",\"topic\":\"...\"}]} "
      "where the number of items exactly matches the input. meanings and translations MUST be Traditional Chinese. "
      "Write an idiomatic example in the corresponding language with a faithful translation. "
      "English reading: IPA; Japanese reading: kana; Spanish reading: natural pronunciation hint or empty string. "
      "Use strings for all fields, no Markdown. INPUT: "+json.dumps(prompts,ensure_ascii=False))
    client=genai.Client(api_key=key)
    try:
        response=client.models.generate_content(
            model=os.getenv('GEMINI_MODEL','gemini-3.5-flash-lite'),
            contents=instruction,
            config=types.GenerateContentConfig(response_mime_type='application/json',temperature=0.35),
        )
    except errors.ServerError:
        raise HTTPException(503,'Gemini 暫時過載，詞彙仍在生字庫，稍後可再次按生成')
    except errors.ClientError as exc:
        code=getattr(exc,'code',None)
        if code==429:
            raise HTTPException(429,'Gemini 的請求速率或每日配額已達上限。待生成生字仍保留，請稍後重試')
        raise HTTPException(502,f'Gemini API 無法使用（HTTP {code or "未知"}），請檢查模型與 API 額度')
    try:
        payload=json.loads(response.text or '{}')
        items=payload['items']
        if not isinstance(items,list) or len(items)!=len(words):raise ValueError('生成筆數不正確')
        result={}
        for item in items:
            if not isinstance(item,dict):raise ValueError('格式不正確')
            wid=item.get('id')
            if wid not in original or wid in result:raise ValueError('詞彙 ID 不正確或重複')
            if item.get('term')!=original[wid]['term'] or item.get('language')!=original[wid]['language']:
                raise ValueError('Gemini 修改了原詞或語言')
            fields={}
            for k in db.FIELDS:
                if k=='term':continue
                v=item.get(k)
                if not isinstance(v,str) or len(v)>1000:raise ValueError(f'欄位{k}格式錯誤')
                fields[k]=v.strip()
            if not fields['meaning_zh'] or not fields['example'] or not fields['example_zh']:
                raise ValueError('缺少詞義或例句')
            result[wid]=fields
        if set(result)!=set(original):raise ValueError('缺少詞彙')
        return result
    except (ValueError,KeyError,TypeError,AttributeError) as exc:
        raise HTTPException(502,f'Gemini 回傳內容不完整：{exc}。未更動任何單字，可重新生成')

@app.post('/api/pending/generate')
def generate_pending(request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    if db.bulk_job_active():
        raise HTTPException(409,'大量生成工作正在排隊或執行；請先完成該工作再使用即時補全。')
    words=db.fetch_pending(10)
    if not words:return {'generated':0,'words':[],'message':'沒有待補全的生字'}
    completed=complete_with_gemini(words)
    ids=[w['id'] for w in words]
    expected=[(w['id'],w['language'],w['term']) for w in words]
    try:db.save_ai_completed(completed,expected,current_date())
    except RuntimeError as exc:raise HTTPException(409,str(exc))
    return {'generated':len(ids),'words':[db.get_word(wid,current_date()) for wid in ids]}

class BulkGenerationRequest(BaseModel):
    count: Literal[10,50,100]

class BulkGenerationResume(BaseModel):
    job_id: str = Field(min_length=1,max_length=64)


def _dispatch_bulk_job(job_id:str):
    """GitHub accepts an authenticated request; completion is asynchronous."""
    token=os.getenv('GITHUB_DISPATCH_TOKEN','').strip()
    repo=os.getenv('GITHUB_REPOSITORY','').strip()
    if not token or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo):
        raise HTTPException(503,'請先在 Vercel 設定 GITHUB_DISPATCH_TOKEN 和 GITHUB_REPOSITORY')
    workflow='bulk-vocabulary.yml'
    api_url=f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches'
    payload=json.dumps({'ref':'main','inputs':{'job_id':job_id}}).encode('utf-8')
    req=UrlRequest(api_url,data=payload,method='POST',headers={
        'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json',
        'X-GitHub-Api-Version':'2022-11-28','Content-Type':'application/json',
        'User-Agent':'TriWords-Personal-App'})
    try:
        with urlopen(req,timeout=9) as res:
            if res.status!=204:raise HTTPException(502,f'GitHub 回傳 HTTP {res.status}')
    except HTTPError as exc:
        if exc.code in (401,403):msg='GitHub Token 權限不足（需要 Actions Read and write）'
        elif exc.code==404:msg='找不到 GitHub Repo 或 bulk-vocabulary.yml；請先將 Workflow 上傳 main'
        elif exc.code==422:msg='GitHub 不接受工作流程輸入；請確認 workflow_dispatch.job_id 設定'
        else:msg=f'GitHub 工作提交失敗（HTTP {exc.code}）'
        db.fail_bulk_job(job_id,msg)
        raise HTTPException(502,msg)
    except (URLError,TimeoutError,OSError):
        # A timeout can mean accepted-but-unknown. Keep queued; do not auto duplicate.
        raise HTTPException(502,'無法確定 GitHub 是否已收到請求；請先查看 Actions，再決定是否重試')
    return {'queued':True,'job_id':job_id,'actions_url':f'https://github.com/{repo}/actions/workflows/{workflow}',
            'message':'已向 GitHub Actions 提交大量補全工作；可刷新進度查看完成數。'}

@app.get('/api/pending/bulk/status')
def bulk_status(_=Depends(auth), __=Depends(ready)):
    return {'job':db.latest_bulk_job()}

@app.post('/api/pending/bulk/start')
def bulk_start(data:BulkGenerationRequest,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    # Configuration check before reserving any pending entries.
    if not os.getenv('GITHUB_DISPATCH_TOKEN','').strip() or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',os.getenv('GITHUB_REPOSITORY','').strip()):
        raise HTTPException(503,'尚未在 Vercel 設定 GitHub 工作流程 Token 及 Repository')
    try:
        job=db.create_bulk_job(data.count)
    except db.BulkJobConflict as exc:
        raise HTTPException(409,str(exc))
    if not job:raise HTTPException(409,'沒有待補全的生字')
    return {**_dispatch_bulk_job(job['id']),'job':db.latest_bulk_job()}

@app.post('/api/pending/bulk/resume')
def bulk_resume(data:BulkGenerationResume,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:db.resume_bulk_job(data.job_id)
    except (ValueError,KeyError) as exc:raise HTTPException(409,str(exc))
    return {**_dispatch_bulk_job(data.job_id),'job':db.latest_bulk_job()}

@app.post('/api/pending/bulk/cancel')
def bulk_cancel(data:BulkGenerationResume,request:Request,_=Depends(auth), __=Depends(ready)):
    same_origin(request)
    try:db.cancel_bulk_job(data.job_id)
    except (ValueError,KeyError) as exc:raise HTTPException(409,str(exc))
    return {'job':db.latest_bulk_job(),'message':'已要求取消；執行中的批次可能仍會完成後才停止。'}

@app.post('/api/daily/retry')
def retry_daily(request:Request,_=Depends(auth), __=Depends(ready)):
    """Authenticated, same-origin manual workflow dispatch for today's missing lessons only.

    GitHub access token remains in Vercel's server-side environment. A Turso
    cooldown protects against accidental repeated clicks across cold instances.
    Returns success only for an accepted dispatch, NEVER for completed generation.
    """
    same_origin(request)
    day = current_date()  # never accept a client-selected date
    counts = db.daily_counts(day)
    if all(counts[lang] == 10 for lang in ('en','ja','es')):
        return {'queued':False,'reason':'complete','date':day,'counts':counts,
                'message':'今天英、日、西三語都已各有10詞，無需再生成。'}
    partial = [lang for lang,count in counts.items() if count not in (0,10)]
    if partial:
        raise HTTPException(409,'當日詞包有不完整的語言（'+', '.join(partial)+
                            '），目前的生成器不會覆蓋部分資料，請先檢查 Turso。')
    token = os.getenv('GITHUB_DISPATCH_TOKEN','').strip()
    repo = os.getenv('GITHUB_REPOSITORY','').strip()
    if not token or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo):
        raise HTTPException(503,'Vercel 尚未正確設定 GITHUB_DISPATCH_TOKEN 和 GITHUB_REPOSITORY')
    stamp = int(time.time())
    if not db.reserve_daily_dispatch(day,stamp,cooldown_seconds=600):
        raise HTTPException(429,'今天的補生成工作在最近10分鐘已提交，請先查看 GitHub Actions 的執行結果。')

    workflow = 'daily-vocabulary.yml'  # fixed allowlisted workflow
    api_url = f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches'
    payload = json.dumps({'ref':'main','inputs':{'lesson_date':day}}).encode('utf-8')
    req = UrlRequest(api_url,data=payload,method='POST',headers={
        'Authorization':'Bearer '+token,
        'Accept':'application/vnd.github+json',
        'X-GitHub-Api-Version':'2022-11-28',
        'Content-Type':'application/json',
        'User-Agent':'TriWords-Personal-App',
    })
    try:
        with urlopen(req,timeout=9) as res:
            status=res.status
        if status != 204:
            raise HTTPException(502,f'GitHub 回傳非預期狀態（HTTP {status}）')
    except HTTPError as exc:
        # A clear 4xx is known to be rejected, so a corrected token can be retried.
        if 400 <= exc.code < 500:
            db.release_daily_dispatch(day,stamp)
        if exc.code in (401,403):
            raise HTTPException(502,'GitHub 授權失敗：請確認 Token 有此 Repository 的 Actions（Read and write）權限')
        if exc.code==404:
            raise HTTPException(502,'找不到指定的 Repository 或 Workflow；請檢查名稱、權限及 main 分支')
        if exc.code==422:
            raise HTTPException(502,'GitHub 不接受此工作流程設定；請確認 workflow_dispatch 與 lesson_date input 已更新')
        raise HTTPException(502,f'GitHub 無法接受請求（HTTP {exc.code}）')
    except (URLError,TimeoutError,OSError):
        # The request may have arrived at GitHub, so retain cooldown on timeout.
        raise HTTPException(502,'無法確認 GitHub 是否收到請求；請先查看 Actions，勿立即重複點擊。')

    return {'queued':True,'date':day,'counts':counts,
            'actions_url':f'https://github.com/{repo}/actions/workflows/{workflow}',
            'message':'已向 GitHub 提交補生成工作；完成與否請在 GitHub Actions 查看。'}

