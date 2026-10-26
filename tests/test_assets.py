import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from personal_finance.web.app import app, get_db, require_user
from personal_finance.web.db import Base
from personal_finance.web.models import Asset, User


class AssetsTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[require_user] = lambda: User(name='Test')
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def add(self, name='Savings', asset_type='Cash', value='123.45'):
        return self.client.post('/assets', data=dict(name=name, asset_type=asset_type, value=value), follow_redirects=False)

    def test_create_persist_edit_and_dates(self):
        with patch('personal_finance.web.app.asset_today', return_value=date(2026, 4, 1)):
            self.assertEqual(self.add().status_code, 303)
        asset = self.db.scalar(select(Asset))
        self.assertEqual(asset.value, Decimal('123.45'))
        self.assertEqual(asset.as_of, date(2026, 4, 1))
        with patch('personal_finance.web.app.asset_today', return_value=date(2026, 5, 2)):
            response = self.client.post(f'/assets/{asset.id}', data=dict(name='New name', asset_type='Other', value='123.450'), follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.db.refresh(asset)
            self.assertEqual(asset.as_of, date(2026, 4, 1))
            self.assertEqual(asset.asset_type, 'Other')
            self.client.post(f'/assets/{asset.id}', data=dict(name='New name', asset_type='Other', value='234.56'))
        with Session(self.engine) as db:
            saved = db.get(Asset, asset.id)
            self.assertEqual(saved.value, Decimal('234.56'))
            self.assertEqual(saved.as_of, date(2026, 5, 2))
        self.assertIn('02 May 2026', self.client.get('/reports/net-worth').text)

    def test_report_totals_types_and_mixed_dates(self):
        with patch('personal_finance.web.app.asset_today', return_value=date(2026, 4, 1)):
            self.add(value='0.10')
            self.add(name='Wallet', value='0.20')
        with patch('personal_finance.web.app.asset_today', return_value=date(2026, 5, 2)):
            self.add(name='Pension', asset_type='Pension Fund', value='1000')
            self.add(name='Shares', asset_type='Investments', value='2000')
            self.add(name='Home', asset_type='Other', value='3000')
        response = self.client.get('/reports/net-worth')
        self.assertEqual(response.status_code, 200)
        for expected in ['£6,000.30', '£0.30', '01 Apr 2026 to 02 May 2026', 'Pension Fund', 'Investments', 'Other', 'Cash']:
            self.assertIn(expected, response.text)

    def test_invalid_values_do_not_write(self):
        for value in ['-1', 'NaN', 'Infinity', '1.234', '100000000000000', 'garbage', '', '1e99999']:
            with self.subTest(value=value):
                self.assertEqual(self.add(value=value).status_code, 422)
        self.assertEqual(self.add(name='   ').status_code, 422)
        self.assertEqual(self.add(name='a' * 121).status_code, 422)
        self.assertEqual(self.add(asset_type='Debt').status_code, 422)
        self.assertEqual(self.db.scalars(select(Asset)).all(), [])

    def test_invalid_edit_preserves_record_and_form_input(self):
        self.add()
        asset = self.db.scalar(select(Asset))
        response = self.client.post(f'/assets/{asset.id}', data=dict(name='Changed', asset_type='Cash', value='-1'))
        self.assertEqual(response.status_code, 422)
        self.assertIn('value="Changed"', response.text)
        self.db.refresh(asset)
        self.assertEqual(asset.name, 'Savings')
        self.assertEqual(asset.value, Decimal('123.45'))
        self.assertEqual(self.client.post('/assets/999', data=dict(name='Missing', asset_type='Cash', value='1')).status_code, 404)

    def test_empty_zero_and_escaped_names(self):
        self.assertIn('No assets recorded yet', self.client.get('/reports/net-worth').text)
        self.assertIn('No assets yet', self.client.get('/assets').text)
        self.assertEqual(self.add(name='<script>alert(1)</script>', value='0').status_code, 303)
        for url in ['/assets', '/reports/net-worth']:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn('&lt;script&gt;', response.text)
            self.assertNotIn('<script>alert(1)</script>', response.text)
