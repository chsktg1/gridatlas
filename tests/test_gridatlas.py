"""Integration tests against real PostgreSQL. No database mocks."""
import psycopg
import pytest

from gridatlas import db

from .conftest import (ADMIN, CAMBRIDGE, DOWNTOWN, FAR, TEST_DSN, ingest,
                       make_area, point_feature, polygon_feature, square_ring)


def test_health_and_write_auth(client):
    assert client.get("/health").json() == {"status": "ok"}
    body = {"source": "s", "type": "FeatureCollection",
            "features": [point_feature("a", DOWNTOWN)]}
    assert client.post("/ingest", json=body).status_code == 401
    assert client.post("/ingest", headers={"X-Admin-Key": "wrong"},
                       json=body).status_code == 401
    assert client.post("/service-areas",
                       json={"name": "x", "ring": square_ring(*DOWNTOWN)}
                       ).status_code == 401
    # reads are open
    assert client.get("/stats").status_code == 200


def test_ingest_point_stores_bbox_and_centroid(client):
    result = ingest(client, [point_feature("hydrant-1", DOWNTOWN, kind="hydrant")])
    assert (result["created"], result["updated"], result["unchanged"]) == (1, 0, 0)
    fid = result["items"][0]["id"]
    feature = client.get(f"/features/{fid}").json()
    assert feature["geom_type"] == "Point"
    assert feature["bbox"] == [*DOWNTOWN, *DOWNTOWN]
    assert feature["centroid"] == DOWNTOWN
    assert feature["properties"] == {"kind": "hydrant"}
    assert feature["version"] == 1


def test_ingest_polygon_bbox_and_centroid(client):
    ring = square_ring(*DOWNTOWN, half=0.02)
    result = ingest(client, [polygon_feature("parcel-1", ring)])
    feature = client.get(f"/features/{result['items'][0]['id']}").json()
    assert feature["bbox"] == [DOWNTOWN[0] - 0.02, DOWNTOWN[1] - 0.02,
                               DOWNTOWN[0] + 0.02, DOWNTOWN[1] + 0.02]
    assert feature["centroid"][0] == pytest.approx(DOWNTOWN[0], abs=1e-9)
    assert feature["centroid"][1] == pytest.approx(DOWNTOWN[1], abs=1e-9)


def test_reingest_identical_is_unchanged(client):
    features = [point_feature("a", DOWNTOWN, n=1),
                point_feature("b", CAMBRIDGE, n=2)]
    ingest(client, features)
    again = ingest(client, features)
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 2)
    assert client.get("/stats").json()["features"] == 2
    assert client.get("/stats").json()["feature_versions"] == 2


def test_reingest_changed_updates_and_versions(client):
    first = ingest(client, [point_feature("a", DOWNTOWN, status="open")])
    fid = first["items"][0]["id"]
    second = ingest(client, [point_feature("a", CAMBRIDGE, status="closed")])
    assert (second["created"], second["updated"]) == (0, 1)
    assert second["items"][0]["id"] == fid
    feature = client.get(f"/features/{fid}").json()
    assert feature["version"] == 2
    assert feature["geometry"]["coordinates"] == CAMBRIDGE
    versions = client.get(f"/features/{fid}/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[0]["geometry"]["coordinates"] == DOWNTOWN
    assert versions[1]["properties"] == {"status": "closed"}


def test_same_external_id_different_source_is_separate(client):
    ingest(client, [point_feature("a", DOWNTOWN)], source="feed-1")
    ingest(client, [point_feature("a", DOWNTOWN)], source="feed-2")
    assert client.get("/stats").json()["features"] == 2


def test_ingest_invalid_batch_is_atomic_422(client):
    bad = point_feature("bad", [-71.0, 91.0])  # latitude out of range
    r = client.post("/ingest", headers=ADMIN, json={
        "source": "s", "type": "FeatureCollection",
        "features": [point_feature("good", DOWNTOWN), bad]})
    assert r.status_code == 422
    assert "features[1]" in r.json()["detail"]
    assert client.get("/stats").json()["features"] == 0


def test_geometry_validation_rejects_bad_shapes(client):
    cases = [
        # unclosed ring
        polygon_feature("x", [[0, 0], [1, 0], [1, 1], [0, 1]]),
        # ring too short
        polygon_feature("x", [[0, 0], [1, 0], [0, 0]]),
        # longitude out of range
        point_feature("x", [181.0, 0.0]),
        # unsupported type
        {"type": "Feature", "id": "x", "properties": {},
         "geometry": {"type": "MultiPoint", "coordinates": [[0, 0]]}},
        # LineString with one distinct point
        {"type": "Feature", "id": "x", "properties": {},
         "geometry": {"type": "LineString",
                      "coordinates": [DOWNTOWN, DOWNTOWN]}},
    ]
    for feature in cases:
        r = client.post("/ingest", headers=ADMIN, json={
            "source": "s", "type": "FeatureCollection", "features": [feature]})
        assert r.status_code == 422, (feature, r.text)
    assert client.get("/stats").json()["features"] == 0


def test_ingest_missing_external_id_422(client):
    feature = {"type": "Feature", "properties": {},
               "geometry": {"type": "Point", "coordinates": DOWNTOWN}}
    r = client.post("/ingest", headers=ADMIN, json={
        "source": "s", "type": "FeatureCollection", "features": [feature]})
    assert r.status_code == 422


def test_radius_search_sorted_and_excludes_far(client):
    ingest(client, [point_feature("far", FAR),
                    point_feature("cambridge", CAMBRIDGE),
                    point_feature("downtown", DOWNTOWN)])
    r = client.get("/search/radius", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1], "radius_m": 6000}).json()
    assert [h["external_id"] for h in r["results"]] == ["downtown", "cambridge"]
    assert r["results"][0]["distance_m"] == 0
    # downtown to Cambridge is roughly 4.4 km
    assert 4000 < r["results"][1]["distance_m"] < 5000


