FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends intel-gpu-tools python3 \
 && rm -rf /var/lib/apt/lists/*
COPY igpu_exporter.py /igpu_exporter.py
EXPOSE 8089
CMD ["python3", "-u", "/igpu_exporter.py"]
