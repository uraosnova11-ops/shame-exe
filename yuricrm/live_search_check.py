"""One real source check on the Windows runner; no fixtures or fake listings."""
import json
import os
import tempfile
import urllib.request

os.environ['YURI_DATA_DIR']=tempfile.mkdtemp(prefix='liniya-live-')
os.environ['YURI_PORT']='0'
import app

app.init()
with app.db() as c:
    result=app.search_osm(c,2,'Тверь')
    rows=c.execute("SELECT name,map_url,address FROM companies WHERE source='osm'").fetchall()
    if not rows: raise RuntimeError(f'Live OpenStreetMap search returned no companies: {result}')
    url=rows[0]['map_url']
    if not url.startswith(('https://www.openstreetmap.org/node/','https://www.openstreetmap.org/way/','https://www.openstreetmap.org/relation/')):
        raise RuntimeError('No direct business object link')
with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'LiniyaDesktop/1.1'}),timeout=15) as page:
    if page.status!=200: raise RuntimeError(f'Object link status {page.status}')
with app.db() as c:
    saved=c.execute('SELECT name,map_url,address FROM companies WHERE map_url=?',(url,)).fetchone()
    if not saved: raise RuntimeError('Company not persisted after connection reopened')
print(json.dumps({'company':saved['name'],'city':saved['address'].split(',')[0],
                  'direct_link':url,'source_results':len(rows),'saved':True},ensure_ascii=False))
