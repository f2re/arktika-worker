"""Сопровождение кандидатов и независимое объектное сравнение на сфере."""
from collections import defaultdict
from datetime import datetime, timedelta
from math import atan2, degrees, hypot, isfinite

import numpy as np
from pyproj import Geod

EARTH = Geod(a=6371000, f=0)
MAX_SPEED_MS = 25.
MIN_DURATION_H = 6.
MAX_STEP_H = 3.


def _utc(stamp):
    if not isinstance(stamp, str):
        raise ValueError("Нужен срок UTC.")
    t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if t.utcoffset() != timedelta(0):
        raise ValueError("Нужен явный срок UTC.")
    return t


def _distance(points, targets):
    a, b = np.asarray(points, float), np.asarray(targets, float)
    lat, lon, lat2, lon2 = np.broadcast_arrays(a[:, 0, None], a[:, 1, None], b[:, 0], b[:, 1])
    x = np.sin(np.deg2rad(lat-lat2)/2)**2
    x += np.cos(np.deg2rad(lat))*np.cos(np.deg2rad(lat2))*np.sin(np.deg2rad(lon-lon2)/2)**2
    return 12742.*np.arcsin(np.sqrt(np.clip(x, 0, 1)))


def _pairs(cost, allowed):
    """Maximum cardinality, then minimum total cost. No greedy order bias."""
    from scipy.optimize import linear_sum_assignment
    n = min(cost.shape)
    if not n or not allowed.any():
        return []
    penalty = (n+1)*(1.+cost[allowed].max())
    rows, cols = linear_sum_assignment(np.where(allowed, cost, penalty))
    return [(int(i), int(j)) for i, j in zip(rows, cols) if allowed[i, j]]


def _forecast(candidate, seconds):
    u, v = candidate.get("steering_u_ms"), candidate.get("steering_v_ms")
    lat, lon = candidate["lat_deg"], candidate["lon_deg"]
    if u is None or v is None:
        return lat, lon
    lon, lat, _ = EARTH.fwd(lon, lat, degrees(atan2(u, v)), hypot(u, v)*seconds)
    return lat, lon


def link_blind_frames(frames, *, prefix="blind"):
    """Only adjacent delivered analyses; empty frames and gaps break a track."""
    tracks, active, previous, last = [], [], [], None
    for frame in frames:
        current = frame["candidates"]
        t = _utc(frame["valid_time"])
        seconds = (t-last).total_seconds() if last else None
        if last and seconds <= 0:
            raise ValueError("Сроки должны строго возрастать.")
        links = {}
        if previous and current and 3600 <= seconds <= MAX_STEP_H*3600:
            xy = [(c["lat_deg"], c["lon_deg"]) for c in current]
            d = _distance([(c["lat_deg"], c["lon_deg"]) for c in previous], xy)
            cost = _distance([_forecast(c, seconds) for c in previous], xy)
            allowed = d <= MAX_SPEED_MS*seconds/1000
            for i, j in _pairs(cost, allowed):
                links[j] = (active[i], {"distance_km": float(d[i,j]),
                                        "prediction_error_km": float(cost[i,j]),
                                        "ambiguous": bool(allowed[i].sum()>1 or allowed[:,j].sum()>1)})
        active = []
        for j, c in enumerate(current):
            if j in links:
                track, diagnostics = links[j]
            else:
                track = {"track_id": f"{prefix}-{len(tracks)+1:04d}", "nodes": []}
                tracks.append(track)
                diagnostics = {}
            node = {k: c[k] for k in ("lat_deg", "lon_deg", "candidate_id")}
            if "peak_pixel_rc" in c:
                node["peak_pixel_rc"] = c["peak_pixel_rc"]
            if "reason_label" in c:
                node["reason_label"] = c["reason_label"]
            node.update(diagnostics, valid_time=frame["valid_time"])
            track["nodes"].append(node)
            track["duration_h"] = (t-_utc(track["nodes"][0]["valid_time"])).total_seconds()/3600
            track["persistent"] = track["duration_h"] >= MIN_DURATION_H
            active.append(track)
        previous, last = current, t
    return tracks


def evaluate_blind_detection_metrics(detected_centers, satellite_truth, match_radius_km=150.,
                                     *, complete_coverage=False):
    """Inputs are (UTC, latitude, longitude). Only certify FP on exhaustive coverage."""
    if not isinstance(complete_coverage, bool):
        raise ValueError("Для полной разметки требуется явное логическое значение.")
    if not isfinite(match_radius_km) or not 0 < match_radius_km <= 20015:
        raise ValueError("Недопустимый радиус сопоставления.")
    groups = defaultdict(lambda: [[], []])
    for k, rows in enumerate((detected_centers, satellite_truth)):
        for stamp, lat, lon in rows:
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Недопустимые координаты.")
            groups[_utc(stamp)][k].append((lat, lon))
    matches, nd, nt = [], 0, 0
    for t, (c, obs) in sorted(groups.items()):
        nd += len(c)
        nt += len(obs)
        if c and obs:
            c.sort()
            obs.sort()
            d = _distance(c, obs)
            for i, j in _pairs(d, d <= match_radius_km):
                matches.append(dict(valid_time=t.isoformat(), detected=c[i], observed=obs[j],
                                    distance_km=float(d[i,j])))
    tp = len(matches)
    return dict(TP=tp, FP=nd-tp if complete_coverage else None, FN=nt-tp,
                unmatched_detections=nd-tp, match_radius_km=match_radius_km,
                POD=tp/nt if nt else None, FAR=(nd-tp)/nd if complete_coverage and nd else None,
                CSI=tp/(nt+nd-tp) if complete_coverage and nt+nd-tp else None,
                mean_loc_error_km=sum(m["distance_km"] for m in matches)/tp if tp else None,
                complete_coverage=complete_coverage, matches=matches)


def seed_frames(frames):
    """Marine B0* centers before the radius filter. No use of reference tracks."""
    for frame in frames:
        centers = []
        raw = frame["candidates"] + frame["rejected"]
        for c in sorted(raw, key=lambda item: -item["rc_peak_s1"]):
            if c.get("center_sea") is not True or "steering_u_ms" not in c:
                continue
            point = (c["lat_deg"], c["lon_deg"])
            others = [(r["lat_deg"], r["lon_deg"]) for r in centers]
            if others and _distance([point], others).min() < frame["parameters"]["min_separation_km"]:
                continue
            centers.append(dict(c, candidate_id=f"seed-{len(centers)+1:04d}"))
        yield {"valid_time":frame["valid_time"], "candidates":centers}
