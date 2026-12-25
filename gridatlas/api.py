"""gridatlas API: GeoJSON ingestion and spatial queries over PostgreSQL.

Writes need the X-Admin-Key header; reads are open. Spatial queries run
a bounding-box prefilter in SQL (indexed columns) and then exact math
from core.py over the candidates, because there is no PostGIS here.
"""
import uuid

from fastapi import FastAPI, Header, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import config, core, db

app = FastAPI(title="gridatlas")


def require_admin(x_admin_key: str | None):
    if x_admin_key != config.ADMIN_KEY:
        raise HTTPException(401, "missing or wrong X-Admin-Key")


def feature_out(row):
    return {
        "id": row["id"], "source": row["source"],
        "external_id": row["external_id"], "geom_type": row["geom_type"],
        "geometry": row["geometry"], "properties": row["properties"],
        "bbox": [row["min_lon"], row["min_lat"], row["max_lon"], row["max_lat"]],
        "centroid": [row["centroid_lon"], row["centroid_lat"]],
        "version": row["version"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def area_out(row):
    return {
        "id": row["id"], "name": row["name"], "polygon": row["polygon"],
        "bbox": [row["min_lon"], row["min_lat"], row["max_lon"], row["max_lat"]],
        "centroid": [row["centroid_lon"], row["centroid_lat"]],
        "area_km2": row["area_km2"], "version": row["version"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def _derived(geometry):
    min_lon, min_lat, max_lon, max_lat = core.bbox(geometry)
    c_lon, c_lat = core.centroid(geometry)
    return min_lon, min_lat, max_lon, max_lat, c_lon, c_lat


@app.get("/health")
def health():
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


# ---------------------------------------------------------------- ingestion
class IngestBody(BaseModel):
    source: str = Field(min_length=1)
    type: str = "FeatureCollection"
    features: list[dict]


@app.post("/ingest", status_code=201)
def ingest(body: IngestBody, x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    if body.type != "FeatureCollection":
        raise HTTPException(422, "body.type must be FeatureCollection")
    # Validate the whole batch first: ingestion is atomic, a bad feature
    # rejects everything rather than half-loading a feed.
    prepared = []
    for i, feature in enumerate(body.features):
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise HTTPException(422, f"features[{i}]: type must be Feature")
        properties = feature.get("properties") or {}
        if not isinstance(properties, dict):
            raise HTTPException(422, f"features[{i}]: properties must be an object")
        external_id = feature.get("id", properties.get("external_id"))
        if external_id is None or str(external_id) == "":
            raise HTTPException(
                422, f"features[{i}]: missing id / properties.external_id")
        try:
            geometry = core.validate_geometry(feature.get("geometry"))
        except core.GeometryError as exc:
            raise HTTPException(422, f"features[{i}]: {exc}")
        prepared.append((str(external_id), geometry, properties))

    created = updated = unchanged = 0
    items = []
    with db.connect() as conn:
        for external_id, geometry, properties in prepared:
            existing = conn.execute(
                "SELECT * FROM features WHERE source=%s AND external_id=%s",
                (body.source, external_id)).fetchone()
            if existing is None:
                fid = uuid.uuid4().hex
                conn.execute(
                    "INSERT INTO features (id, source, external_id, geom_type,"
                    " geometry, properties, min_lon, min_lat, max_lon, max_lat,"
                    " centroid_lon, centroid_lat)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (fid, body.source, external_id, geometry["type"],
                     Jsonb(geometry), Jsonb(properties), *_derived(geometry)))
                conn.execute(
                    "INSERT INTO feature_versions"
                    " (feature_id, version, geometry, properties)"
                    " VALUES (%s,1,%s,%s)",
                    (fid, Jsonb(geometry), Jsonb(properties)))
                db.audit(conn, "feature", fid, "feature.created",
                         {"source": body.source, "external_id": external_id})
                created += 1
                items.append({"external_id": external_id, "id": fid,
                              "action": "created", "version": 1})
            elif (existing["geometry"] == geometry
                    and existing["properties"] == properties):
                unchanged += 1
                items.append({"external_id": external_id, "id": existing["id"],
                              "action": "unchanged",
                              "version": existing["version"]})
            else:
                new_version = existing["version"] + 1
                conn.execute(
                    "UPDATE features SET geom_type=%s, geometry=%s,"
                    " properties=%s, min_lon=%s, min_lat=%s, max_lon=%s,"
                    " max_lat=%s, centroid_lon=%s, centroid_lat=%s,"
                    " version=%s, updated_at=now() WHERE id=%s",
                    (geometry["type"], Jsonb(geometry), Jsonb(properties),
                     *_derived(geometry), new_version, existing["id"]))
                conn.execute(
                    "INSERT INTO feature_versions"
                    " (feature_id, version, geometry, properties)"
                    " VALUES (%s,%s,%s,%s)",
                    (existing["id"], new_version,
                     Jsonb(geometry), Jsonb(properties)))
                db.audit(conn, "feature", existing["id"], "feature.updated",
                         {"source": body.source, "external_id": external_id,
                          "version": new_version})
                updated += 1
                items.append({"external_id": external_id, "id": existing["id"],
                              "action": "updated", "version": new_version})
        conn.commit()
    return {"source": body.source, "created": created, "updated": updated,
            "unchanged": unchanged, "items": items}


@app.get("/features")
def list_features(source: str | None = None, geom_type: str | None = None,
                  limit: int = Query(default=100, ge=1, le=1000)):
    clauses, params = [], []
    if source:
        clauses.append("source=%s")
        params.append(source)
    if geom_type:
        if geom_type not in core.GEOM_TYPES:
            raise HTTPException(422, f"geom_type must be one of {core.GEOM_TYPES}")
        clauses.append("geom_type=%s")
        params.append(geom_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM features {where} ORDER BY created_at, id LIMIT %s",
            (*params, limit)).fetchall()
    return {"features": [feature_out(r) for r in rows]}


def _get_feature(conn, feature_id):
    row = conn.execute("SELECT * FROM features WHERE id=%s",
                       (feature_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "feature not found")
    return row


@app.get("/features/{feature_id}")
def get_feature(feature_id: str):
    with db.connect() as conn:
        return feature_out(_get_feature(conn, feature_id))


class FeatureUpdate(BaseModel):
    geometry: dict | None = None
    properties: dict | None = None
    expected_version: int | None = None


@app.put("/features/{feature_id}")
def update_feature(feature_id: str, body: FeatureUpdate,
                   x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    if body.geometry is None and body.properties is None:
        raise HTTPException(422, "nothing to update: pass geometry and/or properties")
    with db.connect() as conn:
        existing = _get_feature(conn, feature_id)
        if (body.expected_version is not None
                and body.expected_version != existing["version"]):
            raise HTTPException(
                409, f"version conflict: expected {body.expected_version},"
                     f" current {existing['version']}")
        geometry = existing["geometry"]
        if body.geometry is not None:
            try:
                geometry = core.validate_geometry(body.geometry)
            except core.GeometryError as exc:
                raise HTTPException(422, str(exc))
        properties = (body.properties if body.properties is not None
                      else existing["properties"])
        new_version = existing["version"] + 1
        row = conn.execute(
            "UPDATE features SET geom_type=%s, geometry=%s, properties=%s,"
            " min_lon=%s, min_lat=%s, max_lon=%s, max_lat=%s,"
            " centroid_lon=%s, centroid_lat=%s, version=%s, updated_at=now()"
            " WHERE id=%s RETURNING *",
            (geometry["type"], Jsonb(geometry), Jsonb(properties),
             *_derived(geometry), new_version, feature_id)).fetchone()
        conn.execute(
            "INSERT INTO feature_versions (feature_id, version, geometry,"
            " properties) VALUES (%s,%s,%s,%s)",
            (feature_id, new_version, Jsonb(geometry), Jsonb(properties)))
        db.audit(conn, "feature", feature_id, "feature.updated",
                 {"version": new_version, "via": "put"})
        conn.commit()
    return feature_out(row)


@app.delete("/features/{feature_id}")
def delete_feature(feature_id: str,
                   x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    with db.connect() as conn:
        existing = _get_feature(conn, feature_id)
        db.audit(conn, "feature", feature_id, "feature.deleted",
                 {"source": existing["source"],
                  "external_id": existing["external_id"]})
        conn.execute("DELETE FROM features WHERE id=%s", (feature_id,))
        conn.commit()
    return {"deleted": feature_id}


@app.get("/features/{feature_id}/versions")
def feature_versions(feature_id: str):
    with db.connect() as conn:
        _get_feature(conn, feature_id)
        rows = conn.execute(
            "SELECT version, geometry, properties, changed_at"
            " FROM feature_versions WHERE feature_id=%s ORDER BY version",
            (feature_id,)).fetchall()
    return {"versions": [
        {"version": r["version"], "geometry": r["geometry"],
         "properties": r["properties"],
         "changed_at": r["changed_at"].isoformat()} for r in rows]}


# ---------------------------------------------------------------- spatial search
def _check_point(lon, lat):
    if not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
        raise HTTPException(422, "lon must be in [-180,180], lat in [-90,90]")


@app.get("/search/radius")
def search_radius(lon: float, lat: float,
                  radius_m: float = Query(gt=0, le=2_000_000),
                  limit: int = Query(default=100, ge=1, le=1000)):
    _check_point(lon, lat)
    min_lon, min_lat, max_lon, max_lat = core.radius_bbox(lon, lat, radius_m)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM features WHERE max_lon>=%s AND min_lon<=%s"
            " AND max_lat>=%s AND min_lat<=%s",
            (min_lon, max_lon, min_lat, max_lat)).fetchall()
    hits = []
    for row in rows:
        distance = core.distance_to_geometry_m(lon, lat, row["geometry"])
        if distance <= radius_m:
            hits.append({**feature_out(row), "distance_m": round(distance, 2)})
    hits.sort(key=lambda h: h["distance_m"])
    return {"center": [lon, lat], "radius_m": radius_m,
            "candidates_prefiltered": len(rows), "results": hits[:limit]}


@app.get("/search/bbox")
def search_bbox(min_lon: float, min_lat: float, max_lon: float, max_lat: float,
                limit: int = Query(default=100, ge=1, le=1000)):
    if min_lon > max_lon or min_lat > max_lat:
        raise HTTPException(422, "bbox min must not exceed max")
    _check_point(min_lon, min_lat)
    _check_point(max_lon, max_lat)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM features WHERE max_lon>=%s AND min_lon<=%s"
            " AND max_lat>=%s AND min_lat<=%s ORDER BY created_at, id LIMIT %s",
            (min_lon, max_lon, min_lat, max_lat, limit)).fetchall()
    return {"bbox": [min_lon, min_lat, max_lon, max_lat],
            "results": [feature_out(r) for r in rows]}


@app.get("/search/nearest")
def search_nearest(lon: float, lat: float,
                   n: int = Query(default=5, ge=1, le=100)):
    _check_point(lon, lat)
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM features").fetchall()
    ranked = sorted(
        ({**feature_out(r),
          "distance_m": round(core.distance_to_geometry_m(lon, lat, r["geometry"]), 2)}
         for r in rows),
        key=lambda h: h["distance_m"])
    return {"center": [lon, lat], "results": ranked[:n]}


# ---------------------------------------------------------------- service areas
class AreaBody(BaseModel):
    name: str = Field(min_length=1)
    polygon: dict | None = None   # GeoJSON Polygon geometry
    ring: list | None = None      # or a bare outer ring


def _area_geometry(body: AreaBody):
    try:
        if body.polygon is not None:
            geometry = core.validate_geometry(body.polygon)
            if geometry["type"] != "Polygon":
                raise core.GeometryError("service area polygon must be a Polygon")
            return geometry
        if body.ring is not None:
            return core.validate_polygon_ring(body.ring)
    except core.GeometryError as exc:
        raise HTTPException(422, str(exc))
    raise HTTPException(422, "pass polygon (GeoJSON Polygon) or ring")


@app.post("/service-areas", status_code=201)
def create_area(body: AreaBody,
                x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    geometry = _area_geometry(body)
    area_id = uuid.uuid4().hex
    with db.connect() as conn:
        clash = conn.execute("SELECT id FROM service_areas WHERE name=%s",
                             (body.name,)).fetchone()
        if clash:
            raise HTTPException(409, f"service area {body.name!r} already exists")
        row = conn.execute(
            "INSERT INTO service_areas (id, name, polygon, min_lon, min_lat,"
            " max_lon, max_lat, centroid_lon, centroid_lat, area_km2)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (area_id, body.name, Jsonb(geometry), *_derived(geometry),
             core.polygon_area_km2(geometry))).fetchone()
        db.audit(conn, "service_area", area_id, "service_area.created",
                 {"name": body.name})
        conn.commit()
    return area_out(row)


@app.get("/service-areas")
def list_areas():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM service_areas ORDER BY name").fetchall()
    return {"service_areas": [area_out(r) for r in rows]}


@app.get("/service-areas/containing")
def areas_containing(lon: float, lat: float):
    _check_point(lon, lat)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM service_areas WHERE min_lon<=%s AND max_lon>=%s"
            " AND min_lat<=%s AND max_lat>=%s",
            (lon, lon, lat, lat)).fetchall()
    hits = [area_out(r) for r in rows
            if core.point_in_polygon(lon, lat, r["polygon"])]
    return {"point": [lon, lat], "service_areas": hits}


def _get_area(conn, area_id):
    row = conn.execute("SELECT * FROM service_areas WHERE id=%s",
                       (area_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "service area not found")
    return row


@app.get("/service-areas/{area_id}")
def get_area(area_id: str):
    with db.connect() as conn:
        return area_out(_get_area(conn, area_id))


@app.get("/service-areas/{area_id}/overlaps")
def area_overlaps(area_id: str):
    with db.connect() as conn:
        area = _get_area(conn, area_id)
        rows = conn.execute(
            "SELECT * FROM service_areas WHERE id<>%s AND max_lon>=%s"
            " AND min_lon<=%s AND max_lat>=%s AND min_lat<=%s",
            (area_id, area["min_lon"], area["max_lon"],
             area["min_lat"], area["max_lat"])).fetchall()
    overlaps = []
    for row in rows:
        method = core.polygons_overlap(area["polygon"], row["polygon"])
        if method:
            overlaps.append({"service_area": area_out(row), "method": method})
    return {"service_area": area_out(area), "overlaps": overlaps}


@app.delete("/service-areas/{area_id}")
def delete_area(area_id: str,
                x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    with db.connect() as conn:
        existing = _get_area(conn, area_id)
        db.audit(conn, "service_area", area_id, "service_area.deleted",
                 {"name": existing["name"]})
        conn.execute("DELETE FROM service_areas WHERE id=%s", (area_id,))
        conn.commit()
    return {"deleted": area_id}


# ---------------------------------------------------------------- audit + stats
@app.get("/audit")
def audit_log(entity: str | None = None, entity_id: str | None = None,
              limit: int = Query(default=100, ge=1, le=1000)):
    clauses, params = [], []
    if entity:
        clauses.append("entity=%s")
        params.append(entity)
    if entity_id:
        clauses.append("entity_id=%s")
        params.append(entity_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM audit_log {where} ORDER BY id LIMIT %s",
            (*params, limit)).fetchall()
    return {"events": [
        {"id": r["id"], "entity": r["entity"], "entity_id": r["entity_id"],
         "event": r["event"], "detail": r["detail"],
         "created_at": r["created_at"].isoformat()} for r in rows]}


@app.get("/stats")
def stats():
    with db.connect() as conn:
        by_type = conn.execute(
            "SELECT geom_type, count(*) AS n FROM features"
            " GROUP BY geom_type").fetchall()
        totals = conn.execute(
            "SELECT (SELECT count(*) FROM features) AS features,"
            " (SELECT count(*) FROM service_areas) AS service_areas,"
            " (SELECT count(*) FROM feature_versions) AS feature_versions,"
            " (SELECT count(*) FROM audit_log) AS audit_events,"
            " (SELECT min(min_lon) FROM features) AS min_lon,"
            " (SELECT min(min_lat) FROM features) AS min_lat,"
            " (SELECT max(max_lon) FROM features) AS max_lon,"
            " (SELECT max(max_lat) FROM features) AS max_lat").fetchone()
    coverage = None
    if totals["features"]:
        coverage = [totals["min_lon"], totals["min_lat"],
                    totals["max_lon"], totals["max_lat"]]
    return {
        "features": totals["features"],
        "features_by_type": {r["geom_type"]: r["n"] for r in by_type},
        "service_areas": totals["service_areas"],
        "feature_versions": totals["feature_versions"],
        "audit_events": totals["audit_events"],
        "coverage_bbox": coverage,
    }
