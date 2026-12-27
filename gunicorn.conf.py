# Loaded automatically by gunicorn (Render start command: gunicorn app:app).
# Threads let the /stream proxy serve several HLS segments or video ranges at once.
workers = 1
worker_class = "gthread"
threads = 16
timeout = 180
graceful_timeout = 30
keepalive = 10
loglevel = "info"
