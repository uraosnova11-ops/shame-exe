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

ROOT = Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent))
DATA = Path(os.environ.get('YURI_DATA_DIR', str(Path(os.environ.get('LOCALAPPDATA',str(Path.home()))) / 'YuriCRM')))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'app.sqlite3'
if not DB.exists() and (ROOT/'data'/'app.sqlite3').exists() and (ROOT/'data').resolve()!=DATA.resolve():
    shutil.copy2(ROOT/'data'/'app.sqlite3',DB)
    if (ROOT/'data'/'demos').exists(): shutil.copytree(ROOT/'data'/'demos',DATA/'demos',dirs_exist_ok=True)
HOST = '127.0.0.1'  # Desktop UI only; never expose the database on the LAN.
PORT = int(os.environ.get('YURI_PORT', '8787'))
ACTIVE_PORT = PORT
PUBLIC_URL = os.environ.get('YURI_PUBLIC_URL', '').rstrip('/')
TZ = timezone(timedelta(hours=3))  # Moscow has used UTC+3 year-round since 2014.
STOP = threading.Event()
DEFAULT = dict(name='Юрий', city='', niches='', districts='', target_count=10, review_threshold=30, demo_daily=5, demo_retention_days=30, services='Создание и обновление сайтов для малого бизнеса', portfolio='', prices='', promises='', max_analysis_per_day=30, daily_budget_rub=0, auto_search=False, yandex_storage_allowed=False, wizard_step=1, public_url='', mobile_token='')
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
        merged['auto_search']=False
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
    # Contacts are deliberately not collected in the discovery workflow.
    fresh=c.execute('SELECT * FROM companies WHERE id=?',(cur.lastrowid,)).fetchone()
    c.execute("UPDATE companies SET draft_message=?,status='Сообщение подготовлено' WHERE id=?",(make_message(fresh,settings(c)),cur.lastrowid))
    score,reasons=priority(fresh,{'status':'pending','findings':[]},settings(c))
    c.execute('UPDATE companies SET score=?,reasons=? WHERE id=?',(score,json.dumps(reasons,ensure_ascii=False),cur.lastrowid))
    event(c,'company_added',f'{cur.lastrowid}: {name} ({source})')
    if source=='osm' and x.get('website'): queue(c,'analyze',cur.lastrowid)
    return cur.lastrowid

# OSM contributors publish local business objects under the ODbL. These
# fixed bounding boxes avoid geocoding and keep requests small and predictable.
OSM_CITIES=(
    ('Тверь',(56.79,35.78,56.95,36.10)),('Калуга',(54.46,36.08,54.61,36.42)),
    ('Рязань',(54.54,39.54,54.73,39.95)),('Владимир',(56.05,40.25,56.19,40.56)),
    ('Тула',(54.10,37.45,54.28,37.80)),('Псков',(57.74,28.22,57.87,28.48)),
    ('Кострома',(57.70,40.82,57.84,41.12)),('Ярославль',(57.54,39.74,57.74,40.06)),
    ('Курск',(51.64,36.05,51.83,36.30)),('Белгород',(50.50,36.48,50.71,36.72)),
    ('Орёл',(52.91,36.00,53.01,36.18)),('Великий Новгород',(58.48,31.20,58.60,31.40)),
    ('Ростов-на-Дону',(47.15,39.50,47.34,39.92)),
)
OSM_SHOPS={'bakery':'пекарня','hairdresser':'салон красоты','beauty':'салон красоты',
           'florist':'цветочный магазин','car_repair':'автосервис','bicycle_repair_station':'мастерская',
           'tailor':'ателье','convenience':'магазин','dry_cleaning':'химчистка'}
OSM_AMENITIES={'cafe':'кафе','restaurant':'кафе','car_wash':'автомойка','fast_food':'кафе'}
OSM_CRAFTS={'carpenter':'мастерская','electrician':'электромонтаж','plumber':'ремонт',
            'painter':'ремонт','photographer':'фотостудия','shoemaker':'мастерская'}

