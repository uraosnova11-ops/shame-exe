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
            self.assertEqual(row['status'], 'Сообщение подготовлено')
            self.assertIn('Пекарня Тест',row['draft_message'])
            self.assertFalse(c.execute("SELECT 1 FROM jobs WHERE kind='send'").fetchone())
    def test_phone_requires_public_source(self):
        with app.db() as c:
            with self.assertRaisesRegex(ValueError,'ссылка'):
                app.add_company(c,dict(name='Кафе',category='кафе',address='Пермь',source='import',source_id='third',phone='+7 928 123-45-67'))
    def test_variants_do_not_claim_absence_or_telegram_registration(self):
        with app.db() as c:
            cid=app.add_company(c,dict(name='Мастерская',category='ремонт',address='Тверь',source='import',source_id='second',phone='+7 928 123-45-67',map_url='https://example.com/card'))
            row=dict(c.execute('SELECT * FROM companies WHERE id=?',(cid,)).fetchone())
            variants=[app.make_message(dict(row,id=i),app.settings(c)) for i in range(4)]
        self.assertEqual(len(set(variants)),4)
        self.assertTrue(all('не нашёл ссылку на ваш сайт' in text.lower() for text in variants))
        self.assertTrue(all('Ростове-на-Дону' not in text for text in variants))

if __name__ == '__main__': unittest.main()

