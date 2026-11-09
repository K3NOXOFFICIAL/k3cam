FROM python:3.12-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY k3cam_guard ./k3cam_guard
ENV PYTHONUNBUFFERED=1
VOLUME /data
ENTRYPOINT ["python", "-m", "k3cam_guard"]
