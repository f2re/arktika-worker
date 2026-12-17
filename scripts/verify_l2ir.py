"""Cross-sensor L2IR comparison. Values are averages of collocated samples."""
import numpy as np
import rasterio
import h5py
from pathlib import Path
from contextlib import contextmanager
import json

@contextmanager
def group(path):
    with h5py.File(path) as f:
        (g,) = f['All_Data'].values()
        yield g


def sample_grid(path, lat, lon):
    with rasterio.open(path) as ds:
        if (ds.crs.to_epsg()!=4326 or ds.nodata!=0 or ds.shape!=(5000,10000)
                or ds.count!=1 or ds.dtypes[0]!='uint16'
                or not np.allclose(list(ds.transform)[:6],[.036,0,-180,0,-.036,90])):
            raise ValueError('Unexpected L2IR geometry')
        x = np.floor((lon.astype(float)+180)/.036).astype(int).clip(0,9999)
        y = np.floor((90-lat.astype(float))/.036).astype(int).clip(0,4999)
        return ds.read(1)[y,x].astype(float)


def boxes(a):
    n = 24
    return a.reshape(a.shape[0]//n,n,a.shape[1]//n,n).transpose(0,2,1,3).reshape(-1,n*n)


def viirs(data, ch):
    # Central 1920 samples of the swath only. Same samples for both satellite means.
    window = np.s_[:,640:2560]
    with group(data['viirs']['geo']) as g:
        lat,lon,view,sun = (g[k][window] for k in
                      ('Latitude','Longitude','SatelliteZenithAngle','SolarZenithAngle'))
        valid = (g['QF2_VIIRSSDRGEO'][window]==0)
    with group(data['viirs'][ch]) as g:
        dn = g['BrightnessTemperature'][window]
        a,b = g['BrightnessTemperatureFactors'][:]
        bt = dn.astype(float)*a+b
        valid &= (g['QF1_VIIRSMBANDSDR'][window]==0) & (dn<65528)
    valid &= (lat>=60)&(lat<=90)&(abs(lon)<=180)&(view>=0)&(view<=45)
    if ch=='4':
        valid &= (sun>=96)&(sun<=180)
    arc = sample_grid(data['arktika'][ch],lat,lon)
    valid &= (arc>=150)&(arc<=340)&(bt>=150)&(bt<=340)
    good = boxes(valid).all(axis=1)
    x,y = boxes(arc)[good], boxes(bt)[good]
    homogeneous = (x.std(1)<=1.5)&(y.std(1)<=1.5)
    return np.column_stack((x.mean(1),y.mean(1),boxes(lat)[good].mean(1),boxes(view)[good].mean(1)))[homogeneous]

def cris(data,ch):
    # Diagnostic only. FSR includes two guard samples at each end.
    middle = ch in ('5','6')
    band = 'MW' if middle else 'LW'
    with group(data['cris']['geo']) as g:
        lat,lon,view = (g[k][:].astype(float) for k in
                       ('Latitude','Longitude','SatelliteZenithAngle'))
    with group(data['cris']['sdr']) as g:
        r = g['ES_Real'+band][:,...,2:-2].astype(float)
        valid = ((g['QF3_CRISSDR'][:]==0).all(axis=-1) &
                 (g['QF2_CRISSDR'][:]==0).all(axis=-1)[:,None,:] &
                 (g['QF1_SCAN_CRISSDR'][:]==0)[:,None,None])
    wn = np.arange(1210,1750.01,.625) if middle else np.arange(650,1095.01,.625)
    srf = json.loads(SRF.read_text(encoding='utf-8'))['channels'][ch]['samples']
    w = np.interp(wn,*np.array(srf).T,left=0,right=0)
    w[[0,-1]]*=.5
    w /= w.sum()
    temp = np.arange(140.,361.,.05)
    response = (1.191042972e-5*wn**3 / np.expm1(1.438776877*wn/temp[:,None])) @ w
    bt = np.interp(r@w,response,temp,left=np.nan,right=np.nan)
    valid &= (lat>=60)&(lat<=90)&(abs(lon)<=180)&(view>=0)&(view<=45)
    valid &= np.isfinite(bt)&np.all((r>-1)&(r<500),axis=-1)
    # Sample the immediate footprint on a ~4 km grid.
    y,x=np.mgrid[-2:3,-2:3]
    disk=x*x+y*y<=4
    yy=lat[...,None]+y[disk]*4/111.2
    xx=lon[...,None]+x[disk]*4/(111.2*np.maximum(.01,np.cos(np.deg2rad(lat[...,None]))))
    arc = sample_grid(data['arktika'][ch],yy,(xx+180)%360-180)
    valid &= (arc.min(-1)>=150)&(arc.max(-1)<=340)&(arc.std(-1)<=1.5)&(yy.max(-1)<90)
    valid &= (bt.std(-1)<=2.0)[...,None] & valid.all(-1)[...,None]
    return np.column_stack((arc.mean(-1)[valid],bt[valid],lat[valid],view[valid]))
ROOT = Path(__file__).resolve().parents[1]
SRF = ROOT / 'arktika/electrol2_srf.json'
SOURCES = ROOT / 'scripts/l2ir_sources.json'
REFERENCES = {'4':'VIIRS M12 (ночь)', '7':'VIIRS M14', '9':'VIIRS M15', '10':'VIIRS M16',
              '5':'CrIS MW × МСУ-ГС №2', '6':'CrIS MW × МСУ-ГС №2', '8':'CrIS LW × МСУ-ГС №2'}


def source_url(record, sensor, channel, name):
    date,time = record['utc'][:10], record['utc'][11:16].replace(':','')
    day = date.replace('-','/')
    if sensor=='arktika':
        scene = f"ETRIS.{record['platform']}.MSU-GS-A._._._.{date}T{time}.L2IR._.NTSOMZ_MSK"
        return f'https://s3.gptl.ru/stac-web-free/Arctic-M/MSU-GS-A/L2IR/{day}/{scene}/{name}'
    if sensor=='cris':
        prefix = 'CrIS-SDR-GEO' if channel=='geo' else 'CrIS-FS-SDR'
    else:
        prefix = 'VIIRS-MOD-GEO-TC' if channel=='geo' else 'VIIRS-'+REFERENCES[channel].split()[1]+'-SDR'
    return f'https://noaa-nesdis-n20-pds.s3.amazonaws.com/{prefix}/{day}/{name}'


def inputs(record, folder, download):
    import hashlib
    import requests
    import tempfile
    result = {}
    for sensor in ('arktika','viirs','cris'):
        if sensor not in record:
            continue
        paths = result[sensor] = {}
        for channel,(name,expected) in record[sensor].items():
            if Path(name).name != name:
                raise ValueError(name)
            p = folder / name
            if not p.exists() and download:
                url = source_url(record,sensor,channel,name)
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    target = Path(tmp)/name
                    with requests.get(url,stream=True,timeout=90) as response, target.open('wb') as stream:
                        response.raise_for_status()
                        for block in response.iter_content(1024**2):
                            stream.write(block)
                            if stream.tell()>64*1024**2:
                                raise ValueError(name)
                    if hashlib.sha256(target.read_bytes()).hexdigest()!=expected:
                        raise ValueError('SHA-256 '+name)
                    target.replace(p)
            if hashlib.sha256(p.read_bytes()).hexdigest()!=expected:
                raise ValueError('SHA-256 '+name)
            paths[channel]=p
    return result


def score(data, offset):
    errors = np.concatenate([v[:,0]-v[:,1] for v in data])
    return dict(n=len(errors),bias_k=float(np.mean(errors+offset)),
                rmse_k=float(np.sqrt(np.mean((errors+offset)**2))),
                raw_rmse_k=float(np.sqrt(np.mean(errors**2))),
                p95_abs_k=float(np.percentile(abs(errors+offset),95)))


def estimate(frames, ch):
    # One vote per scene. Use data from before November only for estimating parameters.
    fit = {s:a for s,a in frames.items() if s<'2026-11' and len(a)>=30}
    test = {s:a for s,a in frames.items() if s>='2026-11' and len(a)>=30}
    offsets=[np.median(a[:,1]-a[:,0]) for a in fit.values()]
    b = round(float(np.median(offsets)),3)
    x = np.concatenate(list(fit.values()))[:,0]
    lo,hi = int(np.ceil(np.percentile(x,.5))), int(np.floor(np.percentile(x,99.5)))
    supported = {s:a[(a[:,0]>=lo)&(a[:,0]<=hi)] for s,a in test.items()}
    supported = {s:a for s,a in supported.items() if len(a)>=30}
    result = score(list(supported.values()),b)
    by_scene = {s:score([a],b) for s,a in supported.items()}
    result.update(scenes=len(by_scene),days=len({s[:10] for s in by_scene}),
                  worst_scene_rmse_k=max(r['rmse_k'] for r in by_scene.values()),
                  before_range_filter=sum(map(len,test.values())))
    # Technical screening for opt-in exploratory use only.
    ok = (ch!='6' and len(fit)>=3 and len(supported)>=3 and result['days']>=3
          and result['rmse_k']<=2 and result['rmse_k']<=result['raw_rmse_k']+.10)
    return dict(reference=REFERENCES[ch],scale=1.0,offset=b,valid_dn=[lo,hi],
                fit_scenes=len(fit),fit_n=len(x),holdout=result,enabled=ok,
                night_only=ch=='4',fit_medians=dict(zip(fit,offsets)),by_scene=by_scene)


def rounded(value):
    if isinstance(value,dict):
        return {k:rounded(v) for k,v in value.items()}
    return round(float(value),3) if isinstance(value,float) else value


def derive(series):
    return rounded({'id':'gptl-l2ir-n20-v1','start':'2026-09-23','end':'2026-12-14',
                    'split':'2026-11-01','min_latitude':60,
                    'platforms':{p:{ch:estimate(series[p,ch],ch) for ch in sorted(REFERENCES,key=int)}
                                 for p in ('ARCM1','ARCM2')}})


def check_frozen(series, coefficients):
    """Additional dates selected after freezing all parameters."""
    results = {}
    for (platform,ch),frames in series.items():
        row = coefficients['platforms'][platform][ch]
        lo,hi = row['valid_dn']
        kept = {s:a[(a[:,0]>=lo)&(a[:,0]<=hi)] for s,a in frames.items()}
        included = {s:a for s,a in kept.items() if len(a)>=30}
        if not included:
            raise ValueError('No data for '+platform+' '+ch)
        result = score(list(included.values()),row['offset'])
        result['by_scene'] = {s:score([a],row['offset']) for s,a in included.items()}
        result['before_range_filter'] = sum(map(len,frames.values()))
        results.setdefault(platform,{})[ch]=result
    return rounded(results)


if __name__=='__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    parser.add_argument('--download',action='store_true',help='Download missing public observations (~4.2 GB main or ~0.82 GB check)')
    parser.add_argument('--check-frozen',action='store_true',help='Evaluate bundled parameters on eight additional scenes')
    args = parser.parse_args()
    args.folder.mkdir(exist_ok=True,parents=True)
    observations = {}
    source_file = SOURCES.with_name('l2ir_check.json') if args.check_frozen else SOURCES
    for row in json.loads(source_file.read_text(encoding='utf-8')):
        data = inputs(row,args.folder,args.download)
        print(row['platform'],row['utc'],flush=True)
        for ch in data['arktika']:
            samples = viirs(data,ch) if ch in data['viirs'] else cris(data,ch)
            observations.setdefault((row['platform'],ch),{})[row['utc']] = samples
    if args.check_frozen:
        profile = json.loads((ROOT/'arktika/l2ir_n20.json').read_text(encoding='utf-8'))
        res = check_frozen(observations, profile)
        output = args.folder/'l2ir_validation.json'
    else:
        res = derive(observations)
        output = args.folder/'l2ir_result.json'
    output.write_text(json.dumps(res,ensure_ascii=False,allow_nan=False,indent=2)+'\n',encoding='utf-8')
    print(output)
