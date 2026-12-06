"""Conservative, bounded site discovery. A search hit alone is never a lead."""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import app

CITIES = ('Тверь','Калуга','Рязань','Псков','Тула','Вологда','Кострома','Томск',
          'Курск','Владимир','Брянск','Орёл','Смоленск','Чебоксары','Саранск',
          'Иваново','Тамбов','Белгород','Пенза','Барнаул','Ставрополь','Киров')
NICHES = ('салон красоты','барбершоп','пекарня','кофейня','автосервис',
          'ремонт обуви','цветочный магазин','клининг','мастерская мебели','ремонт техники')
DIRECTORIES = ('yandex.','2gis.','openstreetmap.','vk.com','t.me','instagram.',
               'avito.','zoon.','flamp.','tripadvisor.','wikipedia.','wikidata.',
               'spravker.','orgpage.','yellowpages.','profi.','business.site')
CHAINS = ('франшиза','филиалы','сеть салонов','сеть ресторанов','нашими филиалами')
MAX_QUERIES = 150  # Per run, far below the plan's 1,000 monthly credits.


def tavily_search(key, query):
    payload=json.dumps({'query':query+' официальный сайт', 'search_depth':'basic',
                        'max_results':10, 'include_answer':False,
                        'include_raw_content':False, 'auto_parameters':False},ensure_ascii=False).encode()
    req=urllib.request.Request('https://api.tavily.com/search',data=payload,headers={
        'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
    try:
        with urllib.request.urlopen(req,timeout=25) as response:
            data=json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401,403): raise ValueError('Ключ Tavily недействителен или доступ запрещён') from None
        if exc.code in (429,432,433): raise ValueError('Лимит бесплатного доступа Tavily достигнут; поиск остановлен') from None
        raise ValueError(f'Tavily ответил HTTP {exc.code}') from None
    return data.get('results',[]) if isinstance(data,dict) else []


class PageSignals(HTMLParser):
    def __init__(self):
        super().__init__();self.title='';self.heading='';self.visible='';self._title=False;self._heading=False
        self.links=[];self.images=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='title':self._title=True
        if tag=='h1':self._heading=True
        if tag=='a' and a.get('href'):self.links.append(a['href'])
        if tag=='img' and a.get('src'):self.images.append(a['src'])
    def handle_endtag(self,tag):
        if tag=='title':self._title=False
        if tag=='h1':self._heading=False
    def handle_data(self,data):
        if self._title:self.title+=data
        if self._heading:self.heading+=data
        self.visible+=data+' '


def candidate(hit, city, niche):
    url=str(hit.get('url',''))
    try:
        parsed=urllib.parse.urlparse(app.safe_url(url))
    except ValueError:return None
    host=(parsed.hostname or '').lower()
    if any(bad in host for bad in DIRECTORIES):return None
    if parsed.path.count('/')>2 or re.search(r'/blog/|/news/|/article/',parsed.path,re.I):return None
    title=str(hit.get('title','')).strip()
    snippet=str(hit.get('content',''))
    if city.lower() not in (title+' '+snippet).lower():return None
    name=re.split(r'\s+[|—–-]\s+',title)[0].strip(' «»')[:120]
    if not name or len(name)<3 or re.search(r'каталог|список|рейтинг|топ\s*\d+',name,re.I):return None
    return name,url,host


def audit(url, name, city):
    """Only a verified HTTP 404/410 on an internal link/image qualifies a lead."""
    url=app.safe_url(url)
    opener=urllib.request.build_opener(app.NoRedirect)
    with opener.open(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 (Liniya site review)'}),timeout=10) as r:
        if 'html' not in r.headers.get('Content-Type','').lower():return None
        body=r.read(350000).decode('utf-8','replace');final=r.url
    page=PageSignals();page.feed(body)
    text=(page.title+' '+page.heading+' '+page.visible[:20000]).lower()
    # A search snippet cannot establish that a website belongs to a business.
    tokens=[w for w in re.findall(r'[\wа-яё]{4,}',name.lower()) if w not in ('салон','кафе','магазин','автосервис','пекарня')]
    if not tokens or not any(w in text for w in tokens):return None
    if city.lower() not in text:return None
    if any(mark in text for mark in CHAINS):return None
    root=urllib.parse.urlparse(final).hostname
    broken=[]; checked=[]
    for kind,values in (('ссылка',page.links),('изображение',page.images)):
        for raw in values:
            if len(checked)>=8 or len(broken)>=3:break
            target=urllib.parse.urljoin(final,raw)
            p=urllib.parse.urlparse(target)
            if p.hostname!=root or p.path in ('','/') or p.scheme not in ('http','https') or target in checked:continue
            checked.append(target)
            try:
                app.safe_url(target)
                with opener.open(urllib.request.Request(target,headers={'User-Agent':'Mozilla/5.0 (Liniya site review)'}),timeout=6) as r:r.read(1)
            except urllib.error.HTTPError as exc:
                if exc.code in (404,410):broken.append({'type':'technical','text':f'На сайте обнаружено недоступное {kind}: HTTP {exc.code}', 'url':target,'http_status':exc.code})
            except (OSError,ValueError):pass  # A timeout or block does not prove a defect.
        if len(checked)>=8 or len(broken)>=3:break
    if not broken:return None
    return {'status':'checked','findings':broken,'details':{
        'final_url':final,'checked_links':len(checked),'checked_at':app.now(),
        'method':'Проверка внутренних ссылок/изображений; мобильное отображение не оценено'}}


def search_companies(key,target,city_filter='',niches_filter=''):
    try:
        cities=[x.strip() for x in city_filter.split(',') if x.strip()][:8] or list(CITIES)
        niches=[x.strip() for x in niches_filter.split(',') if x.strip()][:8] or list(NICHES)
        # Cursor persists across restarts, varying the first city and niche.
        with app.db() as c: cursor=int(app.settings(c).get('tavily_cursor',0))
        pairs=[(cities[(i+cursor)%len(cities)],niches[((i+cursor)//len(cities)+i)%len(niches)])
               for i in range(min(MAX_QUERIES,len(cities)*len(niches)))]
        seen=set()
        for city,niche in pairs:
            if app.STOP.is_set() or app.SEARCH_CANCEL.is_set() or app.SEARCH_STATE['matched']>=target:break
            with app.db() as c:
                s=app.settings(c)
                s['tavily_cursor']=int(s.get('tavily_cursor',0))+1
                c.execute('UPDATE settings SET body=? WHERE id=1',(json.dumps(s,ensure_ascii=False),))
            results=tavily_search(key,f'{niche} {city}')
            app.SEARCH_STATE['queries']+=1
            for hit in results:
                if app.SEARCH_CANCEL.is_set() or app.SEARCH_STATE['matched']>=target:break
                c=candidate(hit,city,niche)
                if not c:continue
                name,url,host=c
                if host in seen:continue
                seen.add(host);app.SEARCH_STATE['viewed']+=1
                with app.db() as db:
                    if db.execute("SELECT 1 FROM companies WHERE website LIKE ? AND source!='osm'",('%://'+host+'/%',)).fetchone():continue
                    if db.execute("SELECT 1 FROM companies WHERE lower(name)=lower(?) AND address LIKE ? AND source!='osm'",(name,city+'%')).fetchone():continue
                try:report=audit(url,name,city)
                except (OSError,ValueError,urllib.error.URLError):report=None
                app.SEARCH_STATE['checked']+=1
                if not report:continue
                with app.db() as db:
                    cid=app.add_company(db,{'name':name,'address':city,'category':niche,'source':'tavily',
                                             'source_id':host,'website':url})
                    row=db.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
                    if row['do_not_contact']:continue
                    score,reasons=app.priority(row,report,app.settings(db))
                    db.execute('UPDATE companies SET analysis=?,score=?,reasons=?,checked_at=?,draft_message=? WHERE id=?',
                               (json.dumps(report,ensure_ascii=False),score,json.dumps(reasons,ensure_ascii=False),app.now(),
                                app.make_message_from_report(row,report,app.settings(db)),cid))
                    db.execute("UPDATE jobs SET state='cancelled' WHERE kind='analyze' AND company_id=? AND state='queued'",(cid,))
                app.SEARCH_STATE['matched']+=1
            time.sleep(.2)
        app.SEARCH_STATE['message']=('Поиск остановлен. Сохранено '+str(app.SEARCH_STATE['matched'])+' результатов.' if app.SEARCH_CANCEL.is_set() else 'Найдено '+str(app.SEARCH_STATE['matched'])+' из '+str(target)+
           '. Остальные кандидаты не прошли проверку или достигнут лимит запросов.' if app.SEARCH_STATE['matched']<target
           else 'Найдено нужное количество подтверждённых сайтов.')
    except Exception as exc:
        # Do not log request headers, keys or raw exception payloads.
        app.SEARCH_STATE['message']=str(exc) if isinstance(exc,ValueError) else 'Поиск прерван из-за ошибки сети или сайта.'
    finally:
        app.SEARCH_STATE['running']=False
