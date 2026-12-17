"""Opt-in, scene-bound estimates for the GPTL Arctic-M L2IR product."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import numpy as np
import rasterio

from .download import digest
from .radiometry import metadata_scale

PROFILE = Path(__file__).with_name('l2ir_n20.json')
METHOD = 'gptl_l2ir'
VERSION = 'gptl-l2ir-n20-v1'


def _check_source(scene, key, ds):
    platform = scene['platform']
    stamp = datetime.fromisoformat(scene['time'].replace('Z','+00:00'))
    name = f'A{platform[-1]}_{stamp:%Y%m%d%H%M%S}_ch{int(key):02d}.tif'
    entry = scene['channels'][key]
    if (Path(entry['path']).name!=name or entry['channel']!=int(key) or
            ds.count!=1 or ds.shape!=(5000,10000) or not ds.crs or ds.crs.to_epsg()!=4326
            or ds.dtypes[0]!='uint16' or ds.nodata!=0 or
            not np.allclose(list(ds.transform)[:6],[.036,0,-180,0,-.036,90],rtol=0,atol=1e-9)):
        raise ValueError('Нужен исходный L2IR GPTL этого аппарата, канала и срока на сетке 0,036°.')
    bands = entry.get('raster_bands')
    tags = {str(k).lower() for i in (0,1) for k in ds.tags(i)}
    if (metadata_scale(ds,bands) or ds.units[0] or ds.scales[0]!=1 or ds.offsets[0]!=0 or
            tags.intersection({'unit','units','unittype','scale','offset','scale_factor','add_offset'}) or
            any(set(b).intersection({'unit','units','scale','offset'}) or b.get('nodata',0)!=0
                for b in (bands or []))):
        raise ValueError('Указана иная шкала или маска. Сначала проверьте метаданные.')


def proposal(scene, channels, scope):
    if scope!='scene':
        raise ValueError('Поправки NOAA-20 применяются только к выбранному сроку.')
    if not isinstance(channels,list) or not channels:
        raise ValueError('Выберите каналы L2IR.')
    raw = PROFILE.read_bytes()
    info = json.loads(raw)
    platform = scene['platform']
    if info['id']!=VERSION or platform not in info['platforms']:
        raise ValueError('Неизвестный профиль или аппарат.')
    validation = json.loads(PROFILE.with_name('l2ir_validation.json').read_bytes())[platform]
    outside = not info['start']<=scene['time'][:10]<=info['end']
    corrections = {}
    for ch in channels:
        key = str(ch)
        row = info['platforms'][platform].get(key)
        if not row or not row['enabled'] or key not in scene['channels']:
            raise ValueError(f'Канал {key} недоступен для пересчёта по NOAA-20. Снимите отметку.')
        path = Path(scene['channels'][key]['path'])
        before = path.stat()
        with rasterio.open(path) as ds:
            _check_source(scene,key,ds)
        sha = digest(path)
        after = path.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
            raise ValueError('Канал изменился во время проверки.')
        stats = row['holdout']
        check = validation[key]
        worst = max(stats['worst_scene_rmse_k'],max(v['rmse_k'] for v in check['by_scene'].values()))
        ref = (f"{platform} L2IR • {row['reference']} • {VERSION} • от 60° с. ш. "
               f"RMSE при дополнительной проверке {check['rmse_k']:.2f} K "
               f"({len(check['by_scene'])} сц.), до {worst:.2f} K по отдельным сценам. "
               "Исследовательская оценка по однородным участкам.")
        if outside:
            ref += ' Срок вне периода проверки.'
        corrections[key] = dict(method=METHOD,status='assumed',units='K',reference=ref,
            scale=row['scale'],offset=row['offset'],valid_dn=row['valid_dn'],enforce_valid_dn=True,
            applicability_platform=platform,source_sha256=sha,profile_sha256=hashlib.sha256(raw).hexdigest(),
            valid_time=scene['time'],night_only=row['night_only'],min_latitude=info['min_latitude'],
            outside_dates=outside,rmse_k=check['rmse_k'],check_scenes=len(check['by_scene']),worst_scene_rmse_k=worst)
    return dict(method=METHOD,status='assumed',channels=corrections,outside_dates=outside)


def mask(values, entry, lon, lat):
    from .geo import solar_elevation
    if lon is None or lat is None:
        raise ValueError('Для шкалы NOAA-20 нужны координаты.')
    valid = (np.asarray(lat)>=entry['min_latitude']) & (np.asarray(lat)<=90) & np.isfinite(lon)
    if entry['night_only']:
        valid &= solar_elevation(lon,lat,entry['valid_time'])<=-6
    return np.where(valid,values,np.nan)
