FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gridatlas ./gridatlas
CMD ["sh", "-c", "python -c 'from gridatlas import db; db.init_schema()' && uvicorn gridatlas.api:app --host 0.0.0.0 --port 8000"]
