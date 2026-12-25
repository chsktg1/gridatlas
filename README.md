# gridatlas

Spatial data infrastructure for infrastructure and field-operations data:
ingest GeoJSON feeds (assets, parcels, service territories, pipe and road
segments), keep them versioned and audited, and answer the spatial
questions an operations team actually asks. Which assets are within
500 m of this dig site? Which service area contains this address? Do any
two territories overlap? What changed since the last feed?

Python 3.12, FastAPI, PostgreSQL. This is not a chatbot, not an API
wrapper, and not an eval harness: there is no model call anywhere. It is
the ingestion, indexing, and geometry machinery underneath a map product.

## Honest limits

- **No PostGIS.** The database is plain PostgreSQL. Bounding boxes live
  in indexed columns and every spatial query runs a bbox prefilter in
  SQL, then exact geometry math in Python over the candidates. That is
  honest and fast at city scale, and it is not a substitute for GiST
  indexes and `ST_DWithin` at national scale. The query shapes here map
  directly onto PostGIS operators if the data outgrows this design.
- **Spatial math approximations, stated plainly.** Point distances use
  the haversine formula on a spherical earth (mean radius
  6,371,008.8 m), so distances are good to about 0.3%. Point-to-segment
  distance and polygon area use a local equirectangular projection
  around the query point or polygon centroid, accurate at city scale
  and increasingly rough for continent-sized polygons. Centroids are
  planar (shoelace, shifted to a local origin for float precision).
  Nothing handles the antimeridian or polar singularities specially.
- **Geometry types are Point, LineString, Polygon** (holes supported).
  No MultiPoint/MultiPolygon/GeometryCollection yet; feeds are expected
  to explode those upstream.
- **No map tiles, no frontend.** This is the data service a map would
  sit on, not the map.
- Single admin key (`X-Admin-Key`) on writes, reads open, no per-tenant
  auth. Synthetic data only.

## How it works

- **GeoJSON ingestion** — `POST /ingest` takes a source name plus a
  FeatureCollection. Every geometry is validated before anything is
  stored: coordinate ranges, ring closure, minimum points, distinct
  points. One bad feature rejects the whole batch with 422 naming the
  index, so a feed never half-loads. Features are keyed by
  `(source, external_id)`; re-ingesting identical data is a no-op
  (`unchanged`), changed geometry or properties bumps `version` and
  appends to `feature_versions`. Bbox and centroid are computed at
  ingest and stored in columns.
- **Radius search** — `GET /search/radius?lon&lat&radius_m` expands the
  search circle to a bbox, prefilters in SQL, then computes exact
  distance per candidate: haversine for points, point-to-segment for
  lines and polygon edges, zero when the point falls inside a polygon.
  Results come back sorted by distance, with the prefilter candidate
  count so the index behavior is visible.
- **Bbox and nearest search** — `GET /search/bbox` returns features
  whose bbox intersects the query box (pure SQL). `GET /search/nearest`
  ranks by exact distance; it scans, which is fine at this scale and
  called out here rather than hidden.
- **Service areas** — named polygons with computed area in km2.
  `GET /service-areas/containing?lon&lat` answers containment with ray
  casting (boundary counts as inside, holes exclude).
  `GET /service-areas/{id}/overlaps` detects overlap by real segment
  intersection over both rings, plus vertex containment for one area
  sitting wholly inside another, and reports which method fired.
  Duplicate names are 409.
- **Versioning and audit** — every create, update, and delete writes an
  append-only `audit_log` row; a PostgreSQL trigger rejects UPDATE and
  DELETE on that table. `PUT /features/{id}` supports optimistic
  concurrency via `expected_version` (stale writes get 409).
- **Stats** — `GET /stats`: feature counts by geometry type, service
  areas, version rows, audit events, and the coverage bbox of
  everything ingested.

Writes need an `X-Admin-Key` header (`GRIDATLAS_ADMIN_KEY`, default
`dev-admin-key` for local use). Reads are open. Errors follow HTTP
semantics: 401 unauthenticated write, 404 unknown id, 409 duplicate
name or version conflict, 422 invalid geometry or parameters.

## Architecture

```
GeoJSON feeds ──> POST /ingest ──> validate ──> features (+versions)
                                     bbox/centroid columns, indexed
queries ──> bbox prefilter (SQL) ──> exact math (core.py) ──> results
service areas ──> containment / overlap (segment intersection)
everything ──> audit_log (append-only, DB trigger)
```

- `gridatlas/core.py` — pure spatial rules: validation, haversine,
  point-in-polygon, segment intersection, overlap, area. No I/O.
- `gridatlas/api.py` — FastAPI endpoints and SQL.
- `gridatlas/schema.sql` — tables, bbox indexes, audit trigger.
- `tests/` — integration tests against real PostgreSQL (no DB mocks).

## Run it

```bash
docker compose up          # postgres:16 + api on :8000
# or locally, against any PostgreSQL:
pip install -r requirements.txt
GRIDATLAS_DSN="host=localhost dbname=gridatlas user=gridatlas password=gridatlas" \
  python -c "from gridatlas import db; db.init_schema()"
uvicorn gridatlas.api:app
```

Quick smoke:

```bash
curl -X POST localhost:8000/ingest -H 'X-Admin-Key: dev-admin-key' \
  -H 'Content-Type: application/json' \
  -d '{"source":"city-feed","type":"FeatureCollection","features":[
        {"type":"Feature","id":"hydrant-1",
         "geometry":{"type":"Point","coordinates":[-71.0589,42.3601]},
         "properties":{"kind":"hydrant"}}]}'
curl 'localhost:8000/search/radius?lon=-71.0589&lat=42.3601&radius_m=500'
```

## Tests

```bash
pip install -r requirements-dev.txt
# point at a PostgreSQL where the user can create databases
GRIDATLAS_TEST_ADMIN_DSN="host=localhost dbname=postgres user=gridatlas password=gridatlas" \
GRIDATLAS_TEST_DSN="host=localhost dbname=gridatlas_test user=gridatlas password=gridatlas" \
  pytest -q
```

The suite drops and recreates the test database per session and
truncates tables per test. No database mocks anywhere.
