"""Quickest walking route between GPX waypoints over a LiDAR elevation GeoTIFF.

Finds the minimum-travel-time path between every pair of waypoints over a
corridor of the DTM using Tobler's hiking function, and writes a new GPX with
the original waypoints plus one track per pair. Each pair is routed in its
uphill direction (lower waypoint to higher), since that is the way a path is
most likely to be trodden in.
"""
import itertools
import math
import warnings

import gpxpy
import gpxpy.gpx
import numpy as np
import rasterio
from affine import Affine
from rasterio.errors import WindowError
from rasterio.warp import transform as warp_transform
from rasterio.windows import Window, from_bounds
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import dijkstra



class _Transformer:
    """(x, y) -> (x, y) coordinate transform using rasterio's bundled PROJ.

    Uses rasterio rather than pyproj so a frozen build only ships one copy of
    libproj (the two wheels' copies clash when bundled together).
    """

    def __init__(self, src_crs, dst_crs):
        self.src_crs, self.dst_crs = src_crs, dst_crs

    def transform(self, x, y):
        xs, ys = warp_transform(self.src_crs, self.dst_crs, [x], [y])
        return xs[0], ys[0]


to_osgb = _Transformer("EPSG:4326", "EPSG:27700")
to_wgs = _Transformer("EPSG:27700", "EPSG:4326")

# 8 compass moves plus the 8 knight's moves, so paths aren't forced onto
# multiples of 45 degrees.
OFFSETS = [
    (dr, dc)
    for dr in range(-2, 3)
    for dc in range(-2, 3)
    if (dr, dc) != (0, 0) and math.gcd(abs(dr), abs(dc)) == 1
]


def tobler_speed_ms(s):
    """Walking speed in m/s for a gradient s (rise over run, signed)."""
    return 6.0 * np.exp(-3.5 * np.abs(s + 0.05)) / 3.6


