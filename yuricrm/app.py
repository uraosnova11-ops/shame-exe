"""Юрий / local prospecting CRM. Python standard library only."""
import csv
import html
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import shutil
import tempfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from windows_secrets import SecretStorageError, protect, unprotect

ROOT = Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent))
DATA = Path(os.environ.get('YURI_DATA_DIR', str(Path(os.environ.get('LOCALAPPDATA',str(Path.home()))) / 'YuriCRM')))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'app.sqlite3'
if not DB.exists() and (ROOT/'data'/'app.sqlite3').exists() and (ROOT/'data').resolve()!=DATA.resolve():
    shutil.copy2(ROOT/'data'/'app.sqlite3',DB)
    if (ROOT/'data'/'demos').exists(): shutil.copytree(ROOT/'data'/'demos',DATA/'demos',dirs_exist_ok=True)
HOST = os.environ.get('YURI_HOST', '0.0.0.0')
PORT = int(os.environ.get('YURI_PORT', '8787'))
ACTIVE_PORT = PORT
PUBLIC_URL = os.environ.get('YURI_PUBLIC_URL', '').rstrip('/')
TZ = timezone(timedelta(hours=3))  # Moscow has used UTC+3 year-round since 2014.
STOP = threading.Event()
DEFAULT = dict(name='Юрий', city='Ростов-на-Дону', niches='пекарня,салон красоты,барбершоп,кафе,цветы,автосервис', districts='', review_threshold=30, demo_daily=5, demo_retention_days=30, services='Создание и обновление сайтов для малого бизнеса', portfolio='', prices='', promises='', max_analysis_per_day=30, daily_budget_rub=0, auto_search=False, yandex_storage_allowed=False, wizard_step=1, public_url='', mobile_token='')
SECRETS_FILE = DATA/'keys.dpapi'

def secret_store():
    if not SECRETS_FILE.exists(): return {}
    try: return json.loads(unprotect(SECRETS_FILE.read_bytes()))
    except Exception: return {}
def save_secrets(x):
    tmp=SECRETS_FILE.with_suffix('.tmp');tmp.write_bytes(protect(json.dumps(x).encode()))
    os.replace(tmp,SECRETS_FILE)
    if secret_store()!=x: raise SecretStorageError('Ключи не удалось прочитать после сохранения в Windows')
def now(): return datetime.now(TZ).isoformat(timespec='seconds')
def today(): return datetime.now(TZ).date().isoformat()
class Connection(sqlite3.Connection):
    def __exit__(self, *exc):
        try: return super().__exit__(*exc)
        finally: self.close()

