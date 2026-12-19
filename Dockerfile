FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends fping mtr-tiny libcap2-bin \
 && setcap cap_net_raw+ep /usr/bin/fping \
 && setcap cap_net_raw+ep /usr/bin/mtr-packet \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app app

RUN useradd --system --no-create-home pingobserve \
 && mkdir /data && chown pingobserve /data   # for a probe's PROBE_BUFFER_FILE volume
USER pingobserve

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["python", "-m", "app", "web"]
