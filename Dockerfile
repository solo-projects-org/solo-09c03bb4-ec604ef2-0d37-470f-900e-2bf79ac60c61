FROM python:3.11-slim

# The service is deliberately dependency-free: only the Python standard
# library is used (expat for XML, sqlite3 for measure storage, http.server for
# HTTP), so there is nothing to pip install and the image stays small.
WORKDIR /srv
COPY app ./app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000

# Run as an unprivileged user; /tmp holds the per-score SQLite files.
RUN useradd --create-home --uid 10001 audition
USER audition

HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

CMD ["python", "-m", "app.server", "--host", "0.0.0.0", "--port", "8000"]