def db():
    c = sqlite3.connect(DB, timeout=30, isolation_level=None, check_same_thread=False, factory=Connection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA foreign_keys=ON')
    return c

def init():
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS companies(
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, address TEXT DEFAULT '',
          source TEXT NOT NULL, source_id TEXT NOT NULL, map_url TEXT DEFAULT '', website TEXT DEFAULT '',
          contacts TEXT DEFAULT '', telegram_public TEXT DEFAULT '', reviews INTEGER, rating REAL,
          checked_at TEXT, status TEXT DEFAULT 'найдена', score INTEGER DEFAULT 0, reasons TEXT DEFAULT '[]',
          analysis TEXT DEFAULT '{}', demo_path TEXT DEFAULT '', demo_at TEXT DEFAULT '',
          channel TEXT DEFAULT '', chat_id TEXT DEFAULT '', chat_verified INTEGER DEFAULT 0,
          consent INTEGER DEFAULT 0, consent_at TEXT DEFAULT '', code TEXT NOT NULL,
          do_not_contact INTEGER DEFAULT 0, last_error TEXT DEFAULT '',
          UNIQUE(source,source_id));
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, company_id INTEGER,
          state TEXT DEFAULT 'queued', attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0, error TEXT DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL,
          channel TEXT NOT NULL, direction TEXT NOT NULL, body TEXT NOT NULL, remote_id TEXT DEFAULT '',
          state TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(company_id,channel,direction,remote_id));
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS counters(day TEXT NOT NULL, kind TEXT NOT NULL, value INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(day,kind));
        CREATE TABLE IF NOT EXISTS offsets(channel TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        c.execute('INSERT OR IGNORE INTO settings VALUES(1,?)',(json.dumps(DEFAULT,ensure_ascii=False),))
        cols=[r['name'] for r in c.execute('PRAGMA table_info(companies)')]
        if 'telegram_username' not in cols:
            c.execute("ALTER TABLE companies ADD COLUMN telegram_username TEXT DEFAULT ''")
            c.execute("ALTER TABLE companies ADD COLUMN contact_evidence TEXT DEFAULT ''")
        for column,definition in (
            ('phone',"TEXT DEFAULT ''"),('telegram_url',"TEXT DEFAULT ''"),
            ('contact_source',"TEXT DEFAULT ''"),('draft_message',"TEXT DEFAULT ''")):
            if column not in cols: c.execute(f'ALTER TABLE companies ADD COLUMN {column} {definition}')
        old=settings(c)
        merged={**DEFAULT,**old}
        for obsolete in ('telegram','vk','max','test_sent','daily_limit','allowed_hours','auto'):
            merged.pop(obsolete,None)
        merged['mobile_token']=merged.get('mobile_token') or secrets.token_urlsafe(24)
        c.execute('UPDATE settings SET body=? WHERE id=1',(json.dumps(merged,ensure_ascii=False),))
        c.execute("UPDATE companies SET status=CASE WHEN status IN ('написал','Ответил','Не подходит','Новая','Сообщение подготовлено') THEN status WHEN status IN ('отправлено','в очереди') THEN 'Написал' WHEN status IN ('получен ответ','заинтересован') THEN 'Ответил' WHEN status='отказ' THEN 'Не подходит' WHEN draft_message<>'' THEN 'Сообщение подготовлено' ELSE 'Новая' END")
        c.execute("UPDATE jobs SET state='cancelled' WHERE kind='send' AND state IN ('queued','running')")
        c.execute("UPDATE jobs SET state='queued',next_at=0 WHERE state='running'")
        # Older searches had an empty draft until the user ran site analysis.
        s=settings(c)
        for row in c.execute("SELECT * FROM companies WHERE draft_message='' AND status IN ('Новая','Сообщение подготовлено')").fetchall():
            c.execute("UPDATE companies SET draft_message=?,status='Сообщение подготовлено' WHERE id=?",(make_message(row,s),row['id']))

def settings(c): return json.loads(c.execute('SELECT body FROM settings WHERE id=1').fetchone()['body'])
def event(c, action, detail): c.execute('INSERT INTO events(at,action,detail) VALUES(?,?,?)',(now(),action,str(detail)[:500]))
def count(c, kind):
    r=c.execute('SELECT value FROM counters WHERE day=? AND kind=?',(today(),kind)).fetchone()
    return r['value'] if r else 0
def bump(c, kind): c.execute('INSERT INTO counters VALUES(?,?,1) ON CONFLICT(day,kind) DO UPDATE SET value=value+1',(today(),kind))
def queue(c, kind, cid):
    if not c.execute("SELECT 1 FROM jobs WHERE kind=? AND company_id=? AND state IN ('queued','running')",(kind,cid)).fetchone():
        c.execute('INSERT INTO jobs(kind,company_id,created_at) VALUES(?,?,?)',(kind,cid,now()))
def label(d): return re.sub(r'[^\w]+',' ',d.lower(),flags=re.U).strip()
def key_name(name, address): return label(name)+'|'+label(address)

def normalized_phone(value):
    match=re.search(r'(?<!\d)(?:\+7|8)[\s()\-]*\d{3}[\s()\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)',str(value or ''))
    if not match: return ''
    digits=re.sub(r'\D','',match.group())
    if len(digits)==11 and digits.startswith('8'): digits='7'+digits[1:]
    return '+'+digits if len(digits)==11 and digits.startswith('7') else ''

def telegram_contact(value):
    text=str(value or '')
    match=re.search(r'(?:https?://)?t\.me/([A-Za-z0-9_]{5,32})(?:[/?#]|$)',text,re.I)
    if match: return '@'+match.group(1), 'https://t.me/'+match.group(1)
    match=re.search(r'(?<![\w@])@([A-Za-z][A-Za-z0-9_]{4,31})(?![\w])',text)
    return ('@'+match.group(1),'https://t.me/'+match.group(1)) if match else ('','')

def add_company(c, x):
    name=str(x.get('name','')).strip()[:160]; category=str(x.get('category','')).strip()[:100]
    if not name or not category: raise ValueError('Нужны название и категория')
    source=str(x.get('source','import'))[:30]; address=str(x.get('address',''))[:250]
    sid=str(x.get('source_id') or key_name(name,address))[:200]
    existing=c.execute('SELECT id FROM companies WHERE source=? AND source_id=?',(source,sid)).fetchone()
    if existing: return existing['id']
    duplicate=c.execute('SELECT id FROM companies WHERE lower(name)=lower(?) AND lower(address)=lower(?)',(name,address)).fetchone()
    if duplicate: return duplicate['id']
    vals=(name,category,address,source,sid,str(x.get('map_url',''))[:500],str(x.get('website',''))[:500],str(x.get('contacts',''))[:500],str(x.get('telegram_public',''))[:150],x.get('reviews'),x.get('rating'),now(),secrets.token_urlsafe(16))
    cur=c.execute('''INSERT INTO companies(name,category,address,source,source_id,map_url,website,contacts,telegram_public,reviews,rating,checked_at,code,status)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'Новая')''',vals)
    username,tg_url=telegram_contact(str(x.get('telegram_public',''))+' '+str(x.get('contacts','')))
    phone=normalized_phone(x.get('phone') or x.get('contacts'))
    evidence=str(x.get('contact_evidence') or x.get('map_url') or x.get('website') or '')[:500]
    c.execute('UPDATE companies SET telegram_username=?,telegram_url=?,phone=?,contact_source=? WHERE id=?',(username,tg_url,phone,evidence,cur.lastrowid))
    fresh=c.execute('SELECT * FROM companies WHERE id=?',(cur.lastrowid,)).fetchone()
    c.execute("UPDATE companies SET draft_message=?,status='Сообщение подготовлено' WHERE id=?",(make_message(fresh,settings(c)),cur.lastrowid))
    event(c,'company_added',f'{cur.lastrowid}: {name} ({source})')
    if settings(c).get('auto_search'): queue(c,'analyze',cur.lastrowid)
    return cur.lastrowid

def http_json(url, headers=None, data=None, timeout=15):
    req=urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
      headers={'User-Agent':'YuriCRM/0.1',**({'Content-Type':'application/json'} if data is not None else {}),**(headers or {})})
    with urllib.request.urlopen(req,timeout=timeout) as r: return json.load(r)

