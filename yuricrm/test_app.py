import json
import os
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

os.environ['YURI_DATA_DIR']=tempfile.mkdtemp(prefix='liniya-test-')
os.environ['YURI_PORT']='0'
import app


class LiniyaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.init()
        cls.server=app.run_server()
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        app.STOP.set()

    def setUp(self):
        with app.db() as c:
            for table in ('companies','jobs','messages','events','counters'):
                c.execute(f'DELETE FROM {table}')

    def api(self,path,payload=None):
        url=f'http://127.0.0.1:{self.server.server_address[1]}/api/{path}'
        body=json.dumps(payload).encode() if payload is not None else None
        req=urllib.request.Request(url,data=body,headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=5) as r:
            return json.load(r)

    def test_reject_restore_and_cross_source_duplicate(self):
        with app.db() as c:
            cid=app.add_company(c,dict(name='Студия Рядом',category='салон красоты',
                address='Тверь, проспект Мира, 2',source='manual',source_id='one',
                map_url='https://example.org/company/1'))
        self.api('reject',{'id':cid})
        self.assertNotIn(cid,[r['id'] for r in self.api('state')['companies']])
        self.assertIn(cid,[r['id'] for r in self.api('state')['rejected']])
        app.init()  # Restart migration must preserve the rejection flag.
        with app.db() as c:
            again=app.add_company(c,dict(name='Студия Рядом',category='салон красоты',
                address='Тверь, пр. Мира 2',source='second',source_id='two',
                map_url='https://example.org/company/2'))
        self.assertEqual(cid,again)
        self.api('restore',{'id':cid})
        self.assertIn(cid,[r['id'] for r in self.api('state')['companies']])

    def test_no_osm_and_no_inferred_site_problem(self):
        with app.db() as c:
            with self.assertRaises(ValueError):
                app.add_company(c,dict(name='Тест',category='кафе',address='Псков',source='osm'))
            cid=app.add_company(c,dict(name='Кафе Берег',category='кафе',address='Псков',
                source='manual',map_url='https://example.org/card'))
            row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
            score,reasons=app.priority(row,{'status':'not_listed','findings':[]},app.settings(c))
        self.assertEqual(score,0)
        self.assertEqual(reasons,[])
        self.assertEqual(app.inspect_site('')['status'],'not_listed')

    def test_distinct_templates_do_not_invent_absence(self):
        with app.db() as c:
            cid=app.add_company(c,dict(name='Мастерская Весна',category='ремонт',
                address='Калуга',source='manual',map_url='https://example.org/card'))
            row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
            variants=[app.make_message(row,app.settings(c),i) for i in range(8)]
        self.assertEqual(len(set(variants)),8)
        self.assertTrue(all('не нашёл ссылку на ваш сайт' in v.lower() for v in variants))
        self.assertTrue(all('у вас нет сайта' not in v.lower() for v in variants))
        self.assertGreater(len({v.split('!')[0] for v in variants}),1)

    def test_free_search_keeps_only_verified_site_and_rejection(self):
        import discovery_tavily as d
        app.STOP.clear()
        hit={'title':'Студия Весна — Калуга','url':'https://vesna-test.example/',
             'content':'Студия Весна в Калуге: официальный сайт'}
        report={'status':'checked','findings':[{'type':'technical','text':'Внутренняя ссылка HTTP 404',
                 'url':'https://vesna-test.example/prices','http_status':404}],
                'details':{'final_url':hit['url'],'checked_at':app.now()}}
        with patch.object(d,'tavily_search',return_value=[hit]),patch.object(d,'audit',return_value=report),\
             patch.object(app,'safe_url',side_effect=lambda u:u):
            d.search_companies('fake-test-key',1,'Калуга','салон красоты')
            self.assertEqual(app.SEARCH_STATE['matched'],1)
            found=self.api('state')['companies']
            self.assertEqual(len(found),1)
            self.assertEqual(found[0]['analysis']['findings'][0]['http_status'],404)
            self.assertIn('HTTP 404',found[0]['draft_message'])
            self.api('reject',{'id':found[0]['id']})
            app.SEARCH_STATE.update(matched=0,viewed=0,checked=0,queries=0)
            d.search_companies('fake-test-key',1,'Калуга','салон красоты')
            self.assertEqual(app.SEARCH_STATE['matched'],0)
            self.assertEqual(self.api('state')['companies'],[])


if __name__=='__main__':
    unittest.main()
