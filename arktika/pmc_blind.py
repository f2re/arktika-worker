"""Экспериментальный поиск кандидатов ПМЦ без спутникового целеуказания.

На вход подаются уже аттестованные географические компоненты ветра 850 гПа
(м/с) одного срока. Привязку полей к сетке, времени и источнику проверяет
вызывающий код. Численные соглашения приведены в docs/PMC_BLIND_METHOD.md.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from numbers import Real

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

from .pmc_vorticity import EARTH_RADIUS_M, _coordinates

ALGORITHM_ID = "arktika.experimental_blind_pmc"
ALGORITHM_VERSION = "1.0.1"
R_KM = EARTH_RADIUS_M / 1000
OMEGA_E = 7.2921e-5
REJECTION_LABELS = {
    "nearby_peak": "Соседний максимум сильнее или равен",
    "open_core": "Ядро обрезано краем данных или пропусками",
    "outside_domain": "Уточнённый центр за границей области",
    "insufficient_coverage": "Неполное покрытие для расчёта радиуса или концентрации",
    "underresolved": "Недостаточно узлов в ядре",
    "no_crossing": "Нет спада показателя циркуляции до порога",
    "no_positive_circulation": "Нет положительной циркуляции для расчёта α",
    "radius": "Радиус вне мезомасштабного диапазона",
    "land": "Центр на суше или нет морской части ядра",
    "unknown_surface": "Недостаточно данных маски суши",
    "shape": "Слишком вытянутое ядро",
    "concentration": "Низкая концентрация завихрённости",
}


@dataclass(frozen=True)
class BlindDetectorConfig:
    sigma_meso_km: float = 30.0
    sigma_syn_vort_km: float = 250.0
    sigma_syn_pres_km: float = 250.0
    rc_seed_min_s1: float = 2.5e-5
    cluster_rel_thresh: float = 0.45
    min_separation_km: float = 150.0
    alpha_crit: float = 0.35
    r_core_min_km: float = 40.0
    r_core_max_km: float = 250.0
    q_min_wave: float = 0.25
    k_min_conc: float = 1.6
    orog_slope_scale_m: float = 300.0
    k_radius_km: float = 250.0

    def __post_init__(self):
        if (any(isinstance(v, bool) or not isinstance(v, Real) or not np.isfinite(v)
                or v <= 0 for v in asdict(self).values())
                or self.cluster_rel_thresh >= 1 or self.q_min_wave > 1 or self.alpha_crit >= 2
                or self.k_min_conc < 1 or not 20 <= self.r_core_min_km < self.r_core_max_km <= 350
                or max(self.sigma_syn_vort_km, self.sigma_syn_pres_km,
                       self.sigma_meso_km, self.k_radius_km) > 1000):
            raise ValueError("Недопустимые параметры слепого поиска.")


def _field(values, shape=None):
    arr = np.ma.asarray(values, dtype=float).filled(np.nan)
    if arr.ndim != 2 or min(arr.shape) < 3 or (shape is not None and arr.shape != shape):
        raise ValueError("Требуются двумерные поля на одной сетке размером не менее 3×3.")
    if np.isinf(arr).any():
        raise ValueError("Бесконечные значения полей недопустимы.")
    return arr


def _mesh(latitude, longitude, shape):
    phi, lam, grid_type = _coordinates(latitude, longitude, shape)
    if grid_type != "regular_latitude_longitude":
        raise ValueError("Слепой поиск требует регулярную сетку широты и долготы.")
    if np.ptp(lam[0]) >= 2 * np.pi - 1e-9:
        raise ValueError("Сетка содержит повторный оборот по долготе.")
    return phi, lam


def _gradient(field, phi, lam):
    dy, dx = np.gradient(field, phi[:, 0], lam[0], edge_order=2)
    dx /= EARTH_RADIUS_M * np.cos(phi)
    dy /= EARTH_RADIUS_M
    dx[~np.isfinite(field)] = dy[~np.isfinite(field)] = np.nan
    return dx, dy


def _kinematics(u, v, phi, lam):
    ux, uy = _gradient(u, phi, lam)
    vx, vy = _gradient(v, phi, lam)
    ux -= v * np.tan(phi) / EARTH_RADIUS_M
    vx += u * np.tan(phi) / EARTH_RADIUS_M
    area = (EARTH_RADIUS_M ** 2 * np.cos(phi) * np.abs(np.gradient(phi[:, 0]))[:, None]
            * np.abs(np.gradient(lam[0]))[None, :])
    support = np.isfinite(ux + uy + vx + vy)
    return tuple(np.where(support, x, np.nan) for x in (vx - uy, ux + vy, ux - vy, vx + uy)) + (area,)


def spherical_kinematics_850(u, v, lat_deg_1d, lon_deg_1d):
    """Возвращает ζ, δ, полную деформацию в с⁻¹ и площадь ячейки в м²."""
    u = _field(u)
    phi, lam = _mesh(lat_deg_1d, lon_deg_1d, u.shape)
    zeta, delta, stretch, shear, area = _kinematics(u, _field(v, u.shape), phi, lam)
    return zeta, delta, np.hypot(stretch, shear), area


def build_soft_coastal_orographic_mask(is_sea, dem_mean_m, cfg):
    """Доля моря 0…1, высота в метрах. Пропуск маски остаётся неизвестным."""
    sea = np.ma.asarray(is_sea, dtype=float).filled(np.nan)
    if np.any((sea < 0) | (sea > 1)):
        raise ValueError("Доля моря должна принадлежать интервалу от нуля до единицы.")
    land_weight = 0.25
    if dem_mean_m is not None:
        height = np.ma.asarray(dem_mean_m, dtype=float).filled(np.nan)
        if height.shape != sea.shape or np.isinf(height).any():
            raise ValueError("Рельеф должен соответствовать сетке маски суши.")
        land_weight *= np.exp(-(np.maximum(height, 0) / cfg.orog_slope_scale_m) ** 2)
    return np.where(np.isfinite(sea), np.where(sea > 0.5, 1.0, land_weight), np.nan)


def _smooth(field, phi, lam, sigma_km):
    """Раздельный фильтр вдоль параллелей и меридианов, без заполнения пропусков."""
    valid = np.isfinite(field)
    data = np.stack((np.where(valid, field, 0), valid.astype(float)))
    dy = abs(phi[1, 0] - phi[0, 0]) * R_KM
    dx = abs(lam[0, 1] - lam[0, 0]) * R_KM * np.cos(phi[:, 0])
    if max(sigma_km / dy, sigma_km / dx.min()) > 4096:
        raise ValueError("Шаг сетки слишком мал для используемого гауссова фильтра.")
    for row, step in enumerate(dx):
        data[:, row] = ndimage.gaussian_filter1d(
            data[:, row], sigma_km / step, axis=-1, mode="constant", truncate=3)
    total, support = ndimage.gaussian_filter1d(
        data, sigma_km / dy, axis=1, mode="constant", truncate=3)
    return np.divide(total, support, out=np.full_like(total, np.nan), where=valid & (support > 0))


def _xyz(phi, lam):
    return np.stack((np.cos(phi) * np.cos(lam), np.cos(phi) * np.sin(lam), np.sin(phi)), axis=-1)


def _chord(km):
    return 2 * np.sin(km / (2 * R_KM))


def _local_xy(phi, lam, lat, lon):
    """Азимутальная равнопромежуточная проекция на сфере, километры."""
    east = np.cos(phi) * np.sin(lam - lon)
    north = np.cos(lat) * np.sin(phi) - np.sin(lat) * np.cos(phi) * np.cos(lam - lon)
    dot = np.sin(phi) * np.sin(lat) + np.cos(phi) * np.cos(lat) * np.cos(lam - lon)
    angle = np.arctan2(np.hypot(east, north), dot)
    scale = R_KM / np.sinc(angle / np.pi)
    return scale * east, scale * north, angle * R_KM


def _radius(r, q, area, alpha_crit, out):
    # Первое пересечение сверху вниз. Не интерполируем через пропуски.
    previous = None
    evaluated = False
    for radius in range(20, 351, 15):
        disk = r <= radius
        ring = np.abs(r - radius) <= 12
        if (not np.isfinite(q[disk | ring]).all()
                or area[disk].sum() < 0.80 * np.pi * radius ** 2 * 1e6
                or area[ring].sum() < 0.70 * 2 * np.pi * radius * 24 * 1e6):
            if radius <= 50:  # На крупном шаге первые кольца могут не разрешаться.
                previous = None
                continue
            return None, "insufficient_coverage"
        gamma = np.dot(q[disk], area[disk])
        if gamma <= 0:
            previous = None
            continue
        evaluated = True
        ring_mean = np.average(q[ring], weights=area[ring])
        alpha = 2 * np.pi * (radius * 1000) ** 2 * ring_mean / gamma
        if alpha < out.get("alpha_min", np.inf):
            out.update(alpha_min=float(alpha), alpha_min_radius_km=radius,
                       gamma_at_alpha_min_m2_s=float(gamma), ring_mean_at_alpha_min_s1=float(ring_mean))
        if previous is not None and previous > alpha_crit >= alpha:
            return float(radius - 15 + 15 * (previous - alpha_crit) / (previous - alpha)), None
        previous = alpha
    return None, "no_crossing" if evaluated else "no_positive_circulation"


def _ellipse(x, y, q, area, core):
    w = q[core] * area[core]
    if np.count_nonzero(w) < 6:
        return None
    coords = np.stack((x[core], y[core]))
    coords -= np.average(coords, axis=1, weights=w)[:, None]
    cov = (coords * w) @ coords.T / w.sum()
    minor, major = np.maximum(np.linalg.eigvalsh(cov), 0)
    if major <= 0:
        return None
    return cov, float(2 * np.sqrt(major)), float(2 * np.sqrt(minor)), float(4 * major * minor / (major + minor) ** 2)


def _pressure(r, q, depression, area, radius):
    out = dict(pi_zeta_s1=None, pi_p_hpa=None, iou_mean=None, s_top=None)
    top = max(1.5 * radius, 180)
    disk = r <= top
    ring = disk & (r > 0.65 * top)
    if area[disk].sum() < 0.95 * np.pi * top ** 2 * 1e6 or not np.isfinite(q[disk]).all():
        return out
    q_base = np.median(q[ring])
    out["pi_zeta_s1"] = z_amp = float(q[disk].max() - q_base)
    if depression is None or not np.isfinite(depression[disk]).all():
        return out
    p_base = np.median(depression[ring])
    out["pi_p_hpa"] = p_amp = float(depression[disk].max() - p_base)
    if p_amp <= 0 or z_amp <= 0:
        out["s_top"] = 0.0
        return out
    overlaps = []
    for level in np.linspace(0.10, 0.85, 16):
        a = disk & (q >= q_base + level * z_amp)
        b = disk & (depression >= p_base + level * p_amp)
        overlaps.append(area[a & b].sum() / area[a | b].sum())
    out["iou_mean"] = float(np.mean(overlaps))
    out["s_top"] = min(z_amp / 2e-5, p_amp) * out["iou_mean"]
    return out


def _budget(q, area, tendency):
    """Формулы (13) и (15) на одном фиксированном диске."""
    m1 = np.dot(q, area)
    m2 = np.dot(q ** 2, area)
    if m1 <= 0 or m2 <= 0:
        return None, None
    k = float(area.sum() * m2 / m1 ** 2)
    if not np.isfinite(tendency).all():
        return k, None
    # Производная положительной части при замороженном фоне, в нуле принята равной нулю.
    active = np.where(q > 0, tendency, 0)
    return k, float(2 * (np.dot(q * active, area) / m2 - np.dot(active, area) / m1))


def _phase(rate, q, s_top, marine):
    if rate is None:
        return "Темп концентрации не определён"
    if rate > 0.025:
        if q < 0.55:
            return "Концентрация вытянутого ядра"
        if s_top is None:
            return "Концентрация ядра"
        if s_top < 0.10:
            return "Концентрация со слабой барической связью"
        return "Концентрация с барической связью"
    if rate < -0.025:
        if marine == "coast":
            return "Расплывание у берега"
        return "Расплывание вытянутого ядра" if q < 0.70 else "Расплывание ядра"
    return "Квазистационарная концентрация"


def _diagnose(out, *, lat, lon, points, center_land, fields, cfg):
    """Дополняет паспорт локальной диагностикой и возвращает основание отсева."""
    phi, lam, area, q, zeta, delta, stretch, shear, zx, zy, u, v, lsm, dep = (
        None if field is None else field.ravel()[points] for field in fields)
    x, y, r = _local_xy(phi, lam, lat, lon)
    # Сохраняем поисковый центр до проверки радиуса для разбора пропусков.
    disk = r <= cfg.k_radius_km
    out["center_sea"] = None if center_land is None or not np.isfinite(center_land) else bool(center_land < 0.5)
    if (area[disk].sum() >= 0.95 * np.pi * cfg.k_radius_km ** 2 * 1e6
            and np.isfinite(q[disk]).all()):
        out["steering_u_ms"] = float(np.average(u[disk], weights=area[disk]))
        out["steering_v_ms"] = float(np.average(v[disk], weights=area[disk]))
    radius, reason = _radius(r, q, area, cfg.alpha_crit, out)
    # Позднейший отсев (например, из-за покрытия диска K) не меняет результат М01*.
    out["radius_status"] = reason or "crossing"
    if reason:
        return reason
    out["r_gamma_km"] = radius
    if not cfg.r_core_min_km <= radius <= cfg.r_core_max_km:
        return "radius"

    core = r <= radius
    disk = r <= cfg.k_radius_km
    # Площадь заданного диска не должна подменяться площадью доступной полосы.
    if (not np.isfinite(q[disk | core]).all()
            or area[disk].sum() < 0.95 * np.pi * cfg.k_radius_km ** 2 * 1e6):
        return "insufficient_coverage"
    mean_zeta = float(np.average(zeta[core], weights=area[core]))
    out.update(marine_status="unknown", core_mean_zeta_s1=mean_zeta,
               cyclonic_disk_mean=mean_zeta > 0)

    if lsm is not None:
        if not np.isfinite(center_land) or not np.isfinite(lsm[core]).all():
            return "unknown_surface"
        out["land_fraction"] = float(np.average(lsm[core], weights=area[core]))
        if center_land >= 0.5 or out["land_fraction"] >= 0.5:
            return "land"
        out["marine_status"] = "coast" if np.any(lsm[core] >= 0.5) else "sea"

    ellipse = _ellipse(x, y, q, area, core)
    if ellipse is None:
        return "underresolved"
    cov, a, b, roundness = ellipse
    out.update(a_km=a, b_km=b, roundness_q=roundness)
    if roundness < cfg.q_min_wave:
        return "shape"
    us, vs = out["steering_u_ms"], out["steering_v_ms"]
    f0 = 2 * OMEGA_E * np.sin(lat)
    f = 2 * OMEGA_E * np.sin(phi[disk])
    beta = 2 * OMEGA_E * np.cos(phi[disk]) / EARTH_RADIUS_M
    tendency = (-(u[disk] - us) * zx[disk] - (v[disk] - vs) * zy[disk]
                - beta * v[disk] - (zeta[disk] + f) * delta[disk])
    k, gamma = _budget(q[disk], area[disk], tendency)
    out.update(conc_k=k, steering_u_ms=us, steering_v_ms=vs)
    if k is None or k < cfg.k_min_conc:
        return "concentration"
    rate = None if gamma is None else float(gamma / f0)
    out.update(gamma_k_norm=rate, gamma_def_norm=None, sigma_ext=None)
    ring = (r >= radius) & (r <= 1.8 * radius)
    theoretical = np.pi * radius ** 2 * (1.8 ** 2 - 1) * 1e6
    if area[ring].sum() >= 0.90 * theoretical and np.isfinite(zeta[ring]).all():
        ext_d = np.average(np.hypot(stretch[ring], shear[ring]), weights=area[ring])
        if mean_zeta > 0:
            out["sigma_ext"] = float(ext_d / mean_zeta)
        # Параллельный перенос компонент девиатора в базис центра по дуге большого круга.
        dl = lam[ring] - lon
        bearing = np.arctan2(x[ring], y[ring])
        reverse = np.arctan2(-np.cos(lat) * np.sin(dl),
                             np.cos(phi[ring]) * np.sin(lat)
                             - np.sin(phi[ring]) * np.cos(lat) * np.cos(dl))
        rotated = (stretch[ring] + 1j * shear[ring]) * np.exp(2j * (reverse - bearing))
        ext = np.average(rotated, weights=area[ring])
        dev = 0.5 * np.array([[ext.real, ext.imag], [ext.imag, -ext.real]])
        out["gamma_def_norm"] = float(-4 * np.trace(dev @ cov) / np.trace(cov) / f0)
    out.update(_pressure(r, q, dep, area, radius))
    out["phase_label"] = _phase(rate, roundness, out["s_top"], out["marine_status"])
    return None


def _centers(rc, area, phi, lam, domain, cfg):
    """Детерминированные максимумы и центры тяжести областей чистого вращения."""
    valid = np.isfinite(rc)
    work = np.where(valid, rc, -np.inf)
    maxima = domain & (work >= cfg.rc_seed_min_s1) & (work == ndimage.maximum_filter(work, 3))
    labels, count = ndimage.label(maxima, structure=np.ones((3, 3)))
    if not count:
        return
    if count > 4096:
        raise ValueError("Слишком много максимумов. Разделите область расчёта на части с перекрытием.")
    peaks = ndimage.maximum_position(work, labels, np.arange(1, count + 1))
    open_border = ~ndimage.binary_erosion(valid, structure=np.ones((3, 3)))
    kept = []
    for peak in sorted(peaks, key=lambda p: -work[p]):
        lat, lon = phi[peak], lam[peak]
        value = float(work[peak])
        xyz = _xyz(lat, lon)
        if kept and np.any(np.linalg.norm(np.asarray(kept) - xyz, axis=-1) < _chord(cfg.min_separation_km)):
            yield lat, lon, value, "nearby_peak"
            continue
        kept.append(xyz)
        parts, _ = ndimage.label(work >= cfg.cluster_rel_thresh * value, structure=np.ones((3, 3)))
        core = parts == parts[peak]
        if (core & open_border).any():
            yield lat, lon, value, "open_core"
            continue
        weights = area[core] * work[core]
        yield np.average(phi[core], weights=weights), np.average(lam[core], weights=weights), value, None


def detect_blind(u, v, latitude, longitude, *, msl_hpa=None, lsm=None, dem_m=None,
                 config=None, domain_mask=None, diagnostics=None):
    """Поиск на исходной сетке, без известных координат и масок наблюдений.

    Все массивы, кроме осей координат, должны иметь одну размерность (y,x).
    lsm — доля суши (0…1), dem_m — рельеф в метрах, msl_hpa — давление в гПа.
    Маска области задаёт допустимые центры, окрестности берутся со всей сетки.
    diagnostics — необязательный выходной словарь для локальной проверки одного
    кадра. Не входит в результат API и не задаёт параметры или центры поиска.
    """
    cfg = BlindDetectorConfig(**(config or {})) if isinstance(config, dict) or config is None else config
    if not isinstance(cfg, BlindDetectorConfig):
        raise ValueError("Недопустимый тип настроек слепого поиска.")
    u = _field(u)
    v = _field(v, u.shape)
    phi, lam = _mesh(latitude, longitude, u.shape)
    if (phi <= 0).any():
        raise ValueError("Слепой поиск настроен для Северного полушария.")
    if domain_mask is None:
        domain = np.ones(u.shape, dtype=bool)
    else:
        raw = np.ma.asarray(domain_mask)
        if (raw.shape != u.shape or raw.dtype.kind not in "biu" or np.ma.getmaskarray(raw).any()
                or not np.isin(raw, (0, 1)).all() or not raw.any()):
            raise ValueError("Нужна непустая двоичная маска области поиска на сетке ветра.")
        domain = np.asarray(raw, dtype=bool)
    zeta, delta, stretch, shear, area = _kinematics(u, v, phi, lam)
    zx, zy = _gradient(zeta, phi, lam)
    limitations = [
        "Результат отбора представляет собой гипотезу о ПМЦ. Не проверены облачная структура, лёд и неустойчивость.",
        "Односрочный бюджет концентрации приближённый. Фаза не определяет штормовую интенсивность или прогноз.",
        "Несколько максимумов в одной связной области могут дать общий центр и пропуск соседнего вихря.",
        "Фон на краях сетки вычислен с нормировкой по доступным узлам. Край по долготе не замыкается.",
    ]
    rc_raw = np.maximum(zeta - np.hypot(stretch, shear), 0)
    if lsm is None:
        if dem_m is not None:
            raise ValueError("Для применения рельефа нужна доля суши.")
        limitations.append("Нет доли суши. Морское положение и береговое влияние не проверены.")
    else:
        lsm = _field(lsm, u.shape)
        if dem_m is None:
            limitations.append("Нет рельефа. Вес суши 0,25 без поправки на высоту.")
        rc_raw *= build_soft_coastal_orographic_mask(1 - lsm, dem_m, cfg)
    rc = _smooth(rc_raw, phi, lam, cfg.sigma_meso_km)
    if not np.any(np.isfinite(rc) & domain):
        raise ValueError("В выбранной области нет узлов с пригодной кинематикой и маской.")
    background = _smooth(zeta, phi, lam, cfg.sigma_syn_vort_km)
    q = np.maximum(zeta - background, 0)
    dep = pressure = pressure_background = None
    if msl_hpa is not None:
        pressure = _field(msl_hpa, u.shape)
        if np.any((pressure < 500) | (pressure > 1200)):
            raise ValueError("Ожидается приведённое давление в гПа.")
        pressure_background = _smooth(pressure, phi, lam, cfg.sigma_syn_pres_km)
        dep = np.maximum(pressure_background - pressure, 0)
    else:
        limitations.append("Нет давления на уровне моря. Барическая связь не оценена.")
    if diagnostics is not None:
        diagnostics.update(phi=phi, lam=lam, area=area, u=u, v=v, zeta=zeta, delta=delta,
                           stretch=stretch, shear=shear, zx=zx, zy=zy, domain=domain, lsm=lsm,
                           rc_raw=rc_raw, rc=rc, background=background, q=q, pressure=pressure,
                           pressure_background=pressure_background, dep=dep, centers={})
    del background, pressure_background
    tree = cKDTree(_xyz(phi, lam).reshape(-1, 3))
    fields = (phi, lam, area, q, zeta, delta, stretch, shear, zx, zy, u, v, lsm, dep)
    accepted, rejected, positions = [], [], []
    for lat, lon, peak, reason in _centers(rc, area, phi, lam, domain, cfg):
        rec = dict(lat_deg=float(np.rad2deg(lat)), lon_deg=float((np.rad2deg(lon) + 180) % 360 - 180),
                   rc_peak_s1=peak)
        xyz = _xyz(lat, lon)
        if not reason:
            nearest = tree.query(xyz)[1]
            if not domain.ravel()[nearest]:
                reason = "outside_domain"
            elif positions and np.any(np.linalg.norm(np.asarray(positions) - xyz, axis=-1) < _chord(cfg.min_separation_km)):
                reason = "nearby_peak"
            else:
                points = tree.query_ball_point(xyz, _chord(max(1.8 * cfg.r_core_max_km, cfg.k_radius_km, 362)))
                if diagnostics is not None:
                    # Сохраняем углы до перевода в градусы и порядок суммирования.
                    diagnostics["centers"][rec["lat_deg"], rec["lon_deg"]] = (lat, lon, points)
                reason = _diagnose(rec, lat=lat, lon=lon, points=points, fields=fields, cfg=cfg,
                                   center_land=None if lsm is None else lsm.ravel()[nearest])
        if reason:
            rejected.append(dict(rec, reason=reason, reason_label=REJECTION_LABELS[reason]))
        else:
            positions.append(xyz)
            accepted.append(dict(rec, candidate_id=f"blind-{len(accepted) + 1:04d}",
                                 classification="candidate", confirmation_status="not_confirmed"))
    if any(not c["cyclonic_disk_mean"] for c in accepted):
        limitations.append("У части ядер средняя знаковая завихрённость неположительна. Возможен ложный кандидат на фоне сдвига.")
    return {
        "algorithm_id": ALGORITHM_ID, "algorithm_version": ALGORITHM_VERSION, "maturity": "experimental",
        "parameters": asdict(cfg), "candidate_count": len(accepted), "candidates": accepted,
        "rejected_count": len(rejected), "rejected": rejected, "rejection_labels": dict(REJECTION_LABELS),
        "rejection_counts": dict(Counter(r["reason"] for r in rejected)), "limitations": limitations,
        "valid_cells": int(np.count_nonzero(np.isfinite(rc) & domain)),
        "domain_cells": int(domain.sum()), "surface_mask_used": lsm is not None,
        "dem_used": dem_m is not None, "pressure_supplied": msl_hpa is not None,
    }
