"""Расчёт параметров орбиты и геометрии наблюдения аппаратов Арктика-М (SGP4/TLE)."""
from __future__ import annotations
import json
import math
from datetime import datetime, timezone
import os
from pathlib import Path
import urllib.request
import urllib.error
from sgp4.api import Satrec, jday
from sgp4.io import verify_checksum
from sgp4.propagation import gstime
from pyproj import Transformer

# Консервативный предел автоматической подстановки, не оценка точности орбиты.
MAX_CALIBRATION_TLE_AGE_DAYS = 14
ECEF_TO_GEODETIC = Transformer.from_crs(4978, 4979, always_xy=True)

NORAD_CATALOG = {
    'ARCM1': {'norad_id': 47719, 'name': 'ARKTIKA-M 1', 'cospar': '2021-016A'},
    'ARCM2': {'norad_id': 58584, 'name': 'ARKTIKA-M 2', 'cospar': '2023-198A'},
}

# Опорные TLE на случай отсутствия связи или недоступности открытых каталогов
BASELINE_TLES = {
    47719: (
        '1 47719U 21016A   26206.87236863 -.00000386  00000-0  00000-0 0  9995',
        '2 47719  63.2598  51.9767 7301002 270.1217  14.4714  2.00607275 39564'
    ),
    58584: (
        '1 58584U 23198A   26230.07438780 .00000056  00000-0  00000-0 0  9994',
        '2 58584  63.2129 147.3319 6901614 267.6403  18.7125  2.0059334319562'
    )
}


def parse_tle_text(text: str) -> tuple[str, str] | None:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    l1, l2 = None, None
    for line in lines:
        if line.startswith('1 ') and len(line) >= 68:
            l1 = line
        elif line.startswith('2 ') and len(line) >= 68:
            l2 = line
    if l1 and l2:
        return (l1, l2)
    return None


def _valid_pair(pair, norad_id):
    if not isinstance(pair,(tuple,list)) or len(pair)!=2:
        return False
    for index,line in enumerate(pair,1):
        if (not isinstance(line,str) or len(line)<69 or not line[68].isdigit()
                or not line.startswith(f'{index} {norad_id:05d}')):
            return False
    try:
        verify_checksum(*pair)
    except ValueError:
        return False
    return True


def area_center(area):
    north,west,south,east=area
    if not all(isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)
               for x in area) or not (-90<=south<north<=90 and -180<=west<=180 and -180<=east<=180):
        raise ValueError('Некорректная область расчёта угла визирования.')
    if (east-west)%360 == 0:
        raise ValueError('Для единственного угла нужна область с определённым центром по долготе.')
    return (north+south)/2., (west+((east-west)%360)/2.+180)%360-180


def calibration_geometry(platform,when,area,cache_dir):
    geom=calculate_viewing_geometry(platform,when,*area_center(area),cache_dir)
    if abs(geom['tle_age_days'])>MAX_CALIBRATION_TLE_AGE_DAYS:
        raise ValueError('Эпоха TLE отстоит от срока съёмки больше чем на 14 суток. Задайте проверенный угол вручную.')
    if not 0<=geom['zenith_deg']<=70:
        raise ValueError('Зенитный угол вне диапазона 0–70°. Проверьте район и срок.')
    return geom


def fetch_tle(norad_id: int, cache_dir: Path | None = None) -> tuple[tuple[str, str], str]:
    """Получение TLE: локальный кэш -> CelesTrak -> SatNOGS -> встроенный опорный TLE."""
    cache_file = (cache_dir / f'{norad_id}.json') if cache_dir else None
    if cache_file and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding='utf-8'))
            stamp = datetime.fromisoformat(cached['time'])
            age = (datetime.now(timezone.utc)-stamp).total_seconds()
            if 0<=age<86400 and _valid_pair(cached.get('tle'), norad_id):
                return tuple(cached['tle']), f"кэш ({cached.get('source', 'локальный')})"
        except (OSError, ValueError, KeyError, TypeError):
            pass

    if os.environ.get("ARKTIKA_TLE_OFFLINE") != "1":
        # 1. Попытка запроса к CelesTrak
        celestrak_url = f'https://celestrak.org/NORAD/elements/gp.php?CATNR={norad_id}&FORMAT=TLE'
        try:
            req = urllib.request.Request(celestrak_url, headers={'User-Agent': 'Arktika-M-Workstation/0.3'})
            with urllib.request.urlopen(req, timeout=1) as resp:
                content = resp.read().decode('utf-8', errors='ignore')
                pair = parse_tle_text(content)
                if _valid_pair(pair,norad_id):
                    if cache_file:
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        cache_file.write_text(json.dumps({'tle': pair, 'source': 'celestrak.org', 'time': datetime.now(timezone.utc).isoformat()}), encoding='utf-8')
                    return pair, 'celestrak.org'
        except Exception:
            pass

        # 2. Попытка запроса к SatNOGS DB
        satnogs_url = f'https://db.satnogs.org/api/tle/?norad_cat_id={norad_id}'
        try:
            req = urllib.request.Request(satnogs_url, headers={'User-Agent': 'Arktika-M-Workstation/0.3'})
            with urllib.request.urlopen(req, timeout=1) as resp:
                data = json.loads(resp.read().decode('utf-8', errors='ignore'))
                if isinstance(data, list) and data:
                    l1 = data[0].get('tle1')
                    l2 = data[0].get('tle2')
                    if _valid_pair((l1,l2),norad_id):
                        pair = (l1.strip(), l2.strip())
                        if cache_file:
                            cache_dir.mkdir(parents=True, exist_ok=True)
                            cache_file.write_text(json.dumps({'tle': pair, 'source': 'db.satnogs.org', 'time': datetime.now(timezone.utc).isoformat()}), encoding='utf-8')
                        return pair, 'db.satnogs.org'
        except Exception:
            pass

    # 3. Встроенный опорный TLE
    if _valid_pair(BASELINE_TLES.get(norad_id), norad_id):
        pair = BASELINE_TLES[norad_id]
        if cache_file:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps({'tle': pair, 'source': 'базовый TLE каталога', 'time': datetime.now(timezone.utc).isoformat()}), encoding='utf-8')
            except OSError:
                pass
        return pair, 'базовый TLE каталога'

    raise ValueError(f'Нет проверенных TLE для спутника NORAD {norad_id}. Задайте проверенный угол вручную.')


