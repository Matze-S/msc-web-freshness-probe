FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py syslog_output.py msc-logo.png mascot-v6.webp /app/
USER 65534:65534
EXPOSE 8080/tcp
CMD ["python3", "/app/server.py"]
