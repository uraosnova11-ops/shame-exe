import os
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

os.environ['YURI_DATA_DIR'] = tempfile.mkdtemp(prefix='yuricrm-test-')
os.environ['YURI_PORT'] = '0'
import app

class YuriCRMTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls): app.init()
    def setUp(self):
        with app.db() as c:
            for table in ('companies','jobs','messages','events','counters'): c.execute(f'DELETE FROM {table}')
    def test_extracts_only_published_contacts(self):
        self.assertEqual(app.normalized_phone('Тел. 8 (928) 123-45-67'), '+79281234567')
        self.assertEqual(app.telegram_contact('https://t.me/test_bakery'), ('@test_bakery','https://t.me/test_bakery'))
        self.assertEqual(app.telegram_contact('просто название компании'), ('',''))
    def test_manual_workflow_has_no_send_job(self):
        with app.db() as c:
            cid=app.add_company(c,dict(name='Пекарня Тест',category='пекарня',address='Ростов-на-Дону',source='import',source_id='one',contacts='+7 928 123-45-67',map_url='https://2gis.ru/example'))
            row=c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone()
            self.assertEqual(row['phone'], '+79281234567')
            self.assertEqual(row['status'], 'Сообщение подготовлено')
            self.assertIn('Пекарня Тест',row['draft_message'])
            self.assertFalse(c.execute("SELECT 1 FROM jobs WHERE kind='send'").fetchone())
    def test_mobile_access_token_created(self):
        with app.db() as c: self.assertTrue(app.settings(c).get('mobile_token'))
    def test_2gis_page_size_and_pagination(self):
        urls=[]
        def fake_http(url):
            urls.append(url)
            page=int(parse_qs(urlparse(url).query)['page'][0])
            count=10 if page==1 else 1
            return {'result':{'items':[{'id':f'{page}-{i}','name':f'Пекарня {page}-{i}','full_address_name':'Ростов-на-Дону, ул. Тестовая','rubrics':[{'name':'пекарня'}]} for i in range(count)]}}
        with patch.object(app,'secret_store',return_value={'DGIS_KEY':'test'}),patch.object(app,'http_json',side_effect=fake_http):
            with app.db() as c: self.assertEqual(app.search_2gis(c,'пекарня'),11)
        self.assertEqual(len(urls),2)
        self.assertEqual([parse_qs(urlparse(u).query)['page_size'][0] for u in urls],['10','10'])

if __name__ == '__main__': unittest.main()