def search_2gis(c, query):
    token=secret_store().get('DGIS_KEY') or os.environ.get('DGIS_KEY')
    if not token: raise ValueError('Укажите DGIS_KEY')
    added=0
    page_size=10  # 2GIS Places API permits 1..10 results per page for this key.
    for page in range(1,26):
        params=urllib.parse.urlencode(dict(q=query+' Ростов-на-Дону',point='39.7015,47.2357',radius=20000,
          type='branch',fields='items.full_address_name,items.rubrics,items.contact_groups,items.reviews,items.org,items.brand',page_size=page_size,page=page,key=token))
        try: result=http_json('https://catalog.api.2gis.com/3.0/items?'+params)
        except urllib.error.HTTPError as e:
            if e.code not in (400,403): raise
            # Optional contact and review fields can require a separately enabled key permission.
            params=urllib.parse.urlencode(dict(q=query+' Ростов-на-Дону',point='39.7015,47.2357',radius=20000,type='branch',fields='items.full_address_name,items.rubrics,items.org',page_size=page_size,page=page,key=token))
            result=http_json('https://catalog.api.2gis.com/3.0/items?'+params)
        if result.get('meta',{}).get('code',200)!=200: raise ValueError(str(result.get('meta'))[:300])
        items=result.get('result',{}).get('items',[])
        for it in items:
            if (it.get('org') or {}).get('branch_count',1)>=5: continue
            address=it.get('full_address_name') or it.get('address_name') or ''
            if 'ростов' not in address.lower() and it.get('full_address_name'): continue
            districts=[d.strip().lower() for d in settings(c)['districts'].split(',') if d.strip()]
            if districts and not any(d in address.lower() for d in districts): continue
            contacts=[]; site=''; tg=''
            for group in it.get('contact_groups') or []:
                for contact in group.get('contacts') or []:
                    value=contact.get('value',''); kind=contact.get('type','')
                    if value: contacts.append(f'{kind}: {value}')
                    if kind in ('website','web','site') and not site: site=value
                    if 't.me/' in value: tg=value
            rubrics=it.get('rubrics') or []
            category=(rubrics[0].get('name') if rubrics else query) or query
            review=it.get('reviews') or {}
            before=c.execute('SELECT COUNT(*) n FROM companies').fetchone()['n']
            add_company(c,dict(name=it.get('name'),category=category,address=address,source='2gis',source_id=it.get('id'),map_url=f"https://2gis.ru/rostov/firm/{it.get('id')}",website=site,contacts='; '.join(contacts),telegram_public=tg,reviews=review.get('review_count'),rating=review.get('rating')))
            added+=c.execute('SELECT COUNT(*) n FROM companies').fetchone()['n']-before
        if len(items)<page_size: break
    event(c,'search_2gis',f'{query}: +{added}')
    return added

