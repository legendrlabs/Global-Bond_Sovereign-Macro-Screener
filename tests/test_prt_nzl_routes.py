import copy
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from test_http import Session, response
from sovereign_macro.http import HttpClient
from tempfile import TemporaryDirectory

import openpyxl

from sovereign_macro.models import DataError
from sovereign_macro.sources import parse_bpstat, parse_rbnz_b2
from sovereign_macro.config import load_config


def bpstat_payload(**overrides):
    data = {
        'version': '2.0', 'class': 'dataset', 'label': 'Yields', 'source': 'Bank of Portugal',
        'id': ['18', '19', '23', '29', '40', '45', '63', '70', 'reference_date'],
        'size': [1, 1, 1, 1, 1, 1, 1, 1, 3],
        'dimension': {
            '18': {'label': 'Source', 'category': {'index': ['4314'], 'label': {'4314': 'LSEG'}}},
            '19': {'label': 'Flows, stocks and prices', 'category': {'index': ['14'], 'label': {'14': 'Prices'}}},
            '23': {'label': 'Indicators', 'category': {'index': ['3482'], 'label': {'3482': 'Yield on TB (Treasury Bonds)'}}},
            '29': {'label': 'Metrics', 'category': {'index': ['3610'], 'label': {'3610': 'Average'}}},
            '40': {'label': 'Periodicity', 'category': {'index': ['4263'], 'label': {'4263': 'Daily'}}},
            '45': {'label': 'Residual maturity', 'category': {'index': ['2750'], 'label': {'2750': '5 years'}}},
            '63': {'label': 'Reference territory', 'category': {'index': ['349'], 'label': {'349': 'Portugal'}}},
            '70': {'label': 'Unit of measure', 'category': {'index': ['3327'], 'label': {'3327': 'Percentage'}}},
            'reference_date': {'label': 'Date', 'category': {
                'index': {'2026-12-02': 0, '2026-12-03': 1, '2026-12-04': 2}}},
        },
        'value': [3.3, None, 3.23],
        'status': ['F', 'F', 'F'],
        'extension': {'num_series': 14, 'series': [{'id': 12099457, 'label': 'Yield on Treasury bonds ... 5 years'}]},
    }
    data.update(overrides)
    return data


class BpstatTests(unittest.TestCase):
    def test_parses_daily_percent_and_skips_missing(self):
        self.assertEqual(parse_bpstat(bpstat_payload(), '12099457'),
                         [('2026-12-02', 3.3), ('2026-12-04', 3.23)])

    def test_sparse_value_object(self):
        rows = parse_bpstat(bpstat_payload(value={'0': 3.3, '2': 3.23}), '12099457')
        self.assertEqual(rows, [('2026-12-02', 3.3), ('2026-12-04', 3.23)])

    def test_rejects_other_series_or_definition_changes(self):
        with self.assertRaises(DataError):
            parse_bpstat(bpstat_payload(), '12099458')
        for dim, label in [('45', '10 years'), ('40', 'Monthly'), ('70', 'Basis points'), ('63', 'Spain'), ('29', 'Close'), ('23', 'Yield on swaps')]:
            data = copy.deepcopy(bpstat_payload())
            key = next(iter(data['dimension'][dim]['category']['label']))
            data['dimension'][dim]['category']['label'][key] = label
            with self.subTest(dim=dim), self.assertRaises(DataError):
                parse_bpstat(data, '12099457')

    def test_rejects_multiple_series_or_extra_dimension_size(self):
        data = bpstat_payload()
        data['extension']['series'].append({'id': 1})
        with self.assertRaises(DataError):
            parse_bpstat(data, '12099457')
        with self.assertRaises(DataError):
            parse_bpstat(bpstat_payload(size=[1, 1, 1, 1, 1, 2, 1, 1, 3]), '12099457')

    def test_rejects_length_mismatch_and_bad_dates(self):
        with self.assertRaises(DataError):
            parse_bpstat(bpstat_payload(value=[3.3]), '12099457')
        data = copy.deepcopy(bpstat_payload())
        data['dimension']['reference_date']['category']['index'] = {'2026-12': 0, '2026-12-03': 1, '2026-12-04': 2}
        with self.assertRaises(DataError):
            parse_bpstat(data, '12099457')


