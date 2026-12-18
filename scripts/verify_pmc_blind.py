#!/usr/bin/env python3
"""Сопоставление с девятью треками STARS и проверка воспроизводимости 12 сроков рукописи."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile

import numpy as np
import xarray as xr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if __package__:
    from . import fetch_pmc_real_case as arco
else:
    import fetch_pmc_real_case as arco
from arktika.geo import grid
from arktika.pmc_association import evaluate_blind_detection_metrics, _distance
from arktika.pmc_blind_service import run_blind
from arktika.reanalysis.catalog import request_plan
from arktika.reanalysis.worker import prepare
from arktika.workstation import Workstation

SHA = json.loads(Path(__file__).with_name("pmc_cases_sha256.json").read_text())
STARS_URL = "https://projects.met.no/stars/data/v3/PolarLow_tracks_North_2002_2011"
STARS_SHA = "5a712e5defa0ecb5251c3a35627aa86cef602bc4c0752e866f040db23a8d216b"
REFERENCE = {
    "2021122412": (69.52, 11.02), "2022012012": (72.85, 32.30),
    "2022101806": (76.16, 54.17), "2024011906": (66.78, 42.37),
    **{f"20230308{i*3:02d}": xy for i, xy in enumerate([
        (76.91, 17.43), (76.32, 17.60), (75.43, 20.50), (74.71, 22.07),
        (74.18, 22.56), (73.45, 23.27), (72.81, 24.65), (72.31, 28.07)])}
}


def verified(path, url, sha, download):
    if not path.exists() and download:
        print("Загрузка", path.name, flush=True, file=sys.stderr)
        tmp = path.with_suffix(".part")
        with arco.session() as client, client.get(url, stream=True, timeout=120) as response:
            response.raise_for_status()
            with tmp.open("wb") as out:
                for block in response.iter_content(2**20):
                    out.write(block)
                    if out.tell() > 160*2**20:
                        raise ValueError("Превышен объём блока.")
        if arco.sha256(tmp) != sha:
            raise ValueError("Изменён блок " + url)
        tmp.replace(path)
    if not path.is_file() or arco.sha256(path) != sha:
        raise ValueError("Нет проверенного файла " + str(path))
    return path


def make_inputs(folder, download, *, only_stamp=None, receipts=None):
    """Read only the declared ARCO arrays. Select 850 hPa, no spatial interpolation."""
    cases = {}
    for key in sorted(SHA):
        if key.startswith("u_component_of_wind/"):
            hour = int(key.split("/")[1].split(".")[0])
            instant = datetime(1900, 1, 1) + timedelta(hours=hour)
            if only_stamp is None or only_stamp == instant.isoformat()+"Z":
                cases[hour] = instant
    if not cases:
        raise ValueError("Срок отсутствует в перечне проверенных блоков ERA5.")
    upstream = folder / "upstream"
    upstream.mkdir(parents=True, exist_ok=True)
    meta_file = folder / "source_zmetadata.json"
    if download and not meta_file.exists():
        with arco.session() as client:
            response = client.get(arco.BASE+"/.zmetadata", timeout=60)
            response.raise_for_status()
            meta_file.write_bytes(response.content)
    meta = json.loads(meta_file.read_text())["metadata"]
    if (arco.attrs(meta, "time")["units"] != "hours since 1900-01-01 00:00:00"
            or arco.attrs(meta, "level")["units"] != "Hectopascal(hPa)"):
        raise ValueError("Изменились единицы координат ERA5.")

    def read(name, chunk):
        key = name+"/"+chunk
        sha = SHA[key] if key in SHA else arco.OBJECTS[name][2]
        path = upstream / (name+"__"+chunk+".bin")
        verified(path, arco.BASE+"/"+key, sha, download)
        if receipts is not None:
            receipts[key] = sha
        return arco.decode(folder, meta, name, chunk=chunk)

    lat = read("latitude","0")
    lon = (read("longitude","0")+180)%360-180
    levels = read("level","0")
    yi = np.flatnonzero((lat>=60)&(lat<=85))
    xi = np.flatnonzero((lon>=-25)&(lon<=70))
    xi = xi[np.argsort(lon[xi])]
    if len(yi)!=101 or len(xi)!=381 or (levels==850).sum()!=1:
        raise ValueError("Неожиданная сетка ERA5.")
    for hour, instant in cases.items():
        if read("time", str(hour//67706))[hour%67706] != hour:
            raise ValueError("Неверный срок.")
        fields = {}
        for name in ("u_component_of_wind","v_component_of_wind","mean_sea_level_pressure","land_sea_mask"):
            pressure = name in arco.PRESSURE
            chunk = str(hour) + (".0.0.0" if pressure else ".0.0")
            a = read(name,chunk)[0]
            attrs = arco.attrs(meta,name)
            if "scale_factor" in attrs or "add_offset" in attrs:
                raise ValueError("Изменилась упаковка ERA5.")
            if pressure:
                data = a[levels==850][:,yi][:,:,xi]
                dims = ("time","pressure_level","latitude","longitude")
            else:
                data = a[np.ix_(yi,xi)]
                dims = ("time","latitude","longitude")
            fields[name] = (dims,data[None,...].copy(),attrs)
            del a
        ds = xr.Dataset(fields,coords={"time":[instant],"pressure_level":("pressure_level",[850],{"units":"hPa"}),
                        "latitude":("latitude",lat[yi],arco.attrs(meta,"latitude")),
                        "longitude":("longitude",lon[xi],arco.attrs(meta,"longitude"))})
        path = folder / (instant.strftime("%Y%m%d%H")+".nc")
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            staged = Path(tmp) / path.name
            ds.to_netcdf(staged)
            staged.replace(path)
        yield instant.isoformat()+"Z",path


def prepare_frame(app, stamp, path):
    """Тот же импорт 850 гПа, давления и маски для одиночной проверки и серии."""
    context = {}
    for var in ("wind", "mslp", "lsm"):
        plan = request_plan(dict(source="era5", variable=var, level=850 if var == "wind" else None,
                                 time=stamp, area=arco.AREA))
        identity = plan["key"]
        prepare(dict(identity=identity, cache=str(app.field_cache), path=str(path), plan=plan), lambda _: None)
        if var == "wind":
            wind_id = identity
        else:
            context["msl" if var == "mslp" else var] = identity
    return wind_id, context


def target_grid():
    g = grid("barents", 512)
    return dict(crs=g["crs"], width=g["width"], height=g["height"], transform=list(g["transform"][:6]),
                resolution_x_m=g["transform"].a, resolution_y_m=-g["transform"].e)


def search(folder, download):
    with tempfile.TemporaryDirectory() as temp, closing(Workstation(Path(temp))) as app:
        app.fields_state()
        ids = dict(prepare_frame(app, stamp, path) for stamp, path in make_inputs(folder, download))
        return run_blind(app, dict(field_ids=list(ids), context_by_field=ids, target_grid=target_grid()))


def nearest_center(frame, xy, *, selected_only=False):
    """Сопоставление после поиска. Отсев до М01* не является проверкой радиуса."""
    rows = list(frame["candidates"])
    if not selected_only:
        # Старые кадры до 1.0.1 сохраняли center_sea при входе в _diagnose.
        rows.extend(c for c in frame["rejected"] if "radius_status" in c or "center_sea" in c or "alpha_min" in c)
    if not rows:
        return None, None
    d = _distance([xy], [(c["lat_deg"], c["lon_deg"]) for c in rows])[0]
    i = int(np.argmin(d))
    return rows[i], float(d[i])


def radius_report(frame, xy, *, selected_only=False):
    center, distance = nearest_center(frame, xy, selected_only=selected_only)
    if center is None:
        return None
    keys = ("lat_deg", "lon_deg", "reason", "radius_status", "alpha_min", "alpha_min_radius_km",
            "gamma_at_alpha_min_m2_s", "ring_mean_at_alpha_min_s1", "r_gamma_km")
    return dict(distance_km=distance, **{key: center.get(key) for key in keys})


def compare(series, path):
    frames = {f["valid_time"]:f for f in series["frames"]}
    # Freeze cases and reference times before inspecting detector results.
    truth = []
    by_track = {}
    for row in path.read_text().splitlines():
        cells = row.split()
        if len(cells) != 10 or not cells[0].isdigit():
            continue
        number = int(cells[0])
        t = datetime(*map(int,cells[1:6]))
        stamp = t.isoformat()+"Z"
        if number not in (1,5,6,9,10,11,13,15,16) or stamp not in frames or cells[8] != "0":
            continue
        group = by_track.setdefault(number, [])
        if len(group) < (5 if number == 1 else 3):
            point = (stamp,*map(float,cells[6:8]))
            group.append(point)
            truth.append(point)
    if len(truth)!=29:
        raise ValueError("Нет 29 синхронных точек STARS.")
    times = sorted({t for t,_,_ in truth})
    detections = [(t,c["lat_deg"],c["lon_deg"]) for t in times for c in frames[t]["candidates"]]
    def centers(tracks):
        return [(n["valid_time"], n["lat_deg"], n["lon_deg"]) for tr in tracks if tr["persistent"]
                for n in tr["nodes"] if n["valid_time"] in times]
    stats = {}
    for name, points in (("strict",detections),("persistent",centers(series["tracks"])),
                         ("exploratory",centers(series["seed_tracks"]))):
        result = evaluate_blind_detection_metrics(points, truth)
        matched = {(m["valid_time"].replace("+00:00","Z"),*m["observed"]) for m in result["matches"]}
        result["hits_by_track"] = {i:sum(pt in matched for pt in rows) for i, rows in by_track.items()}
        stats[name] = result
    details = []
    for date, xy in sorted(REFERENCE.items()):
        stamp = datetime.strptime(date,"%Y%m%d%H").isoformat()+"Z"
        f = frames[stamp]
        details.append(dict(time=stamp, reference=xy, nearest_evaluated=radius_report(f, xy),
                            nearest_selected=radius_report(f, xy, selected_only=True)))
    return dict(STARS=stats, manuscript=details,
                algorithm=series["frames"][0]["algorithm_id"],
                version=series["frames"][0]["algorithm_version"],
                stars_sha256=STARS_SHA, area=arco.AREA, tracking=series["tracking"],
                counts={t:f["candidate_count"] for t,f in frames.items()},
                persistent=[tr for tr in series["tracks"] if tr["persistent"]])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path,help="Отдельный рабочий каталог")
    parser.add_argument("--download",action="store_true",help="Получить недостающие блоки ERA5 и STARS, около 10 ГБ")
    args=parser.parse_args()
    series=search(args.folder,args.download)
    (args.folder/"blind.json").write_text(json.dumps(series,ensure_ascii=False,allow_nan=False))
    path=verified(args.folder/"stars.txt", STARS_URL, STARS_SHA, args.download)
    report=json.dumps(compare(series,path),ensure_ascii=False,allow_nan=False,indent=2)
    (args.folder/"comparison.json").write_text(report+"\n")
    print(report)
