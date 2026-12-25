import os

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import config

_SCHEMA = os.path.join(os.path.dirname(__file__), "schema.sql")


def connect(dsn=None):
    return psycopg.connect(dsn or config.DSN, row_factory=dict_row)


def init_schema(dsn=None):
    with open(_SCHEMA) as f:
        sql = f.read()
    with connect(dsn) as conn:
        conn.execute(sql)
        conn.commit()


def audit(conn, entity, entity_id, event, detail):
    conn.execute(
        "INSERT INTO audit_log (entity, entity_id, event, detail)"
        " VALUES (%s,%s,%s,%s)",
        (entity, entity_id, event, Jsonb(detail)))
