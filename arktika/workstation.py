"""Модульный однопользовательский ГИС-сервис с каталогом и загрузчиком GPTL."""
import csv,datetime as dt,hashlib,io,json,re,threading,zipfile
from pathlib import Path
import numpy as np
import rasterio
from pyproj import Transformer
from affine import Affine
from .service import App,dto
from . import __version__
from .auth import AuthClient
from .products import registry
from .processing import build_product,validate_calibration,calibration,apply_scale
from .geo import grid,map_context,project_points,solar_elevation
from .routes import route_profile
from .download import atomic_json,digest
from .model import UTC,iso,now
ROOT=Path(__file__).resolve().parents[1]
FILE_PATTERN=re.compile(r'^A([12])_(\d{14})_ch(\d{2})\.tif$',re.I)
from .analysis_service import AnalysisMixin
from .interpretation import spectral, profile_diagnostics
from .catalog import catalog_sessions, describe_session
from .archive import register_composite, build_composite
from .product_flow import ProductFlowMixin
from .auto_calibration import AutoCalibrationMixin
from .sources import SourceManagerMixin
from .reanalysis_service import ReanalysisMixin
from .product_styles import ProductStyleStore
from .adapters import AdapterRegistry,WindSpeedAdapter
from .saved_product_integrity import artifact_manifest,product_metadata_path,validate_saved_product
from .derived_product_service import DerivedProductServiceMixin
from .pmc_workspace import PmcWorkspaceMixin
class Workstation(PmcWorkspaceMixin, DerivedProductServiceMixin, ReanalysisMixin, SourceManagerMixin, AutoCalibrationMixin, ProductFlowMixin, AnalysisMixin, App):
 def __init__(self,state_dir,download_dir=None,token='',config=None,client=None):
  self.config=config or {};super().__init__(state_dir,download_dir,token,client or AuthClient(token,self.config.get('oauth')))
  with self.store.lock,self.store.conn:
   self.store.conn.execute('CREATE TABLE IF NOT EXISTS scenes(id TEXT PRIMARY KEY,stamp TEXT,data TEXT)')
  self.product_root=self.store.root/'products';self.product_root.mkdir(exist_ok=True)
  self.derived_product_root=self.store.root/'derived-products';self.derived_product_root.mkdir(exist_ok=True)
  # Registry entries are trusted Python objects registered by application code;
  # HTTP requests can inspect metadata but cannot load or register executable code.
  self.derived_adapters=AdapterRegistry();self.derived_adapters.register(WindSpeedAdapter());self.derived_adapters.load_installed()
  self.product_style_store=ProductStyleStore(self.store.root/'product-styles')
  self.route_root=self.store.root/'routes';self.route_root.mkdir(exist_ok=True)
  self.context_cache={};self.done_jobs={};self.registration_errors={}
  self.cal=self.store.setting('calibration',self.config.get('calibration',{'mode':'unknown'}));validate_calibration(self.cal)
 def state(self):
  self.sync_downloads()
  result=super().state();result.update(view_settings=self.store.setting('view_settings',{}),version=__version__,calibration=self.cal,oauth=dict(client_id=self.client.oauth.get('client_id',''),redirect_uri=self.client.oauth.get('redirect_uri',''),refresh_present=bool(self.client.refresh_token)))
  return result
 def _verified_pmc_wind(self,identity):
  """Read native winds once, attesting the cache on both sides of the read."""
  import xarray as xr
  from .pmc_vorticity import derive_relative_vorticity_850
  meta=self.field(identity)
  if meta.get('source') not in ('era5','carra2','merra2'):
   raise ValueError('Экспериментальная вихревость поддерживает только ERA5, CARRA2 и MERRA-2.')
  # Top-level cache units are display labels; CF units on u/v below are the
  # physical contract. Both spellings mean m/s, never infer from magnitudes.
  if meta.get('difference_of') or meta.get('variable')!='wind' or meta.get('unit') not in ('m s-1','м/с'):
   raise ValueError('Нужно кэшированное поле ветра в м/с.')
  if meta.get('level')!=850 or meta.get('time_kind')!='instantaneous_analysis':
   raise ValueError('Нужно поле анализа ветра ровно на уровне 850 гПа.')
  path=self.field_cache/identity/'field.nc'
  expected=meta.get('sha256')
  before=digest(path)
  if before!=expected:
   raise ValueError('Контрольная сумма поля изменилась. Повторите получение данных.')
  try:
   with xr.open_dataset(path) as ds:
    if ds.attrs.get('difference_of') or ds.attrs.get('source')!=meta.get('source') or ds.attrs.get('variable')!='wind':
     raise ValueError('Метаданные NetCDF не совпадают с карточкой кэшированного поля.')
    if ds.attrs.get('time_kind')!='instantaneous_analysis' or ds.attrs.get('wind_reference') not in ('east_north','geographic_from_direction'):
     raise ValueError('В NetCDF не подтверждены мгновенный анализ и географическая система ветра.')
    if ds.attrs.get('unit') not in ('m s-1','м/с'):
     raise ValueError('В карточке поля или NetCDF не подтверждены единицы м/с.')
    if ds.attrs.get('geolocation_crs')!='EPSG:4326':
     raise ValueError('В кэше не подтверждена географическая система координат EPSG:4326.')
    time=ds.coords.get('time')
    if time is None or time.ndim!=0:
     raise ValueError('В NetCDF отсутствует единственный точный срок UTC.')
    actual_time=np.datetime_as_string(np.asarray(time.values).astype('datetime64[ns]'),unit='s')+'Z'
    if actual_time!=meta.get('time'):
     raise ValueError('Срок UTC в NetCDF не совпадает с карточкой поля.')
    level=ds.coords.get('pressure_level')
    if level is None or level.ndim!=0 or float(level.values)!=850.0 or level.attrs.get('units')!='hPa':
     raise ValueError('В NetCDF не подтверждён единственный уровень 850 гПа.')
    if not all(name in ds.data_vars for name in ('u','v')):
     raise ValueError('В NetCDF отсутствуют обе компоненты географического ветра.')
    latitude=ds.coords.get('latitude');longitude=ds.coords.get('longitude')
    if (ds['u'].ndim!=2 or ds['u'].dims!=ds['v'].dims
        or latitude is None or longitude is None
        or latitude.ndim!=2 or longitude.ndim!=2
        or latitude.dims!=ds['u'].dims or longitude.dims!=ds['u'].dims
        or ds['u'].shape!=ds['v'].shape
        or latitude.shape!=ds['u'].shape or longitude.shape!=ds['u'].shape):
     raise ValueError('Компоненты ветра и координаты должны иметь одну одинаково упорядоченную двумерную сетку.')
    for name,standard,units in (('latitude','latitude','degrees_north'),('longitude','longitude','degrees_east')):
     coordinate=ds.coords.get(name)
     if coordinate is None or coordinate.attrs.get('standard_name')!=standard or coordinate.attrs.get('units')!=units:
      raise ValueError('Координаты широты/долготы не подтверждены метаданными CF.')
    for name,standard in (('u','eastward_wind'),('v','northward_wind')):
     variable=ds[name]
     if variable.attrs.get('units')!='m s-1' or variable.attrs.get('standard_name')!=standard:
      raise ValueError('Единицы или standard_name компонент ветра не подтверждены.')
    u=ds['u'].load().values
    v=ds['v'].load().values
    latitude=ds['latitude'].load().values
    longitude=ds['longitude'].load().values
    wind_reference=ds.attrs['wind_reference']
   after=digest(path)
  except (OSError,ValueError,KeyError):
   raise
  if after!=expected or after!=before:
   raise ValueError('Кэшированное поле изменилось во время чтения; расчёт отменён.')
  result=derive_relative_vorticity_850(
   u,v,latitude,longitude,
   field_metadata={'source':meta['source'],'field_id':identity,'input_sha256':after,
                   'variable':'wind','units':'m s-1','level_hPa':850,
                   'valid_time':meta['time'],'time_kind':'instantaneous_analysis',
                   'wind_reference':wind_reference,
                   # Cache `version` identifies our normalizer, not provider data.
                   'source_version':'unavailable_from_normalized_cache'},
  )
  passport=result['passport']
  passport['source_file_digest_attestation']='verified against cached field.nc digest before and after loading'
  passport['source_normalizer_version']=meta.get('version')
  passport['limitations'].append('Ревизия исходного набора данных не сохранена в кэше; версия нормализатора не выдаётся за ревизию источника.')
  if meta.get('source')=='carra2':
   passport['limitations'].append('CARRA2 использует ERA5 в граничных условиях; сравнение с ERA5 не является независимой проверкой.')
  return result,u,v,latitude,longitude
 def experimental_vorticity_850(self,identity,*,target_grid=None):
  from .pmc_blind_service import _READ
  with _READ:
   result,_,_,latitude,longitude=self._verified_pmc_wind(identity)
  passport=result["passport"]
  if target_grid is not None:
   from .pmc_projection import reproject_vorticity_to_grid
   result=reproject_vorticity_to_grid(result['values'],latitude,longitude,
                                      target_grid=target_grid,source_passport=passport)
  return result
 def experimental_pmc_candidates(self,identity,*,target_grid,satellite_observation_mask=None,
                                 satellite_observation_metadata=None,satellite_coverage_mask=None,
                                 region_bounds=None,observation_id=None,thresholds=None):
  """Run the explicitly experimental single-time detector on a chosen metric grid."""
  from .pmc_detection import detect_candidates, validate_candidate_thresholds
  from .pmc_projection import MAX_DETECTOR_PROJECTION_SCALE_ERROR
  thresholds=validate_candidate_thresholds(thresholds)
  field=self.experimental_vorticity_850(identity,target_grid=target_grid)
  passport=field['passport']
  if passport['projection_scale']['maximum_relative_error']>MAX_DETECTOR_PROJECTION_SCALE_ERROR:
   raise ValueError('Искажение масштаба целевой проекции превышает 5%; сетка непригодна для этого детектора.')
  coverage=passport['input_coverage']
  if coverage['valid_pixels']==0:
   raise ValueError('В целевой сетке нет валидного покрытия исходного поля; кандидаты не рассчитаны.')
  observation=None
  if observation_id is not None:
   if any(value is not None for value in (satellite_observation_mask,satellite_observation_metadata,
                                         satellite_coverage_mask)):
    raise ValueError('Выберите ID сохранённого наблюдения или готовые маски сравнения.')
   observation=self._pmc_observation_for_frame(passport['valid_time'],field['grid'],
                                                observation_id=observation_id)
   if 'unavailable_reason' not in observation:
    satellite_observation_mask=observation['labels']
    satellite_observation_metadata=observation['metadata']
    satellite_coverage_mask=observation['coverage']
  domain_mask=None
  if region_bounds is not None:
   from .reanalysis.catalog import validate_area
   north,west,south,east=validate_area(region_bounds)
   if west>=east:raise ValueError('Регион должен пересекать долготу от запада к востоку без антимеридиана.')
   height,width=field['values'].shape
   affine=Affine(*field['grid']['transform'])
   columns,rows=np.meshgrid(np.arange(width,dtype=float)+.5,np.arange(height,dtype=float)+.5)
   x=affine.a*columns+affine.b*rows+affine.c
   y=affine.d*columns+affine.e*rows+affine.f
   lon,lat=Transformer.from_crs(field['grid']['crs'],'EPSG:4326',always_xy=True).transform(x,y)
   domain_mask=(np.asarray(lat)>=south)&(np.asarray(lat)<=north)&(np.asarray(lon)>=west)&(np.asarray(lon)<=east)
   if not domain_mask.any():raise ValueError('Целевая сетка не содержит ячеек выбранного региона.')
  result=detect_candidates(field['values'],grid=field['grid'],valid_time=passport['valid_time'],
                           source=passport['source'],source_field_metadata=passport,
                           satellite_observation_mask=satellite_observation_mask,
                           satellite_observation_metadata=satellite_observation_metadata,
                           satellite_coverage_mask=satellite_coverage_mask,
                           domain_mask=domain_mask,thresholds=thresholds)
  if observation and 'unavailable_reason' in observation:
   self._record_pmc_unknown_satellite_comparison(result,observation['unavailable_reason'])
  if region_bounds is not None:
   result['domain']={'geographic_bounds_north_west_south_east':list(region_bounds),
                     'mask':'pixel-centre lon/lat within selected rectangle'}
  result['field_passport']=passport
  result['input_coverage']=coverage
  result['projection_scale_tolerance_relative']=MAX_DETECTOR_PROJECTION_SCALE_ERROR
  return result
 def derived_adapter_catalogue(self):
  return {'schema_version':'1.0','adapters':self.derived_adapters.catalogue(),
          'warnings':self.derived_adapters.plugin_warnings}
 def configure(self,data):
  if 'view_settings' in data:
   from .products import PRESETS,PRODUCTS
   view=data['view_settings']
   if not isinstance(view,dict) or set(view)-{'preset','product','channel'}:raise ValueError('Неверные параметры вида.')
   allowed={p['id'] for p in PRODUCTS if p['status'] in ('implemented','experimental') and p['id']!='motion'}
   if view.get('preset') not in PRESETS or view.get('product') not in allowed or not 1<=int(view.get('channel',0))<=10:raise ValueError('Неизвестный продукт, область или канал.')
   self.store.set_setting('view_settings',dict(preset=view['preset'],product=view['product'],channel=int(view['channel'])))
  return super().configure(data)
 def set_calibration(self,value):
  if self.busy:raise ValueError('Дождитесь окончания расчёта перед сменой калибровки.')
  if not isinstance(value,dict):raise ValueError('Ожидается JSON-объект калибровки.')
  validate_calibration(value)
  if value.get('mode') in ('assumed','declared') and value.get('platform') not in ('ARCM1','ARCM2'):
   raise ValueError('Для калибровки задайте аппарат ARCM1 или ARCM2.')
  self.cal=json.loads(json.dumps(value));self.store.set_setting('calibration',self.cal)
  return self.cal
 def register_file(self,path,asset=None):
  path=Path(path).expanduser().resolve();m=FILE_PATTERN.fullmatch(path.name)
  if not m:return register_composite(self,path,asset)
  platform='ARCM'+m[1];stamp=dt.datetime.strptime(m[2],'%Y%m%d%H%M%S').replace(tzinfo=UTC);ch=int(m[3])
  if not 1<=ch<=10:return None
  with rasterio.open(path) as ds:
   if ds.count!=1 or not ds.crs:return None
   entry=dict(path=str(path),filename=path.name,channel=ch,crs=ds.crs.to_string(),size=path.stat().st_size,shape=[ds.height,ds.width],nodata=float(ds.nodata) if ds.nodata is not None and np.isfinite(ds.nodata) else None)
  if asset and asset.get('raster_bands'):entry['raster_bands']=asset['raster_bands']
  identity=platform+'_'+m[2]
  with self.store.lock,self.store.conn:
   old=self.store.conn.execute('SELECT data FROM scenes WHERE id=?',(identity,)).fetchone()
   scene=json.loads(old[0]) if old else dict(id=identity,platform=platform,time=iso(stamp),time_assumed=True,channels={})
   previous=scene['channels'].get(str(ch))
   if previous and previous['path']!=str(path) and previous['crs']=='EPSG:4326' and entry['crs']!='EPSG:4326':return identity
   if previous and previous['path']!=str(path) and previous['crs']==entry['crs']:
    # Different copies are not silently mixed: prefer the already registered path.
    if Path(previous['path']).is_file():return identity
   scene['channels'][str(ch)]=entry
   self.store.conn.execute('INSERT OR REPLACE INTO scenes VALUES(?,?,?)',(identity,scene['time'],json.dumps(scene,ensure_ascii=False)))
   self.store.revision+=1
  return identity
 def scan_local(self,path):
  p=Path(path).expanduser().resolve()
  if not p.is_dir():raise ValueError('Укажите существующую папку GeoTIFF.')
  found=0;seen=0;skipped=[]
  known={str(Path(j['path']).resolve()):self.store.asset(j['asset_id']) for j in self.store.jobs()}
  for f in p.rglob('*'):
   if self.cancel.is_set():break
   seen+=1
   if seen>100000:raise ValueError('Просмотрено 100 000 путей. Выберите более узкую папку.')
   if not f.is_file() or f.suffix.lower() not in ('.tif','.tiff'):continue
   try:
    if self.register_file(f,known.get(str(f.resolve()))):found+=1
    else:skipped.append(f.name)
   except (ValueError,OSError,rasterio.errors.RasterioError):skipped.append(f.name)
  self.log('Импорт GeoTIFF: {} файлов; не зарегистрировано: {}. Файлы не перемещены.'.format(found,len(skipped)))
  return dict(files=found,skipped=skipped)
 def sync_downloads(self):
  for job in self.store.jobs():
   if job['state']!='done':continue
   try:
    path=Path(job['path']);stat=path.stat();asset=self.store.asset(job['asset_id'])
    signature=(str(path),stat.st_size,stat.st_mtime_ns,json.dumps((asset or {}).get('raster_bands'),sort_keys=True))
    if self.done_jobs.get(job['id'])==signature:continue
    if asset and asset.get('category') in ('channel','rgb'):
     try:
      if not self.register_file(path,asset):raise ValueError('Не удалось определить аппарат и срок файла.')
      self.registration_errors.pop(job['id'],None)
     except (ValueError,rasterio.errors.RasterioError):
      self.registration_errors[job['id']]='GeoTIFF не распознан для карты: проверьте цветовые полосы, геопривязку и метаданные срока.'
    self.done_jobs[job['id']]=signature
   except OSError:
    self.done_jobs.pop(job['id'],None)
 def jobs(self):
  rows=super().jobs();scenes={(s['platform'],s['time']):s for s in self.scenes()}
  for row in rows:
   local=scenes.get((row['platform'],row['time']),{})
   composite=next((c for c in local.get('composites',[]) if c.get('asset_id')==row['asset_id']),None)
   row['scene_id']=local.get('id')
   row['composite_id']=composite['id'] if composite else None
   asset=self.store.asset(row['asset_id']) or {}
   row['channel']=asset.get('channel')
   row['can_open']=row['state']=='done' and Path(row['path']).is_file() and bool(composite or (row['category']=='channel' and any(c['channel']==row['channel'] for c in local.get('channels',[]))))
   row['map_error']=self.registration_errors.get(row['id'],'')
  return rows
 def scenes(self,date='',platform=''):
  self.sync_downloads()
  with self.store.lock:rows=[json.loads(r[0]) for r in self.store.conn.execute('SELECT data FROM scenes WHERE stamp LIKE ? ORDER BY stamp, id',(date+'%',))]
  for scene in rows:
   scene['channels']={ch:c for ch,c in scene['channels'].items() if Path(c['path']).is_file()}
   scene['composites']={key:c for key,c in scene.get('composites',{}).items() if Path(c['path']).is_file() and c.get('asset_id') not in self.registration_errors}
  rows=[s for s in rows if s['channels'] or s['composites']]
  return [dict(id=s['id'],platform=s['platform'],time=s['time'],time_assumed=s.get('time_assumed',True),composites=[{k:v for k,v in c.items() if k!='path'} for c in sorted(s['composites'].values(),key=lambda c:(c['crs']!='EPSG:4326',c['size'],c['id']))],channels=[{k:v for k,v in c.items() if k!='path'} for c in sorted(s['channels'].values(),key=lambda x:x['channel'])]) for s in rows if not platform or s['platform']==platform]
 def scene(self,identity):
  with self.store.lock:r=self.store.conn.execute('SELECT data FROM scenes WHERE id=?',(identity,)).fetchone()
  if not r:raise ValueError('Сначала скачайте или импортируйте этот сеанс.')
  return json.loads(r[0])
 def calendar(self,month,filters):
  result=super().calendar(month,filters);scenes=self.scenes(month,filters['platform']);counts={}
  for s in scenes:counts[s['time'][:10]]=counts.get(s['time'][:10],0)+1
  for day in result['days']:day['local_scenes']=counts.get(day['date'],0)
  return result
 def sessions(self,day,filters,offset=0,limit=24):
  return catalog_sessions(self,day,filters,offset,limit)
 def session(self,platform,stamp):
  result=super().session(platform,stamp);records=[r for r in self.store.records(stamp,platform) if r['time']==stamp]
  # Queue completion must not be newer than the local-scene snapshot: a file
  # finishing in between otherwise looks done but falsely unregistered.
  jobs={j['id']:j for j in self.store.jobs()}
  local=next((s for s in self.scenes(stamp,platform) if s['time']==stamp),None)
  result.update(describe_session(result['assets'],local,jobs))
  result['local_files']=(local or {}).get('channels',[])
  result['local_composites']=(local or {}).get('composites',[])
  for asset in result['assets']:
   job=jobs.get(asset['id'])
   if asset['id'] in self.registration_errors:asset['map_error']=self.registration_errors[asset['id']]
   asset['composite_id']=next((c['id'] for c in result['local_composites'] if c.get('asset_id')==asset['id']),None)
   if job:asset['job_state']='missing' if job['state']=='done' and not Path(job['path']).is_file() else job['state']
  result['records']=[{k:r.get(k) for k in ('id','time','time_original','time_assumed','bbox','geometry','level','gsd')} for r in records]
  return result
 def prepare(self,data):
  scene=self.scene(data['scene']);request={k:data[k] for k in ('product','channel','preset','width','display_min','display_max','composite') if k in data};cal=self.radiometry_config(scene)[0]
  def work():
   result=build_composite(scene,self.product_root,request,self.cancel,self.log) if request.get('product')=='archive_rgb' else build_product(scene,self.product_root,request,cal,self.cancel,self.log);self.log('Продукт готов: '+result['title']);return result
  self.start('Создание продукта',work)
 def products(self):
  rows=[]
  for p in self.product_root.glob('*/product.json'):
   if not re.fullmatch(r'[0-9a-f]{24}',p.parent.name):continue
   try:
    item=json.loads(product_metadata_path(self.product_root,p.parent.name).read_text(encoding='utf-8'))
    validate_saved_product(p.parent,item)
    rows.append(item)
   except (ValueError,OSError,TypeError):continue
  return sorted(rows,key=lambda x:(x['time'],x['id']),reverse=True)
 def product(self,identity):
  if not re.fullmatch(r'[0-9a-f]{24}',identity):raise ValueError('Неверный идентификатор продукта.')
  try:
   p=product_metadata_path(self.product_root,identity)
   item=json.loads(p.read_text(encoding='utf-8'))
   validate_saved_product(p.parent,item)
   return item
  except (ValueError,TypeError,OSError) as exc:
   raise ValueError('Паспорт сохранённого продукта повреждён или несовместим.') from exc
 def artifact(self,identity,name):
  p=self.product(identity)
  if name not in p['files']:raise ValueError('Этот файл не относится к продукту.')
  return self.product_root/identity/name
 def export(self,identity):
  p=self.product(identity);out=io.BytesIO()
  with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
   for name in p['files']:z.write(self.artifact(identity,name),name)
  return out.getvalue()
 def product_style(self,data):
  """Return or apply a display profile without changing the scientific raster."""
  import os
  import shutil
  import tempfile
  from PIL import Image
  from .processing import write_report
  from .product_styles import default_profile, validate_profile
  identity=data.get('id')
  meta=self.product(identity)
  if 'style' not in data:return {'style':self.product_style_store.get(meta)}
  style=validate_profile(meta,data['style'])
  source=self.artifact(identity,'values.tif')
  with rasterio.open(source) as src:
   values=src.read(1,masked=True).filled(np.nan).astype('float32')
   raster_profile=src.profile.copy();tags=src.tags()
  valid=np.isfinite(values)
  scaled=np.where(valid,np.clip((values-style['minimum'])/(style['maximum']-style['minimum']),0,1),0)
  stops=np.asarray(style['palette'],dtype='float32')
  positions=np.linspace(0,1,len(stops))
  rgb=np.stack([np.interp(scaled,positions,stops[:,channel]) for channel in range(3)],axis=-1).round().astype('uint8')
  rgba=np.dstack((rgb,np.where(valid,255,0).astype('uint8')))
  folder=self.product_root/identity
  if 'display_style_default' not in meta:
   original=default_profile(meta)
   meta['display_style_default']={k:original[k] for k in ('palette_id','palette','minimum','maximum','scale_mode')}
  legend=meta['legend'];legend.update(display_min=style['minimum'],display_max=style['maximum'],palette=style['palette'])
  meta['display_style']={k:style[k] for k in ('schema_version','product_id','algorithm_version','palette_id','minimum','maximum','scale_mode')}
  if 'style.json' not in meta['files']:meta['files'].append('style.json')
  raster_profile.update(count=4,dtype='uint8',nodata=None)
  with tempfile.TemporaryDirectory(prefix='.product-style-',dir=folder) as temporary:
   stage=Path(temporary);backup=stage/'backup';backup.mkdir()
   staged=stage/'display.tif'
   with rasterio.open(staged,'w',**raster_profile) as dst:
    dst.write(rgba.transpose(2,0,1));dst.colorinterp=(rasterio.enums.ColorInterp.red,rasterio.enums.ColorInterp.green,rasterio.enums.ColorInterp.blue,rasterio.enums.ColorInterp.alpha);dst.update_tags(**tags,style_schema=style['schema_version'])
   Image.fromarray(rgba).save(stage/'map.png')
   (stage/'style.json').write_text(json.dumps(style,ensure_ascii=False,allow_nan=False,indent=2),encoding='utf-8')
   atomic_json(stage/'legend.json',legend)
   g=self.product_grid(meta);write_report(stage,meta,g)
   # Preserve attestations for untouched large rasters; replace hashes only
   # for files rebuilt in this style transaction.
   meta['artifacts'].update(artifact_manifest(
    stage,('display.tif','map.png','style.json','legend.json','report.html')))
   atomic_json(stage/'product.json',meta)
   names=('display.tif','map.png','style.json','legend.json','report.html','product.json')
   replaced=[]
   for name in names:
    target=folder/name
    if target.exists():shutil.copy2(target,backup/name)
   try:
    for name in names:
     os.replace(stage/name,folder/name);replaced.append(name)
    self.product_style_store.save(meta,style)
   except Exception:
    for name in reversed(replaced):
     target=folder/name;saved=backup/name
     if saved.exists():os.replace(saved,target)
     elif target.exists():target.unlink()
    raise
  return {'style':style,'product':meta}
 def product_grid(self,p):
  return dict(p['grid'],transform=Affine(*p['transform']))
 def context(self,preset='arctic',width=1000,product=None):
  g=self.product_grid(self.product(product)) if product else grid(preset,width)
  coast=ROOT/'static/land.geojson';stat=coast.stat()
  key=(g['crs'],tuple(g['bounds']),g['width'],g['height'],stat.st_mtime_ns,stat.st_size)
  if key not in self.context_cache:
   if len(self.context_cache)>=8:self.context_cache.pop(next(iter(self.context_cache)))
   self.context_cache[key]=map_context(g,coast)
  return dict(grid={k:v for k,v in g.items() if k!='transform'},**self.context_cache[key])
 def coordinates(self,data):
  g=self.product_grid(self.product(data['product'])) if data.get('product') else grid(data.get('preset','arctic'),data.get('width',1000));x=float(data['x']);y=float(data['y'])
  if not np.isfinite(x+y) or not 0<=x<g['width'] or not 0<=y<g['height']:raise ValueError('Точка вне карты.')
  lon,lat=Transformer.from_crs(g['crs'],4326,always_xy=True).transform(*(g['transform']*(x,y)))
  if not np.isfinite(lon+lat) or not -180<=lon<=180 or not -90<=lat<=90:raise ValueError('Обратная проекция не определена в этой точке.')
  return dict(lon=lon,lat=lat)
 def frozen_scene(self,product):
  if product.get('display_only'):raise ValueError('Готовая RGB-композиция содержит цвета, а не исходные каналы. Для численного анализа откройте поканальный GeoTIFF.')
  scene=self.scene(product['scene_id'])
  for item in product['inputs']:
   entry=scene['channels'].get(str(item['channel']))
   if not entry or digest(entry['path'])!=item['sha256']:raise ValueError('Исходники изменились после построения продукта. Пересоздайте продукт перед анализом точки или маршрута.')
  return scene
 def pixel(self,data):
  p=self.product(data['product']);g=self.product_grid(p);xy=self.coordinates(dict(x=data['x'],y=data['y'],product=p['id']))
  scene=self.frozen_scene(p);values=[]
  for ch,entry in sorted(scene['channels'].items(),key=lambda x:int(x[0])):
   with rasterio.open(entry['path']) as ds:
    x,y=Transformer.from_crs(4326,ds.crs,always_xy=True).transform(xy['lon'],xy['lat']);inside=ds.bounds.left<=x<ds.bounds.right and ds.bounds.bottom<y<=ds.bounds.top
    val=next(ds.sample([(x,y)],indexes=1,masked=True))[0];ok=inside and not np.ma.is_masked(val) and np.isfinite(float(val))
    try:s,o,u,status,ref=calibration(ds,int(ch),p['calibration_config'])
    except ValueError:s,o,u,status,ref=1,0,'DN','unknown','Нет калибровки этого канала'
    calibrated=apply_scale(float(val),int(ch),p['calibration_config'],s,o,xy['lon'],xy['lat']) if ok else float('nan')
    row=dict(channel=int(ch),value=calibrated if np.isfinite(calibrated) else None,unit=u,calibration=status)
    correction=p['calibration_config'].get('channels',{}).get(str(ch),{})
    if correction.get('method')=='gptl_l2ir':
     row.update(raw_dn=float(val) if ok else None,offset_k=o,scale_method='gptl_l2ir')
    values.append(row)
  ix=min(g['width']-1,int(float(data['x'])));iy=min(g['height']-1,int(float(data['y'])))
  with rasterio.open(self.artifact(p['id'],'quality.tif')) as ds:quality=int(ds.read(1,window=((iy,iy+1),(ix,ix+1)))[0,0])
  with rasterio.open(self.artifact(p['id'],'display.tif')) as ds:display_rgba=ds.read(window=((iy,iy+1),(ix,ix+1)))[:,0,0].tolist()
  value=None
  if 'values.tif' in p['files']:
   with rasterio.open(self.artifact(p['id'],'values.tif')) as ds:v=float(ds.read(1,window=((iy,iy+1),(ix,ix+1)))[0,0]);value=v if np.isfinite(v) else None
  geom=None
  try:
   from .orbit import calculate_viewing_geometry
   import datetime as dt
   when_dt=dt.datetime.fromisoformat(p['time'].replace('Z','+00:00'))
   geom=calculate_viewing_geometry(scene.get('platform','ARCM1'),when_dt,xy['lat'],xy['lon'],self.store.root/'orbit')
  except Exception:
   pass
  return dict(**xy,channels=values,display_rgba=display_rgba,quality_flags=quality,product_value=value,product_unit=p['legend']['units'],sun_elevation=float(solar_elevation(xy['lon'],xy['lat'],p['time'])),time=p['time'],viewing_geometry=geom,note='Каналы: исходные пиксели. Продукт: итоговая сетка карты; значения могут отличаться из-за перепроецирования.')
 def route(self,data):
  p=self.product(data['product']);scene=self.frozen_scene(p)
  inputs_before=self.sample_provenance(scene)
  result=route_profile(scene,data['points'],p['calibration_config'],data.get('step_km',25),data.get('speed_kmh',300),data.get('departure',''))
  profile=self.get_profile(data['profile_id']) if data.get('profile_id') else None
  for row in result['samples']:
   pixel=dict(lon=row['lon'],lat=row['lat'],time=row['observation_time'],
      sun_elevation=float(solar_elevation(row['lon'],row['lat'],row['observation_time'])),
      channels=[dict(channel=int(ch),value=v,unit=result['units'][ch]['unit'],calibration=result['units'][ch]['calibration']) for ch,v in row['channels'].items()])
   spectral_result=spectral(pixel)
   row['phase']=spectral_result['phase'];row['phase_label']=spectral_result['phase_label']
   row['metrics']={m['id']:m['value'] for m in spectral_result['metrics']}
   if profile:
    profile_pixel=dict(pixel,time=row['eta'] or row['observation_time'])
    diag=profile_diagnostics(profile,profile_pixel,spectral_result,data.get('altitude_m'))
    row['profile_result']=diag
  for feature,row in zip(result['geojson']['features'],result['samples']):
   feature['properties'].update({k:row[k] for k in ('phase','phase_label','metrics','profile_result') if k in row})
  result['profile_id']=profile['id'] if profile else None
  result['inputs_all']=self.sample_provenance(scene)
  if result['inputs_all']!=inputs_before:raise ValueError('Исходники изменились во время расчёта маршрута. Повторите расчёт.')
  from .interpretation import VERSION,THRESHOLDS
  result['method_version']=VERSION;result['thresholds']=dict(THRESHOLDS)
  result['profile_snapshot']=profile
  result['request']=dict(data)
  g=self.product_grid(p);result['map_points']=project_points(g,[(r['lon'],r['lat']) for r in result['samples']])
  identity=hashlib.sha256(json.dumps(dict(request=data,inputs=inputs_before,profile=profile,method=result['method_version']),sort_keys=True,allow_nan=False).encode()).hexdigest()[:24];result['id']=identity;result['product_id']=p['id'];result['inputs']=p['inputs'];result['calibration']=p['calibration_status'];atomic_json(self.route_root/(identity+'.json'),result)
  return result
 def route_export(self,identity,kind):
  if not re.fullmatch(r'[0-9a-f]{24}',identity):raise ValueError('Неверный идентификатор маршрута.')
  data=json.loads((self.route_root/(identity+'.json')).read_text(encoding='utf-8'))
  if kind=='geojson':return json.dumps(data['geojson'],ensure_ascii=False,allow_nan=False).encode('utf-8')
  if kind=='json':return json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False).encode('utf-8')
  if kind!='csv':raise ValueError('Формат: csv, geojson, json.')
  out=io.StringIO();channels=sorted(data['units'],key=int);w=csv.writer(out)
  w.writerow(['lon','lat','distance_km','eta_utc','observation_utc','age_minutes','status']+['ch'+ch+'_'+data['units'][ch]['unit'] for ch in channels]+['phase_hypothesis','d97_K','d109_K','profile_temperature_C','profile_liquid_water_g_m3','profile_layer_status'])
  for r in data['samples']:w.writerow([r['lon'],r['lat'],r['distance_km'],r['eta'],r['observation_time'],r['observation_age_minutes'],r['status']]+[r['channels'].get(ch) for ch in channels]+[r.get('phase'),r.get('metrics',{}).get('d97'),r.get('metrics',{}).get('d109'),r.get('profile_result',{}).get('layer',{}).get('temperature_c'),r.get('profile_result',{}).get('layer',{}).get('liquid_water_g_m3'),r.get('profile_result',{}).get('layer',{}).get('status')])
  return out.getvalue().encode('utf-8-sig')
 def motion(self,data):
  from .motion import analyse
  first=self.scene(data['first']);second=self.scene(data['second']);cal=self.radiometry_config(first)[0];cal_second=self.radiometry_config(second)[0]
  def work():
   result=analyse(first,second,cal,data.get('preset','arctic'),int(data.get('channel',9)),self.cancel,cal_second=cal_second);atomic_json(self.store.root/'motion.json',result);self.log('Слежение завершено. Кандидаты вращения не являются подтверждёнными ПМЦ.');return result
  self.start('Слежение по двум срокам',work)
