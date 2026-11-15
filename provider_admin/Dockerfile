FROM python:3.11-slim

WORKDIR /app

COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt

COPY . .

EXPOSE 7870

CMD ["sh", "-c", "gunicorn -b 0.0.0.0:${PORT:-7870} --timeout 180 --workers 2 provider_app:app"]
