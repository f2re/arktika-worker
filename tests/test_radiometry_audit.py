"""Проверки численного контракта шкал, орбиты и реальных спектральных таблиц."""
import datetime as dt
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from arktika.era5_forward import spectral_passport
from arktika.orbit import BASELINE_TLES, area_center, calibration_geometry, calculate_viewing_geometry
from arktika.processing import (
    CalibrationError, apply_scale, build_product, reanalysis_calibration_profile, validate_calibration,
)
from arktika.product_flow import ProductFlowMixin
from arktika.radiometry import metadata_scale
from server import load_local_config


class ScaleAudit(unittest.TestCase):
    def test_no_implicit_scale_on_first_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder)
            for name in ('calibration.example.json','calibration.arcm1.json'):
                (base/name).write_text('{"mode":"assumed"}',encoding='utf-8')
            self.assertNotIn('calibration',load_local_config(base/'app.json',base))
            (base/'calibration.json').write_text('{"mode":"unknown"}',encoding='utf-8')
            self.assertEqual(load_local_config(base/'app.json',base)['calibration']['mode'],'unknown')

    def test_profile_cannot_be_silently_substituted(self):
        with patch.object(Path,'read_text',return_value='{}'):
            with self.assertRaises(CalibrationError):
                reanalysis_calibration_profile('ARCM1')

    def test_direct_build_platform_guard(self):
        with self.assertRaisesRegex(CalibrationError,'аппарата'):
            build_product({'platform':'ARCM2'},None,{},reanalysis_calibration_profile('ARCM1'))

    def test_dn_limits_legacy_and_current(self):
        cfg=reanalysis_calibration_profile('ARCM1')
        c=cfg['channels']['9']
        c.pop('enforce_valid_dn')
        values=apply_scale([220,278,284,285],9,cfg,c['scale'],c['offset'])
        self.assertEqual(np.isfinite(values).tolist(),[False,True,True,False])
        for bounds in ([1,1],[2,1],[True,2],[0,math.nan],None):
            c['valid_dn']=bounds
            with self.assertRaises(CalibrationError):
                validate_calibration(cfg)

    def test_anchors_and_csv_mask_unobserved_values(self):
        for data in (dict(method='two_anchors',dn1=100,dn2=500,t1=220,t2=300),
                     dict(method='matched_pairs',text='dn,temperature_k\n'+
                          ''.join(f'{x},{200+.2*x}\n' for x in range(100,501,50)))):
            c=ProductFlowMixin().scale_proposal(dict(data,reference='контрольная шкала'))
            cfg={'mode':'custom','channels':{'9':c}}
            self.assertTrue(c['enforce_valid_dn'])
            self.assertTrue(math.isnan(apply_scale(501,9,cfg,c['scale'],c['offset'])))
            self.assertAlmostEqual(apply_scale(300,9,cfg,c['scale'],c['offset']),260.)

    def test_metadata_conflicts_both_directions(self):
        ds=SimpleNamespace(units=['K'],scales=[1],offsets=[0])
        for band in (dict(unit='radiance'),dict(unit='K',scale=-1),dict(scale=.01),dict(unit='K',units='C')):
            with self.assertRaises(ValueError):
                metadata_scale(ds,[band])
        ds.tags=lambda *args: {'units':'K'} if args else {'units':'C'}
        with self.assertRaises(ValueError):
            metadata_scale(ds)
        ds.tags=lambda *args: {'scale_factor':'-1'}
        with self.assertRaises(ValueError):
            metadata_scale(ds)
        ds.tags=lambda *args: {'scale_factor':'.2' if args else '.1'}
        with self.assertRaises(ValueError):
            metadata_scale(ds)

    def test_equivalent_celsius_kelvin_declarations(self):
        ds=SimpleNamespace(units=['°C'],scales=[.1],offsets=[-80])
        report=metadata_scale(ds,[dict(unit='kelvin',scale=.1,offset=193.15)])
        self.assertAlmostEqual(800*report['scale']+report['offset'],273.15)

    def test_electro_l_response_centroids(self):
        # Публикация NWP SAF 26.11.2019, частоты в обратных сантиметрах.
        ref=[2585.009,1593.829,1265.482,1145.716,1035.600,945.399,858.244]
        table=spectral_passport()
        for ch,center in enumerate(ref,4):
            v,r=np.asarray(table['channels'][str(ch)]['samples']).T
            self.assertTrue(np.all(np.diff(v)>0) and np.all(r>=0))
            # Переменный шаг! Интеграл методом трапеций для NumPy 1.26 и 2.x.
            def integral(y):
                return np.dot(np.diff(v),(y[:-1]+y[1:])/2)
            self.assertAlmostEqual(integral(v*r)/integral(r),center,delta=.0005)


class GeometryAudit(unittest.TestCase):
    def test_area_wrap(self):
        self.assertEqual(area_center([80,170,70,-170]),(75.,-180.))
        self.assertEqual(area_center([80,-5,70,45]),(75.,20.))

    @patch('arktika.orbit.fetch_tle',return_value=(BASELINE_TLES[47719],'таблица проекта'))
    def test_noon_rotation_cannot_be_skipped(self,_):
        when=dt.datetime(2026,7,25,12,tzinfo=dt.timezone.utc)
        result=calibration_geometry('ARCM1',when,[76,10,70,20],None)
        self.assertAlmostEqual(result['subpoint']['lon'],-17.67,delta=.01)
        self.assertAlmostEqual(result['zenith_deg'],23.4,delta=.1)
        with self.assertRaisesRegex(ValueError,'14 суток'):
            calibration_geometry('ARCM1',when+dt.timedelta(days=19),[76,10,70,20],None)

    @patch('arktika.orbit.fetch_tle',return_value=(BASELINE_TLES[58584],'другой аппарат'))
    def test_tle_platform_must_match(self,_):
        with self.assertRaisesRegex(ValueError,'TLE'):
            calculate_viewing_geometry('ARCM1',dt.datetime(2026,7,25),70,10)