def search_yandex(c, query):
    s=settings(c)
    if not s['yandex_storage_allowed']: raise ValueError('Сохранение данных Яндекса доступно только при договорном разрешении; включите флаг после проверки лицензии')
    token=secret_store().get('YANDEX_MAPS_KEY') or os.environ.get('YANDEX_MAPS_KEY')
    if not token: raise ValueError('Укажите YANDEX_MAPS_KEY')
    params=urllib.parse.urlencode(dict(text=query+' Ростов-на-Дону',type='biz',lang='ru_RU',results=50,apikey=token))
    data=http_json('https://search-maps.yandex.ru/v1/?'+params)
    added=0
    for ft in data.get('features',[]):
        m=ft.get('properties',{}).get('CompanyMetaData',{})
        a=m.get('address','')
        if 'ростов' not in a.lower(): continue
        districts=[d.strip().lower() for d in s['districts'].split(',') if d.strip()]
        if districts and not any(d in a.lower() for d in districts): continue
        before=c.execute('SELECT COUNT(*) n FROM companies').fetchone()['n']
        add_company(c,dict(name=m.get('name'),category=(m.get('Categories') or [{}])[0].get('name') or query,address=a,source='yandex',source_id=m.get('id'),map_url=f"https://yandex.ru/maps/org/{m.get('id')}/",website=m.get('url',''),contacts='; '.join(f"{p.get('type','phone')}: {p.get('formatted','')}" for p in m.get('Phones',[]))))
        added+=c.execute('SELECT COUNT(*) n FROM companies').fetchone()['n']-before
    event(c,'search_yandex',f'{query}: +{added}')
    return added

def safe_url(url):
    p=urllib.parse.urlparse(url if '://' in url else 'https://'+url)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password: raise ValueError('Недопустимый адрес сайта')
    try:
        ips={x[4][0] for x in socket.getaddrinfo(p.hostname,None)}
        if not ips or any(not ipaddress.ip_address(i).is_global for i in ips): raise ValueError('Адрес сайта ведёт во внутреннюю сеть')
    except socket.gaierror: raise ValueError('Домен сайта не найден')
    return p.geturl()

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        safe_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def inspect_site(url):
    findings=[]; details={}
    if not url: return {'findings':[{'type':'fact','text':'Сайт в доступных данных не указан'}], 'details':{},'status':'no_site'}
    url=safe_url(url)
    start=time.monotonic()
    try:
        req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 (compatible; YuriSiteCheck/1.0)'})
        with urllib.request.build_opener(NoRedirect).open(req,timeout=10) as r:
            ct=r.headers.get('Content-Type',''); code=r.status
            body=r.read(400000).decode('utf-8','replace') if 'html' in ct.lower() else ''
            details={'http_status':code,'response_seconds':round(time.monotonic()-start,2),'content_type':ct,'final_url':r.url}
            details['phone']=normalized_phone(body)
            tg_name,tg_url=telegram_contact(body)
            details['telegram_username']=tg_name
            details['telegram_url']=tg_url
            if details['phone'] or tg_url: details['contact_source']=r.url
        if not body: findings.append({'type':'technical','text':'Ответ сайта не содержит HTML'})
        if body and not re.search(r'<meta[^>]+name=["\']viewport',body,re.I): findings.append({'type':'technical','text':'Не найден meta viewport: адаптивность требует ручной проверки'})
        if body and not re.search(r'<title\b[^>]*>\s*\S',body,re.I): findings.append({'type':'technical','text':'Не найден заполненный заголовок страницы'})
        if body and not re.search(r'(tel:|t\.me/)',body,re.I): findings.append({'type':'observation','text':'На первой странице не найдены ссылки на телефон или Telegram'})
        if details['response_seconds']>4: findings.append({'type':'technical','text':f"Ответ сервера занял {details['response_seconds']} с (один замер, не оценка Core Web Vitals)"})
        return {'findings':findings,'details':details,'status':'checked'}
    except Exception as e:
        return {'findings':[{'type':'technical','text':'Не удалось открыть сайт: '+str(e)[:150]}], 'details':details,'status':'unavailable'}

def priority(row, analysis, s):
    reasons=[]; score=0
    if not row['website']: score+=35; reasons.append('Сайт не указан: возможна полезная главная страница')
    if row['reviews'] is not None and row['reviews']<=int(s['review_threshold']): score+=15; reasons.append(f"Отзывов {row['reviews']} (порог {s['review_threshold']}); это не указывает на возраст или выручку")
    if analysis['status']=='unavailable': score+=25; reasons.append('Сайт недоступен при проверке')
    for f in analysis['findings']:
        if f['type']=='technical' and analysis['status']=='checked': score+=7; reasons.append(f['text'])
    if row['source']=='2gis' and not row['contacts']: reasons.append('Контакты не получены: для них может требоваться отдельный доступ API')
    if re.search(r'(^|\W)(сеть|франшиза|филиал)(\W|$)',row['name'],re.I): score-=50; reasons.append('Возможно сеть: требуется проверка')
    return max(0,score),reasons

