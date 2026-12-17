"""Regression checks for the opt-in inter-satellite L2IR scale."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import rasterio
from rasterio.transform import from_origin
from arktika import l2ir
from arktika.processing import apply_scale, build_product
from arktika.workstation import Workstation


class IntercalibrationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.app = Workstation(self.root/'state', self.root/'downloads')
        self.addCleanup(self.app.close)

    def register(self, ch=9, platform=1, unit=None, date='20261214060000'):
        path = self.root / f'A{platform}_{date}_ch{ch:02d}.tif'
        with rasterio.open(path,'w',driver='GTiff',width=10000,height=5000,count=1,
                           dtype='uint16',crs='EPSG:4326',nodata=0,SPARSE_OK='YES',
                           tiled=True,transform=from_origin(-180,90,.036,.036)) as ds:
            ds.write(np.full((128,128),250,dtype=np.uint16),1,window=((300,428),(5200,5328)))
            if unit:
                ds.set_band_unit(1,unit)
        return self.app.register_file(path)

    def data(self,sid,channels):
        return dict(scene=sid,channels=channels,method='gptl_l2ir',scope='scene',acknowledged=True)

    def test_scene_only_acknowledgement_and_atomic_apply(self):
        sid = self.register()
        self.register(6)
        d = self.data(sid,[9])
        for bad in (dict(d,scope='platform'),dict(d,acknowledged=False),dict(d,channels=[9,6])):
            with self.assertRaises(ValueError):
                self.app.save_scale(bad)
        self.assertFalse(self.app.store.setting('scale_profiles',{}))
        scene = self.app.scene(sid)
        self.assertFalse(self.app.radiometry_config(scene)[0]['channels'])
        self.app.save_scale(d)
        config,issues = self.app.radiometry_config(scene)
        self.assertFalse(issues)
        self.assertEqual(config['channels']['9']['offset'],.681)
        product = build_product(scene,self.app.product_root,
                                dict(product='channel',channel=9,width=256,preset='arctic'),config)
        self.assertEqual(product['calibration_status'],'assumed')
        with rasterio.open(self.app.artifact(product['id'],'values.tif')) as f:
            self.assertAlmostEqual(float(np.nanmean(f.read(1))),250.681,places=3)
        with open(scene['channels']['9']['path'],'ab') as f:
            f.write(b'changed')
        self.assertIn('9',self.app.radiometry_config(scene)[0]['blocked'])

    def test_refuse_other_units_and_other_platform(self):
        sid = self.register(unit='K')
        with self.assertRaises(ValueError):
            self.app.save_scale(self.data(sid,[9]))
        sid = self.register(platform=2)
        scene = self.app.scene(sid)
        self.assertEqual(l2ir.proposal(scene,[9],'scene')['channels']['9']['offset'],1.621)
        with self.assertRaises(ValueError):
            l2ir.proposal(dict(scene,platform='ARCM1'),[9],'scene')

    def test_night_latitude_dn_and_unverified_date(self):
        sid = self.register(ch=4,date='20260321120000')
        scale = self.app.scale_proposal(self.data(sid,[4]))
        self.assertTrue(scale['outside_dates'])
        entry = scale['channels']['4']
        cal = dict(mode='custom',channels={'4':entry})
        values = apply_scale([240,260,239,261,251,251],4,cal,1,entry['offset'],
                             np.array([180,180,180,180,0,180]),np.array([60,70,70,70,70,59]))
        np.testing.assert_allclose(values,[242.978,262.978,np.nan,np.nan,np.nan,np.nan])
        self.assertTrue(np.isnan(apply_scale(250,4,cal,1,entry['offset'],0.,70.)))
        with self.assertRaises(ValueError):
            apply_scale(250,4,cal,1,entry['offset'])

    def test_partitions_and_public_report(self):
        profile = json.loads(l2ir.PROFILE.read_text(encoding='utf-8'))
        scripts = l2ir.PROFILE.parents[1]/'scripts'
        training, check = (json.loads((scripts/name).read_text(encoding='utf-8'))
                           for name in ('l2ir_sources.json','l2ir_check.json'))
        self.assertEqual((len(training),len(check)),(42,8))
        self.assertFalse({r['utc'][:10] for r in training}&{r['utc'][:10] for r in check})
        for p in ('ARCM1','ARCM2'):
            rows = profile['platforms'][p]
            self.assertFalse(rows['6']['enabled'])
            for ch,row in rows.items():
                self.assertTrue(all(s<profile['split'] for s in row['fit_medians']))
                self.assertTrue(all(s>=profile['split'] for s in row['by_scene']))
                self.assertAlmostEqual(row['offset'],float(np.median(list(row['fit_medians'].values()))),delta=.001)
                self.assertEqual(row['holdout']['n'],sum(v['n'] for v in row['by_scene'].values()))
