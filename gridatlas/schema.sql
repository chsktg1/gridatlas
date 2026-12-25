-- gridatlas schema. Plain PostgreSQL, deliberately no PostGIS extension:
-- bounding boxes live in indexed columns for SQL prefiltering and the
-- exact spatial math (haversine, point-in-polygon, segment intersection)
-- runs in Python over the prefiltered candidates. See README.

CREATE TABLE IF NOT EXISTS features (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    geom_type TEXT NOT NULL CHECK (geom_type IN ('Point','LineString','Polygon')),
    geometry JSONB NOT NULL,
    properties JSONB NOT NULL DEFAULT '{}'::jsonb,
    min_lon DOUBLE PRECISION NOT NULL,
    min_lat DOUBLE PRECISION NOT NULL,
    max_lon DOUBLE PRECISION NOT NULL,
    max_lat DOUBLE PRECISION NOT NULL,
    centroid_lon DOUBLE PRECISION NOT NULL,
    centroid_lat DOUBLE PRECISION NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, external_id),
    CHECK (min_lon <= max_lon AND min_lat <= max_lat),
    CHECK (min_lon >= -180 AND max_lon <= 180),
    CHECK (min_lat >= -90 AND max_lat <= 90)
);
CREATE INDEX IF NOT EXISTS idx_features_bbox
    ON features (min_lon, max_lon, min_lat, max_lat);
CREATE INDEX IF NOT EXISTS idx_features_type ON features (geom_type);
CREATE INDEX IF NOT EXISTS idx_features_source ON features (source);

CREATE TABLE IF NOT EXISTS feature_versions (
    id BIGSERIAL PRIMARY KEY,
    feature_id TEXT NOT NULL REFERENCES features(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version >= 1),
    geometry JSONB NOT NULL,
    properties JSONB NOT NULL DEFAULT '{}'::jsonb,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (feature_id, version)
);

CREATE TABLE IF NOT EXISTS service_areas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    polygon JSONB NOT NULL,
    min_lon DOUBLE PRECISION NOT NULL,
    min_lat DOUBLE PRECISION NOT NULL,
    max_lon DOUBLE PRECISION NOT NULL,
    max_lat DOUBLE PRECISION NOT NULL,
    centroid_lon DOUBLE PRECISION NOT NULL,
    centroid_lat DOUBLE PRECISION NOT NULL,
    area_km2 DOUBLE PRECISION NOT NULL CHECK (area_km2 >= 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (min_lon <= max_lon AND min_lat <= max_lat)
);
CREATE INDEX IF NOT EXISTS idx_areas_bbox
    ON service_areas (min_lon, max_lon, min_lat, max_lat);

CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    event TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log (entity, entity_id);

CREATE OR REPLACE FUNCTION reject_audit_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();
