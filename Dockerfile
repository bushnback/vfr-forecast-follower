FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 VFR_DATA=/data VFR_LISTEN=0.0.0.0
RUN pip install --no-cache-dir tzdata \
 && useradd --uid 1000 --no-create-home follower \
 && install -d -o follower -g follower /data
WORKDIR /app
COPY app.py load_history.py config.json ./
COPY vfr ./vfr
COPY static ./static
USER follower
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/', timeout=4)"]
CMD ["python", "app.py", "--no-browser"]
