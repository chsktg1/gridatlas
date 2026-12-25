import os

DSN = os.environ.get(
    "GRIDATLAS_DSN",
    "host=localhost dbname=gridatlas user=gridatlas password=gridatlas")
ADMIN_KEY = os.environ.get("GRIDATLAS_ADMIN_KEY", "dev-admin-key")
