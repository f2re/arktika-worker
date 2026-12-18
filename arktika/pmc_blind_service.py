"""Слепой поиск по проверенным локальным полям. Наблюдения сюда не поступают."""
from __future__ import annotations

import hashlib
import threading

import numpy as np
from pyproj import Transformer

from .download import digest
from .pmc_archive_run import validate_grid
from .pmc_association import MAX_SPEED_MS, MAX_STEP_H, MIN_DURATION_H, link_blind_frames, seed_frames
from .reanalysis.normalize import CF_NAMES, CF_UNITS

# The local HTTP server is threaded. Do not open several netCDF4 files concurrently.
_READ = threading.RLock()


def _context(app, field_id, variable, wind, lat, lon):
    import xarray as xr
    meta = app.field(field_id)
    if (meta.get("variable") != variable or meta.get("level") is not None
            or meta.get("source") != wind["source"] or meta.get("time") != wind["valid_time"]
            or meta.get("time_kind") != "instantaneous_analysis" or meta.get("difference_of")):
        raise ValueError("Поле среды не совпадает с ветром по источнику, типу или сроку.")
    path = app.field_cache / field_id / "field.nc"
    with xr.open_dataset(path) as ds:
        time = ds.coords.get("time")
        a = ds.get("value")
        if (a is None or time is None or time.ndim != 0 or time.dtype.kind != "M"
                or time.values != np.datetime64(wind["valid_time"].removesuffix("Z"))
                or ds.attrs.get("geolocation_crs") != "EPSG:4326"
                or ds.attrs.get("source") != wind["source"] or ds.attrs.get("variable") != variable
                or ds.attrs.get("time_kind") != "instantaneous_analysis" or ds.attrs.get("difference_of")
                or "pressure_level" in ds.coords or a.attrs.get("units") != CF_UNITS[variable]
                or a.attrs.get("standard_name") != CF_NAMES[variable]):
            raise ValueError("Не подтверждены срок, единицы и происхождение поля среды.")
        for name, coord, unit in (("latitude",lat,"degrees_north"), ("longitude",lon,"degrees_east")):
            x = ds.coords.get(name)
            if (x is None or x.dims != a.dims or x.attrs.get("units") != unit
                    or x.attrs.get("standard_name") != name or not np.array_equal(coord, x.values)):
                raise ValueError("Нужна одна и та же исходная сетка ветра и полей среды.")
        values = a.values.astype(float)
    if digest(path) != meta["sha256"]:
        raise ValueError("Поле среды изменилось во время чтения.")
    return values, meta["sha256"]


def _frame(app, identity, context, grid, *, diagnostics=None):
    from .pmc_blind import detect_blind
    if not isinstance(context, dict) or set(context) - {"msl", "lsm"}:
        raise ValueError("В context_ids допустимы только msl и lsm.")
    extra, hashes = {}, {}
    with _READ:
        field, u, v, lat, lon = app._verified_pmc_wind(identity)
        wind = field["passport"]
        for key, field_id in context.items():
            values, hashes[key] = _context(app, field_id, "mslp" if key == "msl" else key, wind, lat, lon)
            if key == "lsm":
                extra["lsm"] = values/100
            else:
                extra["msl_hpa"] = values

    project = Transformer.from_crs(4326, grid["crs"], always_xy=True)
    dx, _, west, _, dy, north = grid["transform"]
    x, y = project.transform(lon, lat)
    inside = ((x >= west) & (x < west + grid["width"]*dx) &
              (y <= north) & (y > north + grid["height"]*dy))
    result = detect_blind(u, v, lat, lon, domain_mask=inside, diagnostics=diagnostics, **extra)
    for c in result["candidates"] + result["rejected"]:
        px, py = project.transform(c["lon_deg"], c["lat_deg"], errcheck=True)
        c["peak_xy_m"] = [px, py]
        c["peak_pixel_rc"] = [(py-north)/dy-.5, (px-west)/dx-.5]
    coverage = {"valid_cells": result["valid_cells"], "domain_cells": result["domain_cells"]}
    coords = hashlib.sha256()
    for a in (lat, lon):
        coords.update(np.ascontiguousarray(a, dtype="<f8").tobytes())
    native = {"shape": list(u.shape), "coordinates_sha256": coords.hexdigest(), "crs": "EPSG:4326"}
    passport = {k: result[k] for k in ("algorithm_id", "algorithm_version", "parameters", "limitations")}
    passport.update(source=wind["source"], valid_time=wind["valid_time"], native_grid=native,
                    target_grid=grid, context_sha256=hashes, wind_sha256=wind["claimed_source_file_sha256"],
                    nodata="missing", units={"rc_peak_s1":"s-1", "r_gamma_km":"km", "pi_p_hpa":"hPa",
                                            "lat_deg":"degrees_north", "lon_deg":"degrees_east",
                                            "alpha_min":"1", "alpha_min_radius_km":"km",
                                            "gamma_at_alpha_min_m2_s":"m2 s-1", "ring_mean_at_alpha_min_s1":"s-1"})
    result.update(status="completed", field_id=identity, source=wind["source"], valid_time=wind["valid_time"],
                  context_ids=context, grid=grid, field_passport=wind, detector_passport=passport,
                  input_coverage=coverage, satellite_comparison={"status": "not_evaluated"})
    return result


def run_blind(app, data, *, diagnostics=None):
    """One native field or a chronological same-source series, no supplied centers."""
    if not isinstance(data, dict):
        raise ValueError("Нужен объект параметров поиска.")
    grid = validate_grid(data.get("target_grid"))
    if "field_id" in data and not set(data)-{"field_id","target_grid","context_ids"}:
        return _frame(app, data["field_id"], data.get("context_ids", {}), grid, diagnostics=diagnostics)
    if diagnostics is not None:
        raise ValueError("Промежуточные поля доступны только для одиночного срока.")
    ids = data.get("field_ids")
    context = data.get("context_by_field", {})
    if (set(data)-{"field_ids","target_grid","context_by_field"} or not isinstance(ids, list)
            or not 1 <= len(ids) <= 48 or not all(isinstance(i,str) for i in ids)
            or len(set(ids)) != len(ids) or not isinstance(context,dict) or set(context)-set(ids)):
        raise ValueError("Нужны 1–48 разных полей ветра и соответствующие поля среды.")
    frames = []
    for identity in ids:
        f = _frame(app, identity, context.get(identity, {}), grid)
        if frames and (frames[0]["source"] != f["source"] or
                       frames[0]["detector_passport"]["native_grid"] != f["detector_passport"]["native_grid"]):
            raise ValueError("В серии должны совпадать источник и сетка.")
        frames.append(f)
    frames.sort(key=lambda f: f["valid_time"])
    tracks = link_blind_frames(frames)
    exploratory = link_blind_frames(seed_frames(frames), prefix="seed")
    return dict(status="completed", maturity="experimental", frames=frames, tracks=tracks,
                seed_unavailable_times=[f["valid_time"] for f in frames if not f["surface_mask_used"]],
                seed_tracks=[tr for tr in exploratory if tr["persistent"]],
                persistent_count=sum(t["persistent"] for t in tracks),
                tracking=dict(algorithm_version="1.0.0", max_track_speed_ms=MAX_SPEED_MS,
                              max_step_h=MAX_STEP_H, min_track_duration_h=MIN_DURATION_H,
                              method="one_to_one_steering_prediction"))
