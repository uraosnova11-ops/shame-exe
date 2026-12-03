import os
import tempfile
import unittest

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
            self.assertEqual(row['status'], 'Новая')
            self.assertFalse(c.execute("SELECT 1 FROM jobs WHERE kind='send'").fetchone())
    def test_mobile_access_token_created(self):
        with app.db() as c: self.assertTrue(app.settings(c).get('mobile_token'))

if __name__ == '__main__': unittest.main()