def test_radius_search_polygon_containing_point_is_zero(client):
    ingest(client, [polygon_feature("parcel", square_ring(*DOWNTOWN, half=0.05)),
                    point_feature("cambridge", CAMBRIDGE)])
    r = client.get("/search/radius", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1], "radius_m": 100}).json()
    assert [h["external_id"] for h in r["results"]] == ["parcel"]
    assert r["results"][0]["distance_m"] == 0


def test_radius_search_line_distance(client):
    line = {"type": "Feature", "id": "pipe-1", "properties": {},
            "geometry": {"type": "LineString", "coordinates": [
                [DOWNTOWN[0] - 0.01, DOWNTOWN[1] + 0.01],
                [DOWNTOWN[0] + 0.01, DOWNTOWN[1] + 0.01]]}}
    ingest(client, [line])
    # the line runs ~1.11 km north of downtown
    near = client.get("/search/radius", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1], "radius_m": 1500}).json()
    assert len(near["results"]) == 1
    assert 1000 < near["results"][0]["distance_m"] < 1250
    far = client.get("/search/radius", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1], "radius_m": 500}).json()
    assert far["results"] == []


def test_search_parameter_validation(client):
    assert client.get("/search/radius", params={
        "lon": 999, "lat": 0, "radius_m": 100}).status_code == 422
    assert client.get("/search/radius", params={
        "lon": 0, "lat": 0, "radius_m": 0}).status_code == 422
    assert client.get("/search/bbox", params={
        "min_lon": 1, "min_lat": 0, "max_lon": 0,
        "max_lat": 1}).status_code == 422


def test_bbox_search(client):
    ingest(client, [point_feature("downtown", DOWNTOWN),
                    point_feature("far", FAR)])
    r = client.get("/search/bbox", params={
        "min_lon": -71.2, "min_lat": 42.3,
        "max_lon": -71.0, "max_lat": 42.45}).json()
    assert [h["external_id"] for h in r["results"]] == ["downtown"]


def test_nearest_n(client):
    ingest(client, [point_feature("far", FAR),
                    point_feature("cambridge", CAMBRIDGE),
                    point_feature("downtown", DOWNTOWN)])
    r = client.get("/search/nearest", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1], "n": 2}).json()
    assert [h["external_id"] for h in r["results"]] == ["downtown", "cambridge"]


def test_list_features_filters(client):
    ingest(client, [point_feature("a", DOWNTOWN),
                    polygon_feature("b", square_ring(*DOWNTOWN))], source="s1")
    ingest(client, [point_feature("c", CAMBRIDGE)], source="s2")
    by_type = client.get("/features", params={"geom_type": "Polygon"}).json()
    assert [f["external_id"] for f in by_type["features"]] == ["b"]
    by_source = client.get("/features", params={"source": "s2"}).json()
    assert [f["external_id"] for f in by_source["features"]] == ["c"]
    assert client.get("/features",
                      params={"geom_type": "Circle"}).status_code == 422


def test_put_update_and_version_conflict(client):
    fid = ingest(client, [point_feature("a", DOWNTOWN)])["items"][0]["id"]
    r = client.put(f"/features/{fid}", headers=ADMIN, json={
        "properties": {"status": "inspected"}, "expected_version": 1})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    stale = client.put(f"/features/{fid}", headers=ADMIN, json={
        "properties": {"status": "again"}, "expected_version": 1})
    assert stale.status_code == 409
    empty = client.put(f"/features/{fid}", headers=ADMIN, json={})
    assert empty.status_code == 422
    bad_geom = client.put(f"/features/{fid}", headers=ADMIN, json={
        "geometry": {"type": "Point", "coordinates": [0, 100]}})
    assert bad_geom.status_code == 422


def test_feature_404s_and_delete(client):
    assert client.get("/features/nope").status_code == 404
    assert client.put("/features/nope", headers=ADMIN,
                      json={"properties": {}}).status_code == 404
    assert client.delete("/features/nope", headers=ADMIN).status_code == 404
    fid = ingest(client, [point_feature("a", DOWNTOWN)])["items"][0]["id"]
    assert client.delete(f"/features/{fid}").status_code == 401
    assert client.delete(f"/features/{fid}", headers=ADMIN).status_code == 200
    assert client.get(f"/features/{fid}").status_code == 404
    events = client.get("/audit", params={"entity_id": fid}).json()["events"]
    assert [e["event"] for e in events] == ["feature.created", "feature.deleted"]


