"""Pure spatial rules: GeoJSON validation and exact geometry math.

No I/O here. Coordinates are GeoJSON order [longitude, latitude] in
degrees. Distances use the haversine formula on a spherical earth
(mean radius 6,371,008.8 m). Point-to-segment and area math use a local
equirectangular projection around the query point / polygon centroid,
which is accurate at city scale and documented as an approximation in
the README. There is no PostGIS anywhere in this project.
"""
import math

EARTH_RADIUS_M = 6_371_008.8
GEOM_TYPES = ("Point", "LineString", "Polygon")


class GeometryError(ValueError):
    pass


# ---------------------------------------------------------------- validation
def _position(pos, where):
    if (not isinstance(pos, (list, tuple)) or len(pos) < 2
            or not all(isinstance(v, (int, float))
                       and not isinstance(v, bool) for v in pos[:2])):
        raise GeometryError(f"{where}: position must be [longitude, latitude] numbers")
    lon, lat = float(pos[0]), float(pos[1])
    if not -180.0 <= lon <= 180.0:
        raise GeometryError(f"{where}: longitude {lon} out of range [-180, 180]")
    if not -90.0 <= lat <= 90.0:
        raise GeometryError(f"{where}: latitude {lat} out of range [-90, 90]")
    return [lon, lat]


def _ring(ring, where):
    if not isinstance(ring, list) or len(ring) < 4:
        raise GeometryError(f"{where}: a polygon ring needs at least 4 positions")
    pts = [_position(p, where) for p in ring]
    if pts[0] != pts[-1]:
        raise GeometryError(f"{where}: polygon ring is not closed (first != last)")
    if len({tuple(p) for p in pts}) < 3:
        raise GeometryError(f"{where}: polygon ring needs at least 3 distinct points")
    return pts


def validate_geometry(geometry):
    """Return a normalized {'type', 'coordinates'} or raise GeometryError."""
    if not isinstance(geometry, dict):
        raise GeometryError("geometry must be a GeoJSON geometry object")
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype not in GEOM_TYPES:
        raise GeometryError(
            f"unsupported geometry type {gtype!r}; expected one of {GEOM_TYPES}")
    if gtype == "Point":
        return {"type": gtype, "coordinates": _position(coords, "Point")}
    if gtype == "LineString":
        if not isinstance(coords, list) or len(coords) < 2:
            raise GeometryError("LineString needs at least 2 positions")
        pts = [_position(p, "LineString") for p in coords]
        if len({tuple(p) for p in pts}) < 2:
            raise GeometryError("LineString needs at least 2 distinct points")
        return {"type": gtype, "coordinates": pts}
    # Polygon: list of rings, first is the outer ring, rest are holes.
    if not isinstance(coords, list) or not coords:
        raise GeometryError("Polygon needs at least one ring")
    rings = [_ring(r, f"Polygon ring {i}") for i, r in enumerate(coords)]
    return {"type": gtype, "coordinates": rings}


def validate_polygon_ring(ring):
    """Validate a bare outer ring (service areas) and wrap it as GeoJSON."""
    return {"type": "Polygon", "coordinates": [_ring(ring, "service area")]}


def all_positions(geometry):
    gtype, coords = geometry["type"], geometry["coordinates"]
    if gtype == "Point":
        return [coords]
    if gtype == "LineString":
        return list(coords)
    return [p for ring in coords for p in ring]


def bbox(geometry):
    pts = all_positions(geometry)
    lons = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    return min(lons), min(lats), max(lons), max(lats)


def centroid(geometry):
    """Planar centroid of the outer ring for polygons (shoelace formula),
    plain average of vertices otherwise. Fine at city scale."""
    if geometry["type"] == "Polygon":
        ring = geometry["coordinates"][0]
        # Shift to a local origin first: raw lon/lat magnitudes make the
        # shoelace sums lose precision to floating-point cancellation.
        ox, oy = ring[0]
        local = [(x - ox, y - oy) for x, y in ring]
        cross_sum = cx = cy = 0.0
        for (x1, y1), (x2, y2) in zip(local, local[1:]):
            cross = x1 * y2 - x2 * y1
            cross_sum += cross
            cx += (x1 + x2) * cross
            cy += (y1 + y2) * cross
        if abs(cross_sum) > 1e-12:
            factor = 1.0 / (3.0 * cross_sum)
            return ox + cx * factor, oy + cy * factor
    pts = all_positions(geometry)
    return (sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts))


# ---------------------------------------------------------------- distances
def haversine_m(lon1, lat1, lon2, lat2):
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2)
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _project(lon, lat, ref_lon, ref_lat):
    """Local equirectangular projection to meters around a reference."""
    x = math.radians(lon - ref_lon) * EARTH_RADIUS_M * math.cos(math.radians(ref_lat))
    y = math.radians(lat - ref_lat) * EARTH_RADIUS_M
    return x, y