def overpass_items(city):
    name,bbox=city
    b=','.join(str(v) for v in bbox)
    query=(f'[out:json][timeout:20];('
           f'nwr["shop"~"^(bakery|hairdresser|beauty|florist|car_repair|tailor|dry_cleaning)$"]({b});'
           f'nwr["amenity"~"^(cafe|restaurant|car_wash)$"]({b});'
           f'nwr["craft"~"^(carpenter|electrician|plumber|painter|photographer|shoemaker)$"]({b});'
           ');out center 140;')
    payload=urllib.parse.urlencode({'data':query}).encode()
    endpoints=('https://maps.vk.com/osm/tools/overpass/api/interpreter',
               'https://overpass.private.coffee/api/interpreter')
    for index,endpoint in enumerate(endpoints):
        req=urllib.request.Request(endpoint,data=payload,
            headers={'User-Agent':'LiniyaDesktop/1.1 (contact: https://github.com/uraosnova11-ops/shame-exe)',
                     'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=25) as response:
                raw=response.read(2_000_000)
                try: result=json.loads(raw)
                except json.JSONDecodeError:
                    preview=raw[:150].decode('utf-8','replace').replace('\n',' ')
                    if re.search(r'captcha|access.denied|blocked|rate.limit|too.many.requests',preview,re.I):
                        raise ValueError('Источник ограничил доступ: '+preview[:90])
                    if index==len(endpoints)-1:
                        raise ValueError('Оба источника вернули не JSON: '+preview[:90])
                    continue
                if not isinstance(result,dict) or not isinstance(result.get('elements'),list):
                    raise ValueError('Неожиданный формат ответа источника')
                return result['elements']
        except urllib.error.HTTPError as error:
            # A server outage can be retried elsewhere; a denial or rate limit cannot.
            if error.code in (502,503,504) and index<len(endpoints)-1: continue
            raise
        except (urllib.error.URLError,TimeoutError):
            if index==len(endpoints)-1: raise

def osm_candidate(element,city):
    tags=element.get('tags') or {}
    name=str(tags.get('name') or '').strip()
    typ=element.get('type')
    ident=element.get('id')
    if not name or typ not in ('node','way','relation') or not isinstance(ident,int): return None
    if any(v in tags for v in ('brand','brand:wikidata','operator:wikidata','network','ref:vatin')): return None
    if re.search(r'(^|\W)(сеть|филиал|франшиза)(\W|$)',name,re.I): return None
    category=(OSM_SHOPS.get(tags.get('shop')) or OSM_AMENITIES.get(tags.get('amenity'))
              or OSM_CRAFTS.get(tags.get('craft')))
    if not category: return None
    address=', '.join(str(tags[k]) for k in ('addr:street','addr:housenumber') if tags.get(k))
    address=city+((', '+address) if address else '')
    website=next((str(tags[k]).strip() for k in ('website','contact:website','url') if tags.get(k)), '')
    if website and not re.match(r'^https?://',website,re.I): website=''
    if website and re.search(r'^https?://(?:www\.)?(?:vk\.com|t\.me|instagram\.com|facebook\.com|2gis\.ru|yandex\.ru)/',website,re.I): website=''
    return dict(name=name,category=category,address=address,source='osm',source_id=f'{typ}/{ident}',
                map_url=f'https://www.openstreetmap.org/{typ}/{ident}',website=website)

def search_osm(c, target, city_filter='', niches_filter=''):
    if not isinstance(target,int) or target<1 or target>100: raise ValueError('Укажите количество от 1 до 100')
    cities=list(OSM_CITIES)
    if city_filter:
        cities=[item for item in cities if label(item[0])==label(city_filter)]
        if not cities: raise ValueError('Город пока не поддерживается: очистите необязательный фильтр для поиска по России')
    else:
        offset=int(settings(c).get('search_cursor',0))%len(cities)
        cities=cities[offset:]+cities[:offset]
    wanted=[v.strip().lower() for v in niches_filter.split(',') if v.strip()]
    # The public Overpass instance is shared: at most 10 requests per run.
    added=0; errors=[]; scanned=0
    for city in cities[:10]:
        if added>=target or STOP.is_set(): break
        if count(c,'osm_requests')>=80:
            errors.append('Достигнут дневной лимит запросов к публичному источнику');break
        bump(c,'osm_requests')
        scanned+=1
        try: elements=overpass_items(city)
        except (urllib.error.URLError,TimeoutError,ValueError) as exc:
            errors.append(f'{city[0]}: {str(exc)[:100]}');continue
        candidates=[osm_candidate(item,city[0]) for item in elements]
        candidates=[v for v in candidates if v and (not wanted or any(w in v['category'] for w in wanted))]
        # A missing website tag is a research opportunity, not proof of no website.
        candidates.sort(key=lambda v:(bool(v['website']),v['source_id']))
        # Try distinct niches before filling remaining slots in this city.
        seen_categories=set()
        diverse=[];remainder=[]
        for item in candidates:
            if item['category'] not in seen_categories:
                seen_categories.add(item['category']);diverse.append(item)
            else: remainder.append(item)
        candidates=diverse+remainder
        limit=max(2,(target+len(cities)-1)//len(cities))
        for item in candidates[:min(12,limit*3)]:
            if added>=target or added>=limit*scanned: break
            before=c.execute('SELECT COUNT(*) AS n FROM companies').fetchone()['n']
            add_company(c,item)
            added+=c.execute('SELECT COUNT(*) AS n FROM companies').fetchone()['n']-before
        if not city_filter:
            s=settings(c); s['search_cursor']=(int(s.get('search_cursor',0))+1)%len(OSM_CITIES)
            c.execute('UPDATE settings SET body=? WHERE id=1',(json.dumps(s,ensure_ascii=False),))
        if added<target: time.sleep(1)
    if errors and not added: raise ValueError('Источник OpenStreetMap сейчас недоступен: '+'; '.join(errors[:2]))
    event(c,'search_osm',f'added={added}; cities={scanned}; errors={len(errors)}')
    return {'added':added,'scanned':scanned,'errors':errors[:3]}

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
        if not body: findings.append({'type':'technical','text':'Ответ сайта не содержит HTML'})
        if body and not re.search(r'<meta[^>]+name=["\']viewport',body,re.I): findings.append({'type':'technical','text':'Не найден meta viewport: адаптивность требует ручной проверки'})
        if body and not re.search(r'<title\b[^>]*>\s*\S',body,re.I): findings.append({'type':'technical','text':'Не найден заполненный заголовок страницы'})
        if body and not re.search(r'(<nav\b|href=["\']#|<a\b)',body,re.I): findings.append({'type':'observation','text':'На первой странице не обнаружены ссылки навигации'})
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
    findings=[f['text'] for f in analysis.get('findings',[]) if f.get('type') in ('technical','observation')]
    site_status=analysis.get('status')
    if site_status=='checked' and findings:
        fact='При просмотре сайта заметил: '+findings[0].rstrip('.')+'.'
        proposal='Могу обновить страницу так, чтобы клиентам было проще разобраться в услугах и связаться с вами.'
    elif row['website']:
        fact='Увидел ссылку на сайт в вашей карточке, но пока не могу достоверно оценить его работу.'
        proposal='Могу предложить аккуратное обновление страницы с понятными услугами и контактами.'
    else:
        fact='Не нашёл ссылку на ваш сайт в карточке компании — возможно, она размещена в другом месте.'
        proposal='Могу сделать небольшую страницу с услугами, адресом и удобной связью.'
    name=row['name']; sender=s.get('name') or 'Юрий'
    variants=[
        f'Здравствуйте! Меня зовут {sender}, занимаюсь созданием и обновлением сайтов. Обратил внимание на «{name}»: {fact} {proposal} Хотите, расскажу, как это могло бы выглядеть?',
        f'Добрый день! Посмотрел информацию о «{name}». {fact} Я {sender}, разрабатываю сайты для бизнеса по России. {proposal} Удобно обсудить такой вариант?',
        f'Здравствуйте! Пишу по поводу «{name}»: {fact} Я {sender}; могу помочь с созданием или обновлением сайта, чтобы нужная информация была на виду. Интересно посмотреть, что можно улучшить?',
        f'Добрый день! Я {sender}, делаю сайты для небольших компаний. Пока изучал «{name}», заметил следующее: {fact} {proposal} Могу коротко описать идею для вашей компании?',
    ]
    return variants[int(row['id'] or 0)%len(variants)]

def perform(c, job):
    cid=job['company_id']; row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
    if not row: return
    s=settings(c)
    if job['kind']=='analyze':
        if count(c,'analysis')>=int(s['max_analysis_per_day']): raise ValueError('Дневной лимит анализа')
        replace_draft=row['draft_message']==make_message(row,s)
        a=inspect_site(row['website']); score,reasons=priority(row,a,s)
        c.execute('UPDATE companies SET analysis=?,score=?,reasons=?,checked_at=? WHERE id=?',(json.dumps(a,ensure_ascii=False),score,json.dumps(reasons,ensure_ascii=False),now(),cid))
        fresh=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
        if not fresh['draft_message'] or replace_draft:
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
            s=settings(c); safe_settings={k:v for k,v in s.items() if k!='mobile_token'}
            self.respond(dict(settings=safe_settings,companies=companies,jobs=[dict(r) for r in c.execute("SELECT * FROM jobs WHERE kind!='send' ORDER BY id DESC LIMIT 100")],source_status='Источник: OpenStreetMap / Overpass. Ссылки ведут на конкретные объекты карты. Отсутствие сайта в карточке не означает, что сайта нет. © OpenStreetMap contributors · ODbL 1.0.'))
    def do_POST(self):
        try:
            if not self.authorized(): self.deny();return
            x=self.read(); path=urllib.parse.urlparse(self.path).path
            with db() as c:
                if path=='/api/integrations':
                    raise ValueError('Ввод ключей отключён. Для автоматического сбора нужен разрешённый источник данных.')
                elif path=='/api/settings':
                    s=settings(c)
                    for k,v in x.items():
                        if k in ('name','city','niches','target_count','review_threshold'): s[k]=v
                    c.execute('UPDATE settings SET body=? WHERE id=1',(json.dumps(s,ensure_ascii=False),));event(c,'settings','Изменены настройки');out={'ok':True}
                elif path=='/api/import':
                    records=x.get('companies',[])
                    if not isinstance(records,list) or len(records)>500: raise ValueError('Передайте массив до 500 компаний за запрос')
                    ids=[add_company(c,r) for r in records];out={'ids':ids}
                elif path=='/api/search':
                    result=search_osm(c,int(x.get('count',0)),str(x.get('city','')).strip(),str(x.get('niches','')).strip())
                    out=result
                elif path=='/api/variant':
                    cid=int(x['id']); row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
                    if not row: raise ValueError('Компания не найдена')
                    n=int(x.get('variant',0))%4
                    body=make_message(dict(row,id=n),settings(c))
                    c.execute("UPDATE companies SET draft_message=?,status=CASE WHEN status='Новая' THEN 'Сообщение подготовлено' ELSE status END WHERE id=?",(body,cid))
                    out={'body':body,'variant':n}
                elif path in ('/api/analyze','/api/demo'):
                    cid=int(x['id']); row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
                    if not row: raise ValueError('Компания не найдена')
                    queue(c,'analyze' if path=='/api/analyze' else 'demo',cid)
                    out={'ok':True}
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
            elif isinstance(e,urllib.error.URLError): message='Нет соединения с OpenStreetMap: '+str(e.reason)[:150]
            else: message=str(e) if isinstance(e,ValueError) else 'Операция не выполнена. Проверьте настройки и повторите попытку.'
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




