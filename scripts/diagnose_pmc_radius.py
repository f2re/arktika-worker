#!/usr/bin/env python3
"""Диагностика М01* за 08.03.2023 12 UTC на исходной сетке ERA5.

Варианты чувствительности не участвуют в отборе. Штатный порог α = 0,35.
См. docs/PMC_BLIND_METHOD.md для воспроизведения и ограничений.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import csv
from importlib.metadata import version, PackageNotFoundError
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np
from scipy.interpolate import RegularGridInterpolator
from scipy.spatial import cKDTree
import xarray as xr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from arktika import pmc_blind as b
from scripts import verify_pmc_blind as verifier

STAMP = "2023-03-08T12:00:00Z"
CASE = "2023030812"
REF = verifier.REFERENCE[CASE]
THRESHOLD = 0.35
RADII = np.arange(20., 351., 15.)
PROBES = np.array([125., 140., 141.3, 155.])
R_E = b.R_KM


digest = verifier.arco.sha256


def safe(value):
    if isinstance(value, np.generic):
        return safe(value.item())
    if isinstance(value, np.ndarray):
        return safe(value.tolist())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): safe(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe(v) for v in value]
    return value


def save_json(path, obj):
    path.write_text(json.dumps(safe(obj), ensure_ascii=False, indent=2,
                               allow_nan=False) + '\n', encoding='utf-8')


def save_csv(path, rows):
    if not rows:
        raise ValueError(f'Нет строк для {path}')
    cols = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(safe(rows))


def measure(r, q, area, radius, half=12., ring_mean='area', weights=None):
    """One radius, before scan stopping. Geometry uses physical cell area.
    weights changes the quadrature only, never the coverage gate. Invalid
    profiles cannot yield a crossing. Partial integrals are explicitly named.
    """
    weights = area if weights is None else weights
    disk = r <= radius
    ring = np.abs(r-radius) <= half
    finite = np.isfinite(q)
    gd, gr = disk & finite, ring & finite
    ad, ar = area[disk].sum(), area[ring].sum()
    cd = ad/(np.pi*radius**2*1e6)
    ring_target = (2*np.pi*radius*(2*half)*1e6 if radius >= half
                   else np.pi*(radius+half)**2*1e6)
    cr = ar/ring_target
    wd, wr = weights[disk].sum(), weights[ring].sum()
    gamma_partial = np.dot(q[gd], weights[gd])
    ring_integral_partial = np.dot(q[gr], weights[gr])
    complete = bool(finite[disk | ring].all())
    gamma = np.dot(q[disk], weights[disk]) if finite[disk].all() else np.nan
    qbar = (np.average(q[ring], weights=weights[ring]) if ring_mean == 'area'
            else np.mean(q[ring])) if ring.any() and finite[ring].all() else np.nan
    numerator = 2*np.pi*(radius*1000)**2*qbar
    raw_alpha = numerator/gamma if gamma > 0 else np.nan
    coverage_ok = complete and ad >= .80*np.pi*radius**2*1e6 and ar >= .70*ring_target
    status = ('coverage' if not coverage_ok else 'nonpositive_gamma' if not gamma > 0
              else 'ok')
    # Independently estimate d ln Gamma / d ln r using finite-width annulus.
    # Lower disk includes its boundary; upper-minus-lower excludes that boundary.
    outer = r <= radius+half
    inner = r <= radius-half
    gamma_inner = np.dot(q[inner], weights[inner]) if finite[inner].all() else np.nan
    gamma_outer = np.dot(q[outer], weights[outer]) if finite[outer].all() else np.nan
    fd = radius*(gamma_outer-gamma_inner)/(2*half*gamma) if gamma > 0 and radius >= half else np.nan
    return dict(radius_km=float(radius), ring_halfwidth_km=float(half),
                disk_nodes=int(disk.sum()), ring_nodes=int(ring.sum()),
                disk_finite_nodes=int(gd.sum()), ring_finite_nodes=int(gr.sum()),
                disk_area_m2=ad, ring_area_m2=ar, disk_finite_area_m2=area[gd].sum(),
                ring_finite_area_m2=area[gr].sum(), disk_coverage=cd, ring_coverage=cr,
                disk_quadrature_area_m2=wd, ring_quadrature_area_m2=wr,
                gamma_valid_nodes_m2_s=gamma_partial, ring_integral_valid_nodes_m2_s=ring_integral_partial,
                gamma_m2_s=gamma, ring_mean_q_s1=qbar, alpha_numerator_m2_s=numerator,
                alpha_raw=raw_alpha, alpha=raw_alpha if status == 'ok' else np.nan,
                alpha_half_definition=raw_alpha/2,
                ring_disk_mean_ratio_raw=qbar*wd/gamma if gamma > 0 else np.nan,
                gamma_inner_m2_s=gamma_inner,
                gamma_outer_m2_s=gamma_outer, alpha_fd_raw=fd,
                coverage_ok=bool(coverage_ok), status=status)


def scan(rows):
    """Match _radius stopping semantics; keep later rows for inspection only."""
    prev = None
    result = dict(crossing_km=None, reason=None, alpha_min=None, alpha_min_radius_km=None)
    stopped = False
    for row in rows:
        row['scan_state'] = 'after_stop' if stopped else 'evaluated'
        if stopped:
            continue
        r = row['radius_km']
        if row['status'] == 'coverage':
            prev = None
            if r <= 50:
                row['scan_state'] = 'skip_early_coverage'
                continue
            row['scan_state'] = 'stop_coverage'
            result['reason'] = 'insufficient_coverage'
            stopped = True
            continue
        if row['status'] != 'ok' or not np.isfinite(row['alpha']):
            prev = None
            row['scan_state'] = 'skip_gamma'
            continue
        a = row['alpha']
        if result['alpha_min'] is None or a < result['alpha_min']:
            result.update(alpha_min=float(a), alpha_min_radius_km=r)
        if prev is not None and prev[1] > THRESHOLD >= a:
            x = prev[0] + (r-prev[0])*(prev[1]-THRESHOLD)/(prev[1]-a)
            result.update(crossing_km=float(x), reason=None)
            row['scan_state'] = 'stop_crossing'
            stopped = True
        prev = (r, a)
    if not stopped:
        result['reason'] = 'no_crossing' if result['alpha_min'] is not None else 'no_positive_circulation'
    result['within_40_250'] = (None if result['crossing_km'] is None else
                               40 <= result['crossing_km'] <= 250)
    return result


def circle_mean(interpolator, center, radius):
    """Independent 360 uniformly spaced azimuths, bilinear q on native axes."""
    p, l = np.deg2rad(center)
    theta = np.linspace(0, 2*np.pi, 360, endpoint=False)
    t = radius/R_E
    pp = np.arcsin(np.sin(p)*np.cos(t)+np.cos(p)*np.sin(t)*np.cos(theta))
    ll = l + np.arctan2(np.sin(theta)*np.sin(t)*np.cos(p), np.cos(t)-np.sin(p)*np.sin(pp))
    values = interpolator(np.column_stack((pp, ll)))
    n = int(np.isfinite(values).sum())
    return (float(values.mean()) if n == len(theta) else np.nan), n


def profile(r, q, area, radii=RADII, half=12., ring_mean='area', weights=None,
            interp=None, center=None):
    rows = [measure(r, q, area, rad, half, ring_mean, weights) for rad in radii]
    if interp is not None:
        for row in rows:
            m, n = circle_mean(interp, center, row['radius_km'])
            gamma = row['gamma_m2_s']
            row.update(circle_mean_q_s1=m, circle_valid_azimuths=n,
                       alpha_circle_raw=(2*np.pi*(row['radius_km']*1000)**2*m/gamma
                                         if gamma > 0 else np.nan))
    return rows


def obtain_input(folder, explicit, download):
    if explicit is not None:
        if download:
            raise ValueError("Выберите либо --download, либо --input.")
        return explicit.resolve(strict=True), dict(method="local_netcdf", upstream_verified=False)

    receipts = {}
    (stamp, path), = verifier.make_inputs(folder, download, only_stamp=STAMP, receipts=receipts)
    if stamp != STAMP:
        raise RuntimeError("Неверный срок ERA5.")
    return path, dict(method="verify_pmc_blind.make_inputs", upstream_verified=True,
                      url=verifier.arco.BASE, sha256=receipts,
                      metadata_sha256=digest(folder/"source_zmetadata.json"))


def run_and_capture(path):
    fields = {}
    with tempfile.TemporaryDirectory() as temp, closing(verifier.Workstation(Path(temp))) as app:
        app.fields_state()
        wind_id, context = verifier.prepare_frame(app, STAMP, path)
        request = dict(field_id=wind_id, context_ids=context, target_grid=verifier.target_grid())
        frame = verifier.run_blind(app, request, diagnostics=fields)
    if frame["valid_time"] != STAMP or frame["parameters"]["alpha_crit"] != THRESHOLD:
        raise RuntimeError("Срок или порог отличается от контрольного.")
    # Координаты рукописи впервые используются после завершения слепого поиска.
    nearest, distance = verifier.nearest_center(frame, REF)
    if nearest is None:
        raise RuntimeError("Нет центров, дошедших до М01*.")
    return frame, fields, nearest, distance


def geodesic_background(phi, lam, zeta, area, centers):
    """Area-weighted isotropic Gaussian, sigma=250 km, support=750 km.
    Evaluate only where either center can need q (within 362 km).
    No claims about the unknown field outside that local region.
    """
    xyz = b._xyz(phi, lam).reshape(-1, 3)
    tree = cKDTree(xyz)
    target = set()
    for p, l in centers:
        target.update(tree.query_ball_point(b._xyz(p, l), b._chord(362)))
    z, a = zeta.ravel(), area.ravel()
    result = np.full(z.size, np.nan)
    for i in sorted(target):
        if not np.isfinite(z[i]):
            continue
        idx = np.asarray(tree.query_ball_point(xyz[i], b._chord(750)), dtype=int)
        idx = idx[np.isfinite(z[idx])]
        d = 2*R_E*np.arcsin(np.clip(np.linalg.norm(xyz[idx]-xyz[i], axis=1)/2, 0, 1))
        w = a[idx]*np.exp(-.5*(d/250)**2)
        if w.sum() > 0:
            result[i] = np.average(z[idx], weights=w)
    return result.reshape(zeta.shape)


def build(frame, fields, nearest, use_geo):
    cfg = b.BlindDetectorConfig(**frame["parameters"])
    phi, lam, area = fields["phi"], fields["lam"], fields["area"]
    u, vv, lsm = fields["u"], fields["v"], fields["lsm"]
    zeta, bg, q = fields["zeta"], fields["background"], fields["q"]
    stretch, shear = fields["stretch"], fields["shear"]
    lat, lon, points_blind = fields["centers"][nearest["lat_deg"], nearest["lon_deg"]]
    if cfg.alpha_crit != THRESHOLD or cfg.sigma_syn_vort_km != 250 or cfg.sigma_meso_km != 30:
        raise RuntimeError("Изменились параметры исходного детектора.")
    if not np.array_equal(q, np.maximum(zeta-bg, 0), equal_nan=True):
        raise RuntimeError("Фактическое поле q отличается от определения положительного остатка.")
    w = b.build_soft_coastal_orographic_mask(1-lsm, None, cfg)
    z_nom = zeta - u*np.tan(phi)/b.EARTH_RADIUS_M
    z30 = b._smooth(zeta, phi, lam, 30.)
    wet = np.where(np.isfinite(zeta) & np.isfinite(w), w, np.nan)
    den = b._smooth(wet, phi, lam, 250.)
    bg_weighted = np.divide(b._smooth(wet*zeta, phi, lam, 250.), den,
                            out=np.full_like(zeta, np.nan), where=den > 0)
    centers = {'blind': (lat, lon), 'manuscript_fixed': tuple(np.deg2rad(REF))}
    arrays = dict(u850=u, v850=vv, latitude_deg=np.rad2deg(phi), longitude_deg=np.rad2deg(lam),
                  cell_area_m2=area, zeta=zeta, divergence=fields["delta"], stretch=stretch, shear=shear,
                  zeta_gradient_east=fields["zx"], zeta_gradient_north=fields["zy"],
                  deformation=np.hypot(stretch, shear), lsm_fraction=lsm, coastal_weight=w,
                  domain_mask=np.asarray(fields["domain"], dtype=np.int8),
                  rc_unmasked=np.maximum(zeta-np.hypot(stretch, shear), 0), rc_masked_raw=fields["rc_raw"], rc_smoothed=fields["rc"],
                  zeta_background=bg, q_signed=zeta-bg, q_baseline=q,
                  msl_hpa=fields["pressure"], msl_background_hpa=fields["pressure_background"], pressure_depression_hpa=fields["dep"],
                  zeta_no_metric=z_nom, zeta_presmooth30=z30, background_weighted=bg_weighted)
    qs = {'baseline': q, 'signed_residual': zeta-bg, 'no_background_positive': np.maximum(zeta, 0),
          'soft_mask_after': q*w, 'sea_zero_after': np.where(lsm < .5, q, np.where(np.isfinite(lsm), 0., np.nan)),
          'weighted_background': np.maximum(zeta-bg_weighted, 0)}
    descriptions = {'baseline': 'Положительный остаток, штатные площади ячеек и кольцо',
                    'signed_residual': 'Знаковый остаток в диске и кольце, только для сравнения',
                    'no_background_positive': 'Положительная часть ζ без вычитания фона',
                    'soft_mask_after': 'Домножение q на прибрежный вес B0*',
                    'sea_zero_after': 'Нулевой вклад суши при сохранении её площади',
                    'weighted_background': 'Вес B0* при оценке фона, без маски самого q'}
    for name, field, sigma, label in [
        ('sigma_if_fwhm250', zeta, 250/(2*np.sqrt(2*np.log(2))), '250 км как полная ширина на полувысоте'),
        ('sigma_if_support250', zeta, 250/3, '250 км как радиус усечения 3σ'),
        ('presmooth_zeta30', z30, 250., 'Предварительное сглаживание ζ при σ = 30 км'),
        ('omit_metric', z_nom, 250., 'Контрольный расчёт без метрического члена ζ')]:
        background = b._smooth(field, phi, lam, sigma)
        arrays['background_'+name] = background
        qs[name] = np.maximum(field-background, 0)
        descriptions[name] = f'{label}, σ фона = {sigma:.9g} км'
    if use_geo:
        gbg = geodesic_background(phi, lam, zeta, area, centers.values())
        arrays['background_geodesic250'] = gbg
        qs['geodesic250'] = np.maximum(zeta-gbg, 0)
        descriptions['geodesic250'] = 'Сферический гауссов фильтр с весами площади, σ = 250 км, локальная оценка'
    for name, field in qs.items():
        if name != 'signed_residual':  # Уже записано как q_signed.
            arrays['q_'+name] = field
    descriptions.update(ring_half6='Полная ширина кольца 12 км',
                        ring_half24='Полная ширина кольца 48 км',
                        radial_step1='Шаг радиуса 1 км при ширине кольца 24 км',
                        ring_unweighted='Простое среднее по кольцу, интеграл по диску с весами площади',
                        equal_cell_area='Одинаковые веса площади на широте центра, покрытие по реальной сетке')
    tree = cKDTree(b._xyz(phi, lam).reshape(-1, 3))
    all_rows, probe_rows, summaries, sectors = [], [], [], []
    main_rows = {}
    for cname, (p, l) in centers.items():
        x, y, rr = b._local_xy(phi, lam, p, l)
        arrays['distance_'+cname+'_km'] = rr
        arrays['east_'+cname+'_km'] = x
        arrays['north_'+cname+'_km'] = y
        arrays['azimuth_'+cname+'_deg'] = az = np.mod(np.rad2deg(np.arctan2(x, y)), 360.)
        # The exact tree point order used by _diagnose is important for baseline sums.
        points = np.asarray(points_blind if cname == 'blind' else tree.query_ball_point(
            b._xyz(p,l), b._chord(max(1.8*cfg.r_core_max_km, cfg.k_radius_km, 362))), dtype=int)
        def take(a): return a.ravel()[points]
        local_r, local_area = take(rr), take(area)
        specs = [(name, field, RADII, 12., 'area', None) for name, field in qs.items()]
        specs += [('ring_half6', q, RADII, 6., 'area', None), ('ring_half24', q, RADII, 24., 'area', None),
                  ('radial_step1', q, np.arange(20.,351.), 12., 'area', None),
                  ('ring_unweighted', q, RADII, 12., 'unweighted', None),
                  ('equal_cell_area', q, RADII, 12., 'area', np.full_like(local_area,
                      (R_E*1000)**2*np.cos(p)*abs(phi[1,0]-phi[0,0])*abs(lam[0,1]-lam[0,0])))]
        for name, field, radii, half, mean, weights in specs:
            interp = RegularGridInterpolator((phi[:,0], lam[0,:]), field, bounds_error=False, fill_value=np.nan) if name in ('baseline', 'signed_residual') else None
            args = (local_r, take(field), local_area)
            cdeg = tuple(np.rad2deg([p,l]))
            rows = profile(*args, radii, half, mean, weights, interp, cdeg)
            summary = scan(rows)
            meta = dict(center=cname, scenario=name, lat_deg=cdeg[0], lon_deg=cdeg[1])
            for row in rows:
                row.update(meta)
            all_rows.extend(rows)
            summaries.append(dict(**meta, **summary, description=descriptions[name],
                                  production=(cname == 'blind' and name == 'baseline')))
            probes = profile(*args, PROBES, half, mean, weights, interp, cdeg)
            for row in probes:
                row.update(meta, scan_state='probe_not_used')
            probe_rows.extend(probes)
            if name in ('baseline', 'signed_residual'):
                main_rows[cname, name] = rows
                check_replay(args, summary, nearest if cname == 'blind' and name == 'baseline' else None)
        sectors.extend(ring_sectors(cname, rr, az, area, zeta-bg, lsm))
    return arrays, all_rows, probe_rows, summaries, sectors, main_rows, descriptions


def check_replay(args, summary, nearest):
    """Независимый проход по CSV-строкам обязан совпасть с _radius."""
    out = {}
    rk, reason = b._radius(*args, THRESHOLD, out)
    if reason != summary['reason']:
        raise RuntimeError("Расхождение с решением _radius.")
    for key, expected in (('alpha_min', out.get('alpha_min')),
                          ('alpha_min_radius_km', out.get('alpha_min_radius_km')),
                          ('crossing_km', rk)):
        actual = summary[key]
        if (expected is None) != (actual is None) or (expected is not None and
                not np.isclose(expected, actual, rtol=1e-12, atol=1e-12)):
            raise RuntimeError(f"Расхождение {key} с _radius.")
    if nearest is not None:
        if (reason or "crossing") != nearest["radius_status"] or rk != nearest.get("r_gamma_km"):
            raise RuntimeError("Повторный расчёт радиуса отличается от решения детектора.")
        if any(nearest.get(k) != val for k, val in out.items()):
            raise RuntimeError("Параметры минимума не совпали с решением детектора.")


def ring_sectors(cname, rr, az, area, signed, lsm):
    """Азимут по часовой стрелке от севера. Суммы по доступным узлам."""
    surfaces = [('all', np.ones_like(signed, bool)), ('sea', lsm < .5),
                ('land', lsm >= .5), ('unknown', ~np.isfinite(lsm))]
    for radius in np.unique(np.r_[RADII, PROBES]):
        ring = np.abs(rr-radius) <= 12
        for a0 in range(0, 360, 45):
            sector = ring & (az >= a0) & (az < a0+45)
            for surface, mask in surfaces:
                region = sector & mask
                valid = region & np.isfinite(signed)
                ar = area[valid].sum()
                q = signed[valid]
                positive = np.dot(np.maximum(q, 0), area[valid]) if ar > 0 else None
                negative = np.dot(np.minimum(q, 0), area[valid]) if ar > 0 else None
                yield dict(center=cname, radius_km=radius, azimuth_start_deg=a0, azimuth_end_deg=a0+45,
                           surface=surface, nodes=int(region.sum()), valid_nodes=int(valid.sum()),
                           area_m2=area[region].sum(), valid_area_m2=ar, q_integral_m2_s=positive,
                           q_mean_s1=positive/ar if ar > 0 else None, negative_integral_m2_s=negative,
                           negative_nodes=int((q < 0).sum()), negative_area_m2=area[valid][q < 0].sum())


def write_fields(path, arrays, attrs):
    def units(name):
        if name.startswith(('u850','v850')): return 'm s-1'
        if name.startswith('latitude'): return 'degrees_north'
        if name.startswith('longitude'): return 'degrees_east'
        if name.endswith('_km'): return 'km'
        if name.endswith('_deg'): return 'degree'
        if name.endswith('_m2'): return 'm2'
        if name.startswith(('lsm','coastal_weight','domain_mask')): return '1'
        if name.endswith('_hpa'): return 'hPa'
        if name.startswith('zeta_gradient'): return 'm-1 s-1'
        return 's-1'
    ds = xr.Dataset({k: (('y','x'), val, {'units':units(k)}) for k,val in arrays.items()
                     if k not in ('latitude_deg','longitude_deg')},
                    coords={'latitude': ('y', arrays['latitude_deg'][:,0], {'units':'degrees_north'}),
                            'longitude': ('x', arrays['longitude_deg'][0,:], {'units':'degrees_east'}),
                            'time': np.datetime64(STAMP.removesuffix('Z')),
                            'pressure_level': ((), 850, {'units': 'hPa'})}, attrs=attrs)
    ds.attrs.update(geolocation_crs='EPSG:4326', earth_radius_m=b.EARTH_RADIUS_M, nodata='NaN')
    ds.to_netcdf(path, engine='netcdf4', encoding={k: {'zlib':True, 'complevel':3} for k in ds.data_vars})


def plot_profiles(path, main_rows):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    colors = ['#075e79', '#695ab1', '#c35322']
    series = [('blind', 'baseline', 'B0* · положительный остаток'),
              ('manuscript_fixed', 'baseline', 'Центр рукописи · положительный остаток'),
              ('blind', 'signed_residual', 'B0* · знаковый остаток, опыт')]
    fig = plt.figure(figsize=(11, 8.2), facecolor='white')
    grid = fig.add_gridspec(2, 2, height_ratios=[1.35, 1], left=.085, right=.97,
                            top=.806, bottom=.137, wspace=.25, hspace=.47)
    top = fig.add_subplot(grid[0, :])
    axes = [top, fig.add_subplot(grid[1, 0]), fig.add_subplot(grid[1, 1])]
    fig.text(.075, .936, 'ПМЦ   /   Диагностика радиуса циркуляции', fontsize=19, weight='bold', color='#142b43')
    fig.text(.075, .897, 'ERA5  ·  850 гПа      8 марта 2023, 12 UTC      Шаг радиуса 15 км, кольцо ±12 км',
             fontsize=11, color='#41566d')
    for i, (center, name, label) in enumerate(series):
        rows = [row for row in main_rows[center, name] if row['scan_state'] != 'after_stop']
        for ax, key, factor in zip(axes, ('alpha', 'gamma_m2_s', 'ring_mean_q_s1'), (1, 1e-6, 1e5)):
            ax.plot([row['radius_km'] for row in rows], [row[key]*factor for row in rows],
                    color=colors[i], lw=2 if i != 1 else 1.5, ls='--' if i == 1 else '-',
                    marker=('o', 's', 'D')[i], ms=3.7, mfc='white' if i == 1 else colors[i], label=label)
    fig.legend(*top.get_legend_handles_labels(), loc='upper left', ncol=3, frameon=False, fontsize=9.2,
               columnspacing=1.5, bbox_to_anchor=(.068,.882))
    top.axhline(THRESHOLD, color='#803032', ls='--', lw=1.2)
    top.text(346, THRESHOLD+.046, 'Порог 0,35', ha='right', fontsize=10, color='#803032')
    for ax, title in zip(axes, ['Показатель α', 'Циркуляция Γ, млн м²/с', 'Среднее по кольцу, 10⁻⁵ с⁻¹']):
        ax.set_title(title, loc='left', pad=10, weight='bold', fontsize=11, color='#142b43')
        ax.set_xlim(15, 355)
        ax.set_xticks([20, 65, 110, 155, 200, 245, 290, 350] if ax == top else [20, 95, 170, 245, 350])
        ax.set_xlabel('Радиус, км', color='#41566d')
        ax.spines[['top', 'right', 'left']].set_visible(False)
        ax.spines['bottom'].set_color('#b3c1cb')
        ax.grid(axis='y', color='#e0e6eb')
        ax.set_axisbelow(True)
        ax.tick_params(axis='both', length=0, pad=6, colors='#41566d')
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f'{v:g}'.replace('.', ',')))
        ax.axvline(141.3, color='#64748b', ls=':', lw=1.2, zorder=0)
        if ax.get_ylim()[0] > 0:
            ax.set_ylim(bottom=0)
    fig.text(.075,.049,'Вертикальная линия отмечает 141,3 км из рукописи. Кривые показаны до остановки каждого прохода.',
             fontsize=10, color='#41566d')
    fig.savefig(path, dpi=160)
    plt.close(fig)


def self_test():
    # SYNTHETIC UNIT TEST ONLY. Проверка по аналитическим полям на плоскости.
    x = np.arange(-400., 401., 2.)
    xx, yy = np.meshgrid(x, x)
    r = np.hypot(xx, yy).ravel()
    area = np.full(r.shape, 4e6)
    const = np.ones_like(r)*1e-4
    rows = profile(r, const, area)
    assert all(abs(row['alpha']-2) < .06 for row in rows)
    assert scan(rows)['reason'] == 'no_crossing'
    q = np.exp(-.5*(r/50)**2)*1e-4
    rows = profile(r, q, area)
    result = scan(rows)
    assert 105 < result['crossing_km'] < 145, result
    # Gaussian analytical gamma at r=125, alpha is approximated by a finite-width ring.
    p = measure(r,q,area,125.)
    gamma_exact = 2*np.pi*(50e3)**2*1e-4*(1-np.exp(-.5*(125/50)**2))
    assert abs(p['gamma_m2_s']/gamma_exact-1) < .01
    assert np.isclose(measure(r,q*9,area,125.)['alpha'], p['alpha'])
    # No interpolation through gaps, no acceptance of rows beyond a coverage stop.
    sample = [{'radius_km': float(rad), 'status': st, 'alpha': a}
              for rad, st, a in [(20,'ok',.8),(35,'coverage',np.nan),(50,'ok',.2),
                                 (65,'ok',.5),(80,'coverage',np.nan),(95,'ok',.1)]]
    s = scan(sample)
    assert s['reason'] == 'insufficient_coverage' and s['crossing_km'] is None
    assert sample[-1]['scan_state'] == 'after_stop'
    # Missing q is not treated as a zero in the official calculation.
    bad = q.copy(); bad[r == 0] = np.nan
    assert measure(r,bad,area,125.)['status'] == 'coverage'
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        save_csv(tmp/'test.csv', rows)
        save_json(tmp/'test.json', result)
        coords = np.arange(3.)
        phi, lam = np.meshgrid(coords+70, coords, indexing='ij')
        write_fields(tmp/'test.nc', {'latitude_deg':phi,'longitude_deg':lam,'q_baseline':phi*0}, {'test':'synthetic'})
        with xr.open_dataset(tmp/'test.nc') as ds:
            assert ds.q_baseline.shape == (3,3)
    print('Пройдены проверки на аналитических полях, с пропусками и с записью CSV, JSON и NetCDF.')


def source_info():
    paths = [Path(__file__), Path(verifier.__file__), Path(verifier.arco.__file__), Path(b.__file__),
             ROOT/'arktika/pmc_vorticity.py', ROOT/'arktika/pmc_blind_service.py',
             ROOT/'scripts/pmc_cases_sha256.json']
    hashes = {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}
    try:
        def git(*args):
            return subprocess.check_output(['git', '-C', str(ROOT), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        commit = git('rev-parse', 'HEAD')
        modified = bool(git('status', '--porcelain', '--', *hashes))
    except (OSError, subprocess.CalledProcessError):
        commit = modified = None
    packages = {}
    for name in ['numpy', 'scipy', 'xarray', 'netCDF4', 'pyproj', 'numcodecs', 'matplotlib']:
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    return dict(git_commit=commit, modified=modified, source_sha256=hashes, python=sys.version, packages=packages)


def export(out, path, provenance, use_geo, plot):
    input_sha = digest(path)
    frame, fields, nearest, dist = run_and_capture(path)
    arrays, rows, probes, summaries, sectors, plots, descriptions = build(frame, fields, nearest, use_geo)
    if digest(path) != input_sha:
        raise RuntimeError('Входной файл изменился во время расчёта.')
    baseline = next(s for s in summaries if s['production'])
    manifest = dict(schema_version='arktika.pmc_radius_diagnostics.v1', case=CASE, valid_time=STAMP,
                    pressure_level_hpa=850, input_sha256=input_sha, input_provenance=provenance,
                    **source_info(), algorithm=frame['algorithm_id'], algorithm_version=frame['algorithm_version'],
                    parameters=frame['parameters'], detector_passport=frame['detector_passport'],
                    manuscript_center=REF, manuscript_radius_km=141.3, nearest=nearest,
                    distance_to_manuscript_km=dist, baseline=baseline, scenarios=descriptions,
                    notes=['Штатное решение даёт только blind/baseline. Порог 0,35 фиксирован.',
                           'Координаты рукописи используются после слепого поиска.',
                           'Строки after_stop, probe_not_used и дополнительные определения α в отбор не входят.',
                           'Пустые числа CSV и null означают отсутствие оценки.'])
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        stage = Path(temp)/'result'
        stage.mkdir()
        write_fields(stage/'fields.nc', arrays, dict(case=CASE, valid_time=STAMP, threshold=THRESHOLD,
                     algorithm=frame['algorithm_id'], algorithm_version=frame['algorithm_version'],
                     input_sha256=input_sha, source='ERA5', diagnostic_schema=manifest['schema_version']))
        save_csv(stage/'profiles.csv', rows)
        save_csv(stage/'probes.csv', probes)
        save_csv(stage/'scenarios.csv', summaries)
        save_csv(stage/'ring_sectors.csv', sectors)
        save_json(stage/'frame.json', frame)
        if plot:
            try:
                plot_profiles(stage/'profiles.png', plots)
            except ImportError as exc:
                manifest['plot_warning'] = str(exc)
                print('График пропущен, для него нужен matplotlib.', file=sys.stderr)
        manifest['outputs_sha256'] = {file.name: digest(file) for file in sorted(stage.iterdir())}
        save_json(stage/'manifest.json', manifest)
        if out.exists():
            raise FileExistsError(out)
        stage.rename(out)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path, nargs='?', help='Каталог данных verify_pmc_blind.py вне репозитория')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--input', type=Path, help='Готовый NetCDF, без проверки SHA-256 исходных блоков')
    source.add_argument('--download', action='store_true', help='Загрузить недостающие блоки ARCO одного срока')
    parser.add_argument('--out', type=Path, help='Новый каталог, по умолчанию folder/diag_2023030812')
    parser.add_argument('--geodesic-background', action='store_true', help='Проверить также сферический фильтр')
    parser.add_argument('--no-plot', action='store_true', help='Пропустить график PNG')
    parser.add_argument('--self-test', action='store_true', help='Только аналитические тесты')
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if args.folder is None:
        parser.error('Укажите каталог данных.')
    folder = args.folder.expanduser().resolve()
    out = (args.out or folder/('diag_'+CASE)).expanduser().resolve()
    if out.exists():
        parser.error(f'Каталог уже существует, выберите новый путь --out для {out}.')
    path, provenance = obtain_input(folder, args.input, args.download)
    result = export(out, path, provenance, args.geodesic_background, not args.no_plot)
    print(json.dumps(safe(dict(output=str(out), distance_km=result['distance_to_manuscript_km'],
                               baseline=result['baseline'])), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
