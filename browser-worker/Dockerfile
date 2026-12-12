FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY worker.py .
RUN mkdir -p /app/data/browser_states && chown -R pwuser:pwuser /app
USER pwuser
ENV BROWSER_WORKER_DATA=/app/data/browser_states
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5)"
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "8080"]
