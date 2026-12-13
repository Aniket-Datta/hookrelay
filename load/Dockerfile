FROM python:3.12-slim
WORKDIR /load
ENV PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY locustfile.py .
CMD ["locust", "-f", "locustfile.py", "--headless", "-u", "50", "-r", "50", "--run-time", "10m", "--host", "http://api:8000"]
