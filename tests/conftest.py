"""Integration fixtures: real PostgreSQL, dropped/recreated per session,
tables truncated per test. No database mocks.

Set GRIDATLAS_TEST_ADMIN_DSN / GRIDATLAS_TEST_DSN to a server where the
user can create databases; defaults match docker-compose.yml.
"""
import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from gridatlas import config, db
from gridatlas.api import app

ADMIN_DSN = os.environ.get(
    "GRIDATLAS_TEST_ADMIN_DSN",
    "host=localhost dbname=postgres user=gridatlas password=gridatlas")
TEST_DSN = os.environ.get(
    "GRIDATLAS_TEST_DSN",
    "host=localhost dbname=gridatlas_test user=gridatlas password=gridatlas")
ADMIN = {"X-Admin-Key": "dev-admin-key"}

# Boston-ish anchor points used across the suite.
DOWNTOWN = [-71.0589, 42.3601]
CAMBRIDGE = [-71.1097, 42.3736]     # ~4.4 km west of downtown
FAR = [-73.9857, 40.7484]           # Manhattan, ~300 km away


@pytest.fixture(scope="session", autouse=True)
def test_database():
    admin = psycopg.connect(ADMIN_DSN, autocommit=True)
    admin.execute("DROP DATABASE IF EXISTS gridatlas_test")
    admin.execute("CREATE DATABASE gridatlas_test")
    admin.close()
    db.init_schema(TEST_DSN)
    config.DSN = TEST_DSN
    yield


@pytest.fixture(autouse=True)
def clean_tables():
    with db.connect(TEST_DSN) as conn:
        # audit_log is append-only by trigger; TRUNCATE bypasses row
        # triggers, which is exactly why it is a test-only operation here.
        conn.execute("TRUNCATE features, feature_versions, service_areas,"
                     " audit_log CASCADE")
        conn.commit()


@pytest.fixture()
def client():
    return TestClient(app)


def point_feature(external_id, lon_lat, **properties):
    return {"type": "Feature", "id": external_id,
            "geometry": {"type": "Point", "coordinates": lon_lat},
            "properties": properties}


def square_ring(center_lon, center_lat, half=0.01):
    lon, lat = center_lon, center_lat
    return [[lon - half, lat - half], [lon + half, lat - half],
            [lon + half, lat + half], [lon - half, lat + half],
            [lon - half, lat - half]]


def polygon_feature(external_id, ring, **properties):
    return {"type": "Feature", "id": external_id,
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": properties}


def ingest(client, features, source="city-feed"):
    r = client.post("/ingest", headers=ADMIN, json={
        "source": source, "type": "FeatureCollection", "features": features})
    assert r.status_code == 201, r.text
    return r.json()


def make_area(client, name, ring):
    r = client.post("/service-areas", headers=ADMIN,
                    json={"name": name, "ring": ring})
    assert r.status_code == 201, r.text
    return r.json()
