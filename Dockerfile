ARG PYTHON_BASE=public.ecr.aws/docker/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
FROM ${PYTHON_BASE}

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN groupadd --gid 10001 edgepulse && useradd --uid 10001 --gid 10001 --no-create-home edgepulse \
    && install -d -m 0750 -o edgepulse -g edgepulse /app/data
ARG INSTALL_MQTT=0
COPY requirements-mqtt.txt /app/
RUN if [ "${INSTALL_MQTT}" = 1 ]; then python -m pip install --no-cache-dir -r requirements-mqtt.txt; fi
COPY --chown=10001:10001 app.py eval.py manage.py verify.py load_test.py index.html dashboard.css dashboard.js tutorial.html edgepulse-course.html /app/
COPY --chown=10001:10001 edgepulse /app/edgepulse
COPY --chown=10001:10001 demo /app/demo
USER 10001:10001
EXPOSE 8765
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/healthz', timeout=2).close()"]
CMD ["python", "app.py", "--bind", "0.0.0.0"]
