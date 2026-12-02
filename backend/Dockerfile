FROM python:3.12-slim
WORKDIR /app
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend /app/backend
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app app && install -d -m 0700 -o app -g app /app/data
USER app
ENV QA_DATA_DIR=/app/data PYTHONUNBUFFERED=1
CMD ["python","-m","uvicorn","backend.main:app","--host","0.0.0.0","--port","8000"]

