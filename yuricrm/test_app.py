import os
import tempfile
import unittest
from unittest.mock import patch

os.environ['YURI_DATA_DIR']=tempfile.mkdtemp(prefix='liniya-test-')
os.environ['YURI_PORT']='0'
import app

class LiniyaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls): app.init()
    def setUp(self):
        with app.db() as c:
            for table in ('companies','jobs','messages','events','counters'): c.execute(f'DELETE FROM {table}')
    def test_osm_search_keeps_direct_links_without_contacts_and_deduplicates(self):
        items=[{'type':'node','id':123456,'tags':{'name':'Пекарня Уют','shop':'bakery'}},
               {'type':'way','id':345678,'tags':{'name':'Мастерская Тест','craft':'carpenter','website':'https://example.org'}},
               {'type':'node','id':7,'tags':{'name':'Сетевая','shop':'bakery','brand:wikidata':'Q123'}}]
        with patch.object(app,'overpass_items',return_value=items):
            with app.db() as c:
                result=app.search_osm(c,2,'Тверь')
                rows=c.execute('SELECT * FROM companies ORDER BY id').fetchall()
                again=app.search_osm(c,2,'Тверь')
        self.assertEqual(result['added'],2)
        self.assertEqual(again['added'],0)
        self.assertTrue(all(not row['phone'] and not row['telegram_url'] for row in rows))
        self.assertEqual({r['map_url'] for r in rows},{'https://www.openstreetmap.org/node/123456','https://www.openstreetmap.org/way/345678'})
        self.assertIn('Не нашёл ссылку на ваш сайт',rows[0]['draft_message'])
    def test_message_variants_and_missing_website_precision(self):
        with app.db() as c:
            cid=app.add_company(c,dict(name='Студия',category='салон красоты',address='Псков',source='osm',source_id='node/9',map_url='https://www.openstreetmap.org/node/9'))
            row=dict(c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone())
            texts=[app.make_message(dict(row,id=i),app.settings(c)) for i in range(4)]
        self.assertEqual(len(set(texts)),4)
        self.assertTrue(all('не нашёл ссылку на ваш сайт' in text.lower() for text in texts))
        self.assertTrue(all('у вас нет сайта' not in text.lower() for text in texts))
    def test_auto_search_spreads_results_between_cities(self):
        def fake(city):
            base=1000 if city[0]=='Тверь' else 2000
            return [{'type':'node','id':base+i,'tags':{'name':f'Компания {city[0]} {i}','shop':'bakery' if i%2 else 'florist'}} for i in range(4)]
        with patch.object(app,'overpass_items',side_effect=fake),patch.object(app.time,'sleep'):
            with app.db() as c:
                s=app.settings(c);s['search_cursor']=0
                c.execute('UPDATE settings SET body=? WHERE id=1',(__import__('json').dumps(s),))
                result=app.search_osm(c,4)
                rows=c.execute("SELECT address FROM companies WHERE source='osm'").fetchall()
        self.assertEqual(result['added'],4)
        self.assertGreaterEqual(len({r['address'].split(',')[0] for r in rows}),2)

if __name__=='__main__': unittest.main()