def calculate_viewing_geometry(platform: str, when: datetime, target_lat: float, target_lon: float, cache_dir: Path | None = None) -> dict:
    """Расчёт топоцентрической геометрии наблюдения (зенитный угол, азимут, дальность) через SGP4."""
    norm_plat = platform.upper().replace('-', '').replace('_', '')
    if 'ARCM2' in norm_plat or 'АРКТИКАМ2' in norm_plat:
        key = 'ARCM2'
    elif 'ARCM1' in norm_plat or 'АРКТИКАМ1' in norm_plat:
        key = 'ARCM1'
    else:
        raise ValueError(f'Неизвестная спутниковая платформа: {platform}')

    info = NORAD_CATALOG[key]
    pair, source = fetch_tle(info['norad_id'], cache_dir)
    if not _valid_pair(pair, info['norad_id']):
        raise ValueError('Недостоверные строки TLE для выбранного аппарата.')
    line1, line2 = pair

    sat = Satrec.twoline2rv(line1, line2)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when_utc = when.astimezone(timezone.utc)

    jd, fr = jday(when_utc.year, when_utc.month, when_utc.day,
                  when_utc.hour, when_utc.minute, when_utc.second + when_utc.microsecond * 1e-6)

    err, r_teme, v_teme = sat.sgp4(jd, fr)
    if err != 0:
        raise ValueError(f'Ошибка SGP4 экстраполяции орбиты: код {err}')

    # TEME → PEF. GMST учитывает суточное вращение, UTC ≈ UT1.
    # Полярное движение не моделируется, поэтому PEF ≈ ECEF.
    gmst_rad = gstime(jd + fr)
    delta_days = (jd-sat.jdsatepoch)+(fr-sat.jdsatepochF)

    x_teme, y_teme, z_teme = r_teme
    x_ecef = math.cos(gmst_rad) * x_teme + math.sin(gmst_rad) * y_teme
    y_ecef = -math.sin(gmst_rad) * x_teme + math.cos(gmst_rad) * y_teme
    z_ecef = z_teme

    # Геодезические координаты и эллипсоидальная высота WGS84.
    sat_lon,sat_lat,alt_m = ECEF_TO_GEODETIC.transform(
        1000*x_ecef,1000*y_ecef,1000*z_ecef,errcheck=True)
    sat_alt=alt_m/1000

    # Координаты целевой точки на эллипсоиде WGS84
    lat_rad = math.radians(target_lat)
    lon_rad = math.radians(target_lon)
    a = 6378.137
    f = 1 / 298.257223563
    e2 = f * (2 - f)
    N = a / math.sqrt(1 - e2 * math.sin(lat_rad)**2)

    tx = N * math.cos(lat_rad) * math.cos(lon_rad)
    ty = N * math.cos(lat_rad) * math.sin(lon_rad)
    tz = (N * (1 - e2)) * math.sin(lat_rad)

    # Вектор от наземной точки к спутнику
    dx = x_ecef - tx
    dy = y_ecef - ty
    dz = z_ecef - tz
    dist = math.sqrt(dx**2 + dy**2 + dz**2)

    # Базис топоцентрической системы ENU (East, North, Up)
    up_x = math.cos(lat_rad) * math.cos(lon_rad)
    up_y = math.cos(lat_rad) * math.sin(lon_rad)
    up_z = math.sin(lat_rad)

    east_x = -math.sin(lon_rad)
    east_y = math.cos(lon_rad)
    east_z = 0.0

    north_x = -math.sin(lat_rad) * math.cos(lon_rad)
    north_y = -math.sin(lat_rad) * math.sin(lon_rad)
    north_z = math.cos(lat_rad)

    e_dist = dx * east_x + dy * east_y + dz * east_z
    n_dist = dx * north_x + dy * north_y + dz * north_z
    u_dist = dx * up_x + dy * up_y + dz * up_z

    cos_zenith = u_dist / dist
    zenith_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))
    azimuth_deg = (math.degrees(math.atan2(e_dist, n_dist)) + 360.0) % 360.0

    return {
        'platform': key,
        'norad_id': info['norad_id'],
        'satellite_name': info['name'],
        'tle_source': source,
        'tle_age_days': delta_days,
        'geometry_method': 'SGP4 TEME / GMST (UTC ≈ UT1) / WGS84',
        'tle_outside_calibration_window': abs(delta_days)>MAX_CALIBRATION_TLE_AGE_DAYS,
        'time': when_utc.isoformat(),
        'target': {'lat': round(target_lat, 2), 'lon': round(target_lon, 2)},
        'zenith_deg': round(zenith_deg, 1),
        'azimuth_deg': round(azimuth_deg, 1),
        'distance_km': round(dist, 1),
        'subpoint': {
            'lat': round(sat_lat, 2),
            'lon': round(sat_lon, 2),
            'alt_km': round(sat_alt, 1),
        }
    }