def render_demo(row, analysis):
    name=html.escape(row['name']); cat=row['category'].lower(); addr=html.escape(row['address'])
    if re.search('пекар|кондитер|кофе|кафе|ресторан',cat):
        kind='bakery'; eyebrow='Тёплая городская история'; title=f'Встречайте {name}'; subtitle='Место, которое хочется открыть для себя'; blocks=['Знакомство','Ассортимент','Как нас найти']; accent='#b75936'; dark='#33201a'; bg='#f9eee0'; shape='◒'
    elif re.search('салон|красот|барбер|парикмах|студия',cat):
        kind='beauty'; eyebrow='Пространство для себя'; title=name; subtitle='Стиль начинается с внимания к деталям'; blocks=['О студии','Направления','Контакты']; accent='#8c6b79'; dark='#27262b'; bg='#f3eff2'; shape='✦'
    elif re.search('авто|мастер|ремонт|сервис',cat):
        kind='service'; eyebrow='Локальная мастерская'; title=name; subtitle='Понятная информация об услугах и связи'; blocks=['О мастерской','Услуги','Адрес']; accent='#b0e164'; dark='#172524'; bg='#e7ede7'; shape='↗'
    else:
        kind='local'; eyebrow='Местный бизнес · Ростов-на-Дону'; title=name; subtitle='Удобная страница для знакомства с компанией'; blocks=['О компании','Направления','Контакты']; accent='#637a62'; dark='#1f302c'; bg='#e9f0e9'; shape='✳'
    card=''.join(f'<article><span>0{i}</span><h3>{html.escape(b)}</h3><p>Демонстрационный текст. Сведения и материалы добавляются после согласования.</p></article>' for i,b in enumerate(blocks,1))
    address=f'<p class="address">{addr}</p>' if addr else '<p class="address">Адрес уточняется</p>'
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow,noarchive"><title>Концепция — {name}</title><style>
    :root{{--a:{accent};--d:{dark};--b:{bg}}}*{{box-sizing:border-box}}body{{margin:0;background:var(--b);color:var(--d);font-family:Arial,sans-serif}}.notice{{padding:12px 5%;background:var(--d);color:white;font:12px Arial;letter-spacing:.08em;text-align:center}}header{{display:flex;justify-content:space-between;align-items:center;padding:25px 6%;border-bottom:1px solid #7774}}.brand{{font-weight:800;font-size:20px}}nav{{display:flex;gap:25px;font-size:13px}}.hero{{min-height:560px;display:grid;grid-template-columns:1.1fr .9fr;align-items:center;padding:5% 6%;gap:5%}}.eyebrow{{font-size:13px;text-transform:uppercase;letter-spacing:.25em}}h1{{font-family:Georgia,serif;font-size:clamp(54px,8vw,118px);line-height:.94;letter-spacing:-.06em;margin:24px 0}}.subtitle{{font-size:21px;line-height:1.4;max-width:500px}}a.button{{display:inline-block;background:var(--a);color:{'#172524' if kind=='service' else 'white'};padding:17px 24px;text-decoration:none;border-radius:100px;margin-top:22px;font-weight:700}}.art{{height:430px;background:var(--a);border-radius:{'50% 50% 8px 8px' if kind=='beauty' else '44% 44% 6% 6%' if kind=='bakery' else '10px'};display:grid;place-items:center;color:var(--b);font-size:220px;box-shadow:24px 24px 0 #0001}}.caption{{font-size:12px;margin-top:32px;opacity:.7}}section{{padding:65px 6%}}section h2{{font:46px Georgia,serif;margin:0 0 32px}}.grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:15px}}article{{border-top:1px solid var(--d);padding:20px 8px;min-height:190px}}article span{{font-size:12px;opacity:.6}}article h3{{font:27px Georgia,serif}}article p{{font-size:14px;line-height:1.5;max-width:260px}}footer{{padding:40px 6%;background:var(--d);color:var(--b)}}.address{{opacity:.8}}@media(max-width:700px){{nav{{display:none}}.hero{{grid-template-columns:1fr;min-height:unset;padding:65px 6%}}.art{{height:280px;font-size:130px;order:-1}}h1{{font-size:58px}}.grid{{grid-template-columns:1fr}}section h2{{font-size:36px}}}}
    </style></head><body><div class="notice">НЕЗАВИСИМАЯ КОНЦЕПЦИЯ РЕДИЗАЙНА · НЕ ОФИЦИАЛЬНЫЙ САЙТ</div><header><div class="brand">{name}</div><nav><span>О компании</span><span>Направления</span><span>Контакты</span></nav></header><main><div class="hero"><div><div class="eyebrow">{eyebrow}</div><h1>{title}</h1><p class="subtitle">{subtitle}</p><a class="button" href="#contacts">Посмотреть контакты</a><p class="caption">Демонстрационная графика · не фотографии компании</p></div><div class="art" aria-label="Демонстрационная абстрактная графика">{shape}</div></div><section><h2>Всё важное — на виду</h2><div class="grid">{card}</div></section></main><footer id="contacts"><strong>{name}</strong>{address}<small>Концепция для обсуждения · без форм заявок и сбора данных</small></footer></body></html>'''

def screenshot(page):
    browser=next((p for p in [shutil.which('chrome'),r'C:\Program Files\Google\Chrome\Application\chrome.exe',shutil.which('msedge'),r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'] if p and Path(p).exists()),None)
    if not browser: return False
    target=page.with_suffix('.png')
    try:
        with tempfile.TemporaryDirectory() as profile:
            subprocess.run([browser,'--headless=new','--disable-gpu','--no-sandbox','--no-first-run','--disable-extensions','--hide-scrollbars',f'--user-data-dir={profile}','--window-size=1440,900',f'--screenshot={target}',page.as_uri()],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=25,check=True)
        return target.exists()
    except (OSError,subprocess.SubprocessError): return False

def make_message(row, s):
    analysis=json.loads(row['analysis'] or '{}')
    if not row['website']:
        fact=f"В карточке компании «{row['name']}» я не нашёл ссылки на сайт."
    else:
        technical=next((f['text'] for f in analysis.get('findings',[]) if f.get('type')=='technical'), '')
        fact=(technical.rstrip('.')+'.') if technical else f"В карточке компании «{row['name']}» увидел ссылку на сайт."
    demo=' Я также подготовил независимый пример страницы — могу показать его.' if row['demo_path'] else ''
    return f"Здравствуйте! Меня зовут {s['name']}, я создаю и обновляю сайты для небольших компаний в Ростове-на-Дону. {fact} Могу предложить понятную современную страницу для вашего бизнеса.{demo} Интересно посмотреть вариант?"

def perform(c, job):
    cid=job['company_id']; row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
    if not row: return
    s=settings(c)
    if job['kind']=='analyze':
        if count(c,'analysis')>=int(s['max_analysis_per_day']): raise ValueError('Дневной лимит анализа')
        a=inspect_site(row['website']); score,reasons=priority(row,a,s)
        phone=a['details'].get('phone') or row['phone']
        tg_name=a['details'].get('telegram_username') or row['telegram_username']
        tg_url=a['details'].get('telegram_url') or row['telegram_url']
        source=a['details'].get('contact_source') or row['contact_source']
        c.execute('UPDATE companies SET analysis=?,score=?,reasons=?,checked_at=?,phone=?,telegram_username=?,telegram_url=?,contact_source=? WHERE id=?',(json.dumps(a,ensure_ascii=False),score,json.dumps(reasons,ensure_ascii=False),now(),phone,tg_name,tg_url,source,cid))
        fresh=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
        if not fresh['draft_message']:
            draft=make_message(fresh,s)
            c.execute("UPDATE companies SET draft_message=?,status='Сообщение подготовлено' WHERE id=?",(draft,cid))
        bump(c,'analysis'); event(c,'analyzed',f'{cid}: {score}')
    elif job['kind']=='demo':
        if count(c,'demo')>=int(s['demo_daily']): raise ValueError('Дневной лимит демо')
        page=render_demo(row,json.loads(row['analysis']))
        directory=DATA/'demos'; directory.mkdir(exist_ok=True)
        path=directory/f'{cid}-{row["code"]}.html'; path.write_text(page,encoding='utf-8')
        image_ok=screenshot(path)
        c.execute('UPDATE companies SET demo_path=?,demo_at=? WHERE id=?',(f'/demo/{path.name}',now(),cid))
        bump(c,'demo'); event(c,'demo_created',f'{cid}; screenshot={image_ok}')

def worker():
    while not STOP.wait(2):
        try:
            with db() as c:
                job=c.execute("SELECT * FROM jobs WHERE state='queued' AND next_at<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
                if not job: continue
                c.execute("UPDATE jobs SET state='running',attempts=attempts+1 WHERE id=?",(job['id'],))
                try:
                    perform(c,job)
                    c.execute("UPDATE jobs SET state='done',error='' WHERE id=?",(job['id'],))
                except Exception as e:
                    err=str(e)[:250]; transient=('timed out','429','503','Дневной лимит')
                    retry=job['attempts']<3 and any(t in err for t in transient)
                    c.execute('UPDATE jobs SET state=?,next_at=?,error=? WHERE id=?',('queued' if retry else 'failed',time.time()+min(3600,60*2**job['attempts']) if retry else 0,err,job['id']))
                    c.execute('UPDATE companies SET last_error=? WHERE id=?',(err,job['company_id']))
                    event(c,'job_error',f"{job['kind']} {job['company_id']}: {err}")
        except Exception as e: print('worker:',e,flush=True)

def discovery():
    while not STOP.wait(60):
        try:
            with db() as c:
                s=settings(c)
                if s.get('auto_search'):
                    for niche in [v.strip() for v in s['niches'].split(',') if v.strip()][:20]:
                        for channel,key,fn in [('2gis','DGIS_KEY',search_2gis),('yandex','YANDEX_MAPS_KEY',search_yandex)]:
                            if not (secret_store().get(key) or os.environ.get(key)) or (channel=='yandex' and not s['yandex_storage_allowed']): continue
                            marker=f'search:{channel}:{niche}'
                            if c.execute('SELECT 1 FROM counters WHERE day=? AND kind=?',(today(),marker)).fetchone(): continue
                            try: fn(c,niche);bump(c,marker)
                            except Exception as e: event(c,'discovery_error',f'{channel}/{niche}: {str(e)[:120]}')
                # Removing generated pages also removes screenshots. No other data is deleted.
                days=max(1,int(s['demo_retention_days']))
                cutoff=time.time()-days*86400
                for p in (DATA/'demos').glob('*') if (DATA/'demos').exists() else []:
                    if p.stat().st_mtime<cutoff: p.unlink(missing_ok=True)
        except Exception as e: print('discovery:',e,flush=True)

def lan_ip():
    sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    try:
        sock.connect(('8.8.8.8',80)); return sock.getsockname()[0]
    except OSError:
        try: return socket.gethostbyname(socket.gethostname())
        except OSError: return '127.0.0.1'
    finally: sock.close()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def is_local(self):
        try: return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError: return False
    def authorized(self):
        if self.is_local(): return True
        with db() as c: expected=settings(c).get('mobile_token','')
        query=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        supplied=self.headers.get('X-Yuri-Token','') or (query.get('access') or [''])[0]
        return bool(expected and secrets.compare_digest(str(supplied),str(expected)))
    def deny(self): self.respond({'error':'Введите код мобильного доступа из настроек YuriCRM на компьютере.'},401)
    def respond(self,data,status=200):
        body=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def read(self):
        n=int(self.headers.get('Content-Length',0))
        if n>2_000_000: raise ValueError('Слишком большой запрос')
        return json.loads(self.rfile.read(n) or b'{}')
    def do_GET(self):
        path=urllib.parse.urlparse(self.path).path
        if path in ('/desktop.css','/desktop.js'):
            name=path[1:]
            data=(ROOT/name).read_bytes()
            self.send_response(200);self.send_header('Content-Type','text/css; charset=utf-8' if name.endswith('.css') else 'text/javascript; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        if path=='/':
            data=(ROOT/'index.html').read_bytes(); self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        if path.startswith('/demo/') and re.fullmatch(r'/demo/[\w-]+\.html',path):
            if not self.authorized(): self.deny();return
            file=DATA/'demos'/path.rsplit('/',1)[-1]
            if not file.exists(): self.send_error(404);return
            data=file.read_bytes();self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('X-Robots-Tag','noindex, nofollow, noarchive');self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'");self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        if path.startswith('/demo/') and re.fullmatch(r'/demo/[\w-]+\.png',path):
            if not self.authorized(): self.deny();return
            file=DATA/'demos'/path.rsplit('/',1)[-1]
            if not file.exists(): self.send_error(404);return
            data=file.read_bytes();self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('X-Robots-Tag','noindex, nofollow, noarchive');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        if path!='/api/state': self.send_error(404);return
        if not self.authorized(): self.deny();return
        with db() as c:
            companies=[dict(r) for r in c.execute('SELECT * FROM companies ORDER BY score DESC,id DESC LIMIT 500')]
            for r in companies:
                for k in ('analysis','reasons'): r[k]=json.loads(r[k])
                r.pop('code',None)
            secrets_now=secret_store(); s=settings(c); token=s.get('mobile_token',''); safe_settings={k:v for k,v in s.items() if k!='mobile_token'}
            mobile_url=f'http://{lan_ip()}:{ACTIVE_PORT}/?access={urllib.parse.quote(token)}' if self.is_local() else ''
            self.respond(dict(settings=safe_settings,companies=companies,jobs=[dict(r) for r in c.execute("SELECT * FROM jobs WHERE kind!='send' ORDER BY id DESC LIMIT 100")],events=[dict(r) for r in c.execute('SELECT * FROM events ORDER BY id DESC LIMIT 50')],counters={x:count(c,x) for x in ('analysis','demo')},public_url=settings(c).get('public_url') or PUBLIC_URL,mobile_url=mobile_url,integrations={x:bool(secrets_now.get(x) or os.environ.get(x)) for x in ('DGIS_KEY','YANDEX_MAPS_KEY')}))
    def do_POST(self):
        try:
            if not self.authorized(): self.deny();return
            x=self.read(); path=urllib.parse.urlparse(self.path).path
            with db() as c:
                if path=='/api/integrations':
                    secrets_now=secret_store()
                    for k in ('DGIS_KEY','YANDEX_MAPS_KEY'):
                        if k in x:
                            if x[k]: secrets_now[k]=str(x[k]).strip()
                            else: secrets_now.pop(k,None)
                    save_secrets(secrets_now);event(c,'integrations','Обновлены ключи внешних сервисов');out={'ok':True}
                elif path=='/api/settings':
                    s=settings(c)
                    for k,v in x.items():
                        if k in s and k!='mobile_token': s[k]=v
                    c.execute('UPDATE settings SET body=? WHERE id=1',(json.dumps(s,ensure_ascii=False),));event(c,'settings','Изменены настройки');out={'ok':True}
                elif path=='/api/import':
                    records=x.get('companies',[])
                    if not isinstance(records,list) or len(records)>500: raise ValueError('Передайте массив до 500 компаний за запрос')
                    ids=[add_company(c,r) for r in records];out={'ids':ids}
                elif path=='/api/search':
                    query=str(x.get('query','')).strip()[:80]; provider=x.get('provider')
                    if not query: raise ValueError('Введите нишу')
                    n=search_2gis(c,query) if provider=='2gis' else search_yandex(c,query) if provider=='yandex' else None
                    if n is None: raise ValueError('Неизвестный источник')
                    out={'added':n}
                elif path in ('/api/analyze','/api/demo'):
                    cid=int(x['id']); row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
                    if not row: raise ValueError('Компания не найдена')
                    queue(c,'analyze' if path=='/api/analyze' else 'demo',cid)
                    out={'ok':True}
                elif path=='/api/contact':
                    cid=int(x['id']); row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
                    if not row: raise ValueError('Компания не найдена')
                    username,tg_url=telegram_contact(str(x.get('telegram','')).strip())
                    phone=normalized_phone(x.get('phone',''))
                    evidence=str(x.get('evidence','')).strip()
                    if not (username or phone): raise ValueError('Укажите Telegram username/ссылку или опубликованный номер')
                    if len(evidence)<8: raise ValueError('Укажите ссылку на карточку или официальный сайт — источник контакта')
                    c.execute('UPDATE companies SET telegram_username=?,telegram_url=?,phone=?,contact_source=? WHERE id=?',(username,tg_url,phone,evidence[:500],cid))
                    event(c,'contact_saved',str(cid));out={'ok':True}
                elif path=='/api/message':
                    cid=int(x['id']); body=str(x.get('body','')).strip()
                    if not body: raise ValueError('Сообщение не может быть пустым')
                    c.execute("UPDATE companies SET draft_message=?,status=CASE WHEN status='Новая' THEN 'Сообщение подготовлено' ELSE status END WHERE id=?",(body[:4000],cid));event(c,'message_saved',str(cid));out={'ok':True}
                elif path=='/api/status':
                    cid=int(x['id']); status=str(x.get('status',''))
                    allowed=('Новая','Сообщение подготовлено','Написал','Ответил','Не подходит')
                    if status not in allowed: raise ValueError('Неизвестный статус')
                    c.execute('UPDATE companies SET status=? WHERE id=?',(status,cid));event(c,'status',f'{cid}: {status}');out={'ok':True}
                else: self.send_error(404);return
            self.respond(out)
        except Exception as e:
            if isinstance(e,urllib.error.HTTPError):
                try:
                    payload=json.loads(e.read(4096)); detail=payload.get('error',{}); detail=detail.get('message','') if isinstance(detail,dict) else str(detail)
                except Exception: detail=''
                message=f'Сервис карт ответил HTTP {e.code}'+(f': {detail}' if detail else '. Проверьте тип ключа и права доступа к API')
            elif isinstance(e,urllib.error.URLError): message='Нет соединения с сервисом карт: '+str(e.reason)[:150]
            else: message=str(e) if isinstance(e,(ValueError,SecretStorageError)) else 'Операция не выполнена. Проверьте настройки и повторите попытку.'
            self.respond({'error':message[:400]},400)

def run_server():
    global ACTIVE_PORT
    init()
    threading.Thread(target=worker,daemon=True).start()
    threading.Thread(target=discovery,daemon=True).start()
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    ACTIVE_PORT=server.server_address[1]
    return server

if __name__=='__main__':
    server=run_server()
    print(f'Юрий CRM: http://{HOST}:{PORT}',flush=True)
    try: server.serve_forever()
    finally: STOP.set();server.server_close()



