FROM python:3.12-alpine

# io.hass.arch and io.hass.version are set by the build (home-assistant/builder)
LABEL \
    io.hass.type="app" \
    io.hass.name="Coway Bridge" \
    io.hass.description="Local control of Coway Airmega 400S (AP-2015E) purifiers via MQTT discovery" \
    io.hass.url="https://github.com/metril/ha-coway" \
    org.opencontainers.image.source="https://github.com/metril/ha-coway" \
    org.opencontainers.image.licenses="MIT"

# Legacy TLS 1.0 / SECLEVEL=0 is required by the purifier firmware; it is enabled per
# SSLContext in code, but make sure the system OpenSSL config does not forbid it.
RUN apk add --no-cache openssl \
    && printf '%s\n' \
       'openssl_conf = openssl_init' \
       '[openssl_init]' \
       'ssl_conf = ssl_sect' \
       '[ssl_sect]' \
       'system_default = system_default_sect' \
       '[system_default_sect]' \
       'MinProtocol = TLSv1' \
       'CipherString = DEFAULT:@SECLEVEL=0' > /etc/ssl/openssl-coway.cnf

ENV OPENSSL_CONF=/etc/ssl/openssl-coway.cnf \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /opt/coway
# Build context is this directory (coway_bridge/); run directly from source, deps from wheels.
COPY requirements.txt ./
RUN pip install -r requirements.txt
ENV PYTHONPATH=/opt/coway/app
COPY app/coway_bridge /opt/coway/app/coway_bridge

COPY run.sh /run.sh
RUN chmod +x /run.sh
EXPOSE 9090 8099
CMD ["/run.sh"]