SERIES = 'RBNZ_B2:TEST.GB5'


def rbnz_workbook(*, group='Secondary market government bond closing yields', label='5 year',
                  unit='%pa', series_id='TEST.GB5', value=4.23, number_format='0.00', sheet='Data'):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(['Wholesale interest rates', None, None, None])
    ws.append(['Group', 'Cash rate', group, None])
    ws.append(['Series', 'Official Cash Rate (OCR)', '2 year', label])
    ws.append(['Unit', '%pa', unit, unit])
    ws.append(['Series Id', 'TEST.OCR', 'TEST.GB2', series_id])
    start = date(2026, 12, 7)
    for i in range(4):
        ws.append([datetime.combine(start + timedelta(days=i), datetime.min.time()), 2.75, 3.1, None if i == 1 else round(value + i / 100, 6)])
    for row in ws.iter_rows(min_row=6, min_col=4, max_col=4):
        for cell in row:
            cell.number_format = number_format
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


class RbnzTests(unittest.TestCase):
    def test_unverified_workbook_does_not_activate_official_route(self):
        country = next(c for c in load_config()['countries']['countries'] if c['iso3'] == 'NZL')
        self.assertEqual(country['yield']['adapter'], 'unavailable')
        self.assertEqual(country['yield']['redistribution'], 'pending')

    def test_selects_exact_series_and_keeps_descriptor(self):
        rows, descriptor = parse_rbnz_b2(rbnz_workbook(), SERIES)
        self.assertEqual(rows, [('2026-12-07', 4.23), ('2026-12-09', 4.25), ('2026-12-10', 4.26)])
        self.assertIn('5 year', descriptor)
        self.assertIn('closing', descriptor)

    def test_rejects_missing_series_or_wrong_column_meaning(self):
        with self.assertRaises(DataError):
            parse_rbnz_b2(rbnz_workbook(series_id='OTHER'), SERIES)
        for kwargs in [dict(label='10 year'), dict(group='Inflation indexed bond yields'),
                       dict(group='Swap rates closing'), dict(unit='bps')]:
            with self.subTest(**kwargs), self.assertRaises(DataError):
                parse_rbnz_b2(rbnz_workbook(**kwargs), SERIES)

    def test_rejects_sheet_or_fraction_scale(self):
        with self.assertRaises(DataError):
            parse_rbnz_b2(rbnz_workbook(sheet='Other'), SERIES)
        with self.assertRaises(DataError):
            parse_rbnz_b2(rbnz_workbook(value=0.0423), SERIES)

    def test_series_contract_prefix_required(self):
        with self.assertRaises(DataError):
            parse_rbnz_b2(rbnz_workbook(), 'TEST.GB5')


class RiksbankRateTests(unittest.TestCase):
    def test_spaces_every_swea_attempt_including_retries_and_metadata(self):
        now = [0.0]
        sent = []

        class TimedSession(Session):
            def request(self, *args, **kwargs):
                sent.append(now[0])
                return super().request(*args, **kwargs)

        def sleep(seconds):
            now[0] += seconds

        with TemporaryDirectory() as tmp, patch('sovereign_macro.http.time.monotonic', side_effect=lambda: now[0]), patch('sovereign_macro.http.time.sleep', side_effect=sleep):
            client = HttpClient(tmp, TimedSession([response(200), response(429), response(200)]))
            client.fetch('https://api.riksbank.se/swea/v1/Series')
            client.fetch('https://api.riksbank.se/swea/v1/Observations/test/2026-12-01/2026-12-12')

        self.assertTrue(all(b-a >= 13 for a, b in zip(sent, sent[1:])), sent)


if __name__ == '__main__':
    unittest.main()