def point_to_segment_m(lon, lat, a, b):
    px, py = 0.0, 0.0
    ax, ay = _project(a[0], a[1], lon, lat)
    bx, by = _project(b[0], b[1], lon, lat)
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def distance_to_geometry_m(lon, lat, geometry):
    """Exact-ish distance from a point to a geometry: 0 inside a polygon,
    min point-to-segment for lines and polygon edges, haversine for points."""
    gtype = geometry["type"]
    if gtype == "Point":
        c = geometry["coordinates"]
        return haversine_m(lon, lat, c[0], c[1])
    if gtype == "Polygon" and point_in_polygon(lon, lat, geometry):
        return 0.0
    lines = ([geometry["coordinates"]] if gtype == "LineString"
             else geometry["coordinates"])
    return min(point_to_segment_m(lon, lat, a, b)
               for line in lines for a, b in zip(line, line[1:]))


def radius_bbox(lon, lat, radius_m):
    """Bounding box guaranteed to contain the search circle, for SQL
    prefiltering before exact distance checks."""
    dlat = math.degrees(radius_m / EARTH_RADIUS_M)
    cos_lat = max(0.01, math.cos(math.radians(lat)))
    dlon = math.degrees(radius_m / (EARTH_RADIUS_M * cos_lat))
    return (max(-180.0, lon - dlon), max(-90.0, lat - dlat),
            min(180.0, lon + dlon), min(90.0, lat + dlat))


# ---------------------------------------------------------------- containment
def _on_segment(lon, lat, a, b, eps=1e-9):
    cross = (lon - a[0]) * (b[1] - a[1]) - (lat - a[1]) * (b[0] - a[0])
    if abs(cross) > eps:
        return False
    return (min(a[0], b[0]) - eps <= lon <= max(a[0], b[0]) + eps
            and min(a[1], b[1]) - eps <= lat <= max(a[1], b[1]) + eps)


def point_in_ring(lon, lat, ring):
    """Ray casting; points on the boundary count as inside."""
    inside = False
    for a, b in zip(ring, ring[1:]):
        if _on_segment(lon, lat, a, b):
            return True
        if (a[1] > lat) != (b[1] > lat):
            x_at_lat = a[0] + (lat - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if lon < x_at_lat:
                inside = not inside
    return inside


def point_in_polygon(lon, lat, geometry):
    rings = geometry["coordinates"]
    if not point_in_ring(lon, lat, rings[0]):
        return False
    return not any(point_in_ring(lon, lat, hole) for hole in rings[1:])


# ---------------------------------------------------------------- overlap
def _orientation(a, b, c):
    value = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    if abs(value) < 1e-12:
        return 0
    return 1 if value > 0 else -1


def segments_intersect(p1, p2, p3, p4):
    o1, o2 = _orientation(p1, p2, p3), _orientation(p1, p2, p4)
    o3, o4 = _orientation(p3, p4, p1), _orientation(p3, p4, p2)
    if o1 != o2 and o3 != o4:
        return True
    return ((o1 == 0 and _on_segment(p3[0], p3[1], p1, p2))
            or (o2 == 0 and _on_segment(p4[0], p4[1], p1, p2))
            or (o3 == 0 and _on_segment(p1[0], p1[1], p3, p4))
            or (o4 == 0 and _on_segment(p2[0], p2[1], p3, p4)))


def polygons_overlap(geom_a, geom_b):
    """Return 'edge_intersection', 'containment', or None.

    Real segment intersection over both outer rings, plus a vertex
    containment check for one polygon sitting wholly inside the other.
    """
    ring_a = geom_a["coordinates"][0]
    ring_b = geom_b["coordinates"][0]
    for a1, a2 in zip(ring_a, ring_a[1:]):
        for b1, b2 in zip(ring_b, ring_b[1:]):
            if segments_intersect(a1, a2, b1, b2):
                return "edge_intersection"
    if (point_in_polygon(ring_a[0][0], ring_a[0][1], geom_b)
            or point_in_polygon(ring_b[0][0], ring_b[0][1], geom_a)):
        return "containment"
    return None


def polygon_area_km2(geometry):
    """Shoelace area after equirectangular projection around the centroid.
    Holes subtract. Approximation, good at city scale."""
    ref_lon, ref_lat = centroid(geometry)
    total_m2 = 0.0
    for i, ring in enumerate(geometry["coordinates"]):
        pts = [_project(p[0], p[1], ref_lon, ref_lat) for p in ring]
        shoelace = sum(x1 * y2 - x2 * y1
                       for (x1, y1), (x2, y2) in zip(pts, pts[1:]))
        area = abs(shoelace) / 2.0
        total_m2 += area if i == 0 else -area
    return max(0.0, total_m2) / 1e6