def test_service_area_create_area_and_duplicate(client):
    area = make_area(client, "downtown-zone", square_ring(*DOWNTOWN, half=0.01))
    # 0.02 x 0.02 degrees at lat 42.36 is about 1.64 km x 2.22 km
    assert 3.2 < area["area_km2"] < 4.1
    assert area["centroid"][0] == pytest.approx(DOWNTOWN[0], abs=1e-9)
    dup = client.post("/service-areas", headers=ADMIN, json={
        "name": "downtown-zone", "ring": square_ring(*CAMBRIDGE)})
    assert dup.status_code == 409
    bad = client.post("/service-areas", headers=ADMIN, json={
        "name": "bad", "ring": [[0, 0], [1, 0], [1, 1], [0, 1]]})
    assert bad.status_code == 422
    assert client.get("/service-areas/nope").status_code == 404


def test_service_areas_containing_point(client):
    make_area(client, "downtown-zone", square_ring(*DOWNTOWN, half=0.02))
    make_area(client, "cambridge-zone", square_ring(*CAMBRIDGE, half=0.02))
    inside = client.get("/service-areas/containing", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1]}).json()
    assert [a["name"] for a in inside["service_areas"]] == ["downtown-zone"]
    on_edge = client.get("/service-areas/containing", params={
        "lon": DOWNTOWN[0] + 0.02, "lat": DOWNTOWN[1]}).json()
    assert [a["name"] for a in on_edge["service_areas"]] == ["downtown-zone"]
    outside = client.get("/service-areas/containing", params={
        "lon": FAR[0], "lat": FAR[1]}).json()
    assert outside["service_areas"] == []


def test_service_area_with_hole_excludes_hole(client):
    outer = square_ring(*DOWNTOWN, half=0.05)
    hole = square_ring(*DOWNTOWN, half=0.01)
    r = client.post("/service-areas", headers=ADMIN, json={
        "name": "donut",
        "polygon": {"type": "Polygon", "coordinates": [outer, hole]}})
    assert r.status_code == 201, r.text
    in_hole = client.get("/service-areas/containing", params={
        "lon": DOWNTOWN[0], "lat": DOWNTOWN[1]}).json()
    assert in_hole["service_areas"] == []
    in_ring = client.get("/service-areas/containing", params={
        "lon": DOWNTOWN[0] + 0.03, "lat": DOWNTOWN[1]}).json()
    assert [a["name"] for a in in_ring["service_areas"]] == ["donut"]


def test_area_overlaps_edge_intersection(client):
    a = make_area(client, "a", square_ring(*DOWNTOWN, half=0.02))
    make_area(client, "b", square_ring(DOWNTOWN[0] + 0.02, DOWNTOWN[1], half=0.02))
    make_area(client, "far-away", square_ring(*FAR, half=0.02))
    r = client.get(f"/service-areas/{a['id']}/overlaps").json()
    assert [(o["service_area"]["name"], o["method"]) for o in r["overlaps"]] == [
        ("b", "edge_intersection")]


def test_area_overlaps_containment(client):
    outer = make_area(client, "outer", square_ring(*DOWNTOWN, half=0.05))
    make_area(client, "inner", square_ring(*DOWNTOWN, half=0.01))
    r = client.get(f"/service-areas/{outer['id']}/overlaps").json()
    assert [(o["service_area"]["name"], o["method"]) for o in r["overlaps"]] == [
        ("inner", "containment")]


def test_area_no_overlap_when_disjoint(client):
    a = make_area(client, "a", square_ring(*DOWNTOWN, half=0.01))
    make_area(client, "b", square_ring(*CAMBRIDGE, half=0.01))
    r = client.get(f"/service-areas/{a['id']}/overlaps").json()
    assert r["overlaps"] == []


def test_audit_log_is_append_only_in_db(client):
    ingest(client, [point_feature("a", DOWNTOWN)])
    with db.connect(TEST_DSN) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE audit_log SET event='tampered'")
        conn.rollback()
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM audit_log")
        conn.rollback()


def test_stats_counts_and_coverage(client):
    assert client.get("/stats").json()["coverage_bbox"] is None
    ingest(client, [point_feature("a", DOWNTOWN),
                    point_feature("b", CAMBRIDGE),
                    polygon_feature("c", square_ring(*DOWNTOWN, half=0.01))])
    make_area(client, "zone", square_ring(*DOWNTOWN))
    stats = client.get("/stats").json()
    assert stats["features"] == 3
    assert stats["features_by_type"] == {"Point": 2, "Polygon": 1}
    assert stats["service_areas"] == 1
    assert stats["audit_events"] == 4
    assert stats["coverage_bbox"] == [CAMBRIDGE[0], DOWNTOWN[1] - 0.01,
                                      DOWNTOWN[0] + 0.01, CAMBRIDGE[1]]