def block_mean(z, f):
    """Average f x f blocks, ignoring NaNs, so 1m noise doesn't read as slope."""
    if f <= 1:
        return z
    h, w = (z.shape[0] // f) * f, (z.shape[1] // f) * f
    blocks = z[:h, :w].reshape(h // f, f, w // f, f)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        return np.nanmean(blocks, axis=(1, 3))


def build_graph(z, cell, steep_limit, off_path):
    rows, cols = z.shape
    ids = np.arange(rows * cols).reshape(rows, cols)
    limit = math.tan(math.radians(steep_limit))
    src_all, dst_all, w_all = [], [], []
    for dr, dc in OFFSETS:
        r0, r1 = max(0, -dr), rows - max(0, dr)
        c0, c1 = max(0, -dc), cols - max(0, dc)
        a = (slice(r0, r1), slice(c0, c1))
        b = (slice(r0 + dr, r1 + dr), slice(c0 + dc, c1 + dc))
        dist = cell * math.hypot(dr, dc)
        s = (z[b] - z[a]) / dist
        t = dist / (tobler_speed_ms(s) * off_path)
        t = np.where(np.abs(s) > limit, t + 1e6, t)  # effectively a wall
        src_all.append(ids[a].ravel())
        dst_all.append(ids[b].ravel())
        w_all.append(t.ravel())
    src = np.concatenate(src_all)
    dst = np.concatenate(dst_all)
    w = np.concatenate(w_all)
    return coo_matrix((w, (src, dst)), shape=(rows * cols,) * 2).tocsr()


def route_leg(src, a, b, corridor, cell_m, steep_limit, off_path):
    """a, b are (x, y) in the raster CRS. Returns ([(x, y, z), ...], seconds)."""
    res = src.res[0]
    f = max(1, round(cell_m / res))
    cell = res * f

    minx, maxx = sorted((a[0], b[0]))
    miny, maxy = sorted((a[1], b[1]))
    window = from_bounds(
        minx - corridor, miny - corridor, maxx + corridor, maxy + corridor,
        src.transform,
    ).round_offsets().round_lengths()
    try:
        window = window.intersection(Window(0, 0, src.width, src.height))
    except WindowError:
        raise RuntimeError(
            "Waypoints are outside the elevation file. Use a tile that covers "
            "the whole route."
        ) from None

    z = src.read(1, window=window).astype("float64")
    bad = ~np.isfinite(z)
    if src.nodata is not None:
        bad |= z == src.nodata
    if bad.all():
        raise RuntimeError("Leg is outside the elevation data")
    z[bad] = np.nan
    z = block_mean(z, f)
    holes = np.isnan(z)
    z[holes] = np.nanmedian(z)

    graph = build_graph(z, cell, steep_limit, off_path)

    wt = src.window_transform(window) * Affine.scale(f)

    def to_node(p):
        col, row = ~wt * p
        r = int(min(max(row, 0), z.shape[0] - 1))
        c = int(min(max(col, 0), z.shape[1] - 1))
        return r * z.shape[1] + c

    start, goal = to_node(a), to_node(b)
    dist, pred = dijkstra(graph, indices=start, return_predecessors=True)
    if not np.isfinite(dist[goal]):
        raise RuntimeError("No route found between waypoints")

    nodes = [goal]
    while nodes[-1] != start:
        nodes.append(pred[nodes[-1]])
    nodes.reverse()

    pts = []
    for n in nodes:
        r, c = divmod(n, z.shape[1])
        x, y = wt * (c + 0.5, r + 0.5)
        pts.append((x, y, float(z[r, c])))
    # snap the ends to the exact waypoints rather than the cell centres
    pts[0] = (a[0], a[1], pts[0][2])
    pts[-1] = (b[0], b[1], pts[-1][2])
    return pts, float(dist[goal])


def simplify(pts, tolerance):
    """Douglas-Peucker simplification on (x, y, z) points, tolerance in metres."""
    if len(pts) < 3 or tolerance <= 0:
        return pts
    xy = np.array([(p[0], p[1]) for p in pts])
    keep = np.zeros(len(pts), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        d = xy[j] - xy[i]
        norm = np.hypot(*d)
        seg = xy[i + 1:j] - xy[i]
        if norm == 0:
            dist = np.hypot(seg[:, 0], seg[:, 1])
        else:
            dist = np.abs(d[0] * seg[:, 1] - d[1] * seg[:, 0]) / norm
        k = int(np.argmax(dist))
        if dist[k] > tolerance:
            m = i + 1 + k
            keep[m] = True
            stack += [(i, m), (m, j)]
    return [p for p, k in zip(pts, keep) if k]


def read_waypoints(gpx_path):
    """Waypoints from a GPX; falls back to route points if there are none."""
    with open(gpx_path) as f:
        gpx = gpxpy.parse(f)
    pts = list(gpx.waypoints)
    if not pts:
        for r in gpx.routes:
            pts.extend(r.points)
    return pts


def read_route_osgb(gpx_path):
    """(tracks, waypoints) from a routed GPX, in EPSG:27700.

    tracks is a list of point lists (one per routed path); waypoints a list of (x, y).
    """
    with open(gpx_path) as f:
        gpx = gpxpy.parse(f)
    tracks = [
        [to_osgb.transform(p.longitude, p.latitude) for p in s.points]
        for t in gpx.tracks for s in t.segments
    ]
    waypoints = [to_osgb.transform(w.longitude, w.latitude) for w in gpx.waypoints]
    return tracks, waypoints


def generate_path(
    tif_path,
    gpx_in,
    gpx_out,
    log=print,
    corridor=150.0,
    cell_m=4.0,
    steep_limit=35.0,
    off_path=0.6,
    simplify_m=1.5,
):
    """Route between every pair of waypoints in gpx_in and write the result to gpx_out.

    Each pair is routed from the lower waypoint up to the higher one. Returns a
    list of (label, seconds) for the routed paths.
    """
    wpts = read_waypoints(gpx_in)
    if len(wpts) < 2:
        raise RuntimeError("The GPX needs at least two waypoints")

    names = [w.name or f"WP{i + 1}" for i, w in enumerate(wpts)]
    pts_osgb = [to_osgb.transform(w.longitude, w.latitude) for w in wpts]

    out = gpxpy.gpx.GPX()
    out.waypoints.extend(wpts)

    results = []
    with rasterio.open(tif_path) as src:
        if src.crs is None or src.crs.to_epsg() != 27700:
            raise RuntimeError(
                "The elevation file must be in British National Grid (EPSG:27700), "
                "as supplied by DEFRA."
            )
        elev = []
        for p, w in zip(pts_osgb, wpts):
            z = next(src.sample([p], masked=True))[0]
            elev.append(float(z) if z is not np.ma.masked else (w.elevation or 0.0))

        pairs = list(itertools.combinations(range(len(wpts)), 2))
        for n, (i, j) in enumerate(pairs, 1):
            if elev[j] < elev[i]:
                i, j = j, i  # route uphill: from the lower waypoint to the higher
            a, b = pts_osgb[i], pts_osgb[j]
            label = f"{names[i]} to {names[j]}"
            log(f"Routing path {n} of {len(pairs)}: {label} "
                f"({elev[i]:.0f} m up to {elev[j]:.0f} m)...")
            leg, seconds = route_leg(src, a, b, corridor, cell_m, steep_limit, off_path)
            leg = simplify(leg, simplify_m)
            length = sum(math.dist(leg[k][:2], leg[k + 1][:2]) for k in range(len(leg) - 1))
            log(
                f"  straight {math.dist(a, b):.0f} m, routed {length:.0f} m, "
                f"{seconds / 60:.1f} min uphill, {len(leg)} points"
            )
            track = gpxpy.gpx.GPXTrack(name=f"{label} (uphill)")
            seg = gpxpy.gpx.GPXTrackSegment()
            track.segments.append(seg)
            out.tracks.append(track)
            for x, y, z in leg:
                lon, lat = to_wgs.transform(x, y)
                seg.points.append(gpxpy.gpx.GPXTrackPoint(lat, lon, elevation=z))
            results.append((label, seconds))

    with open(gpx_out, "w") as f:
        f.write(out.to_xml())
    return results
