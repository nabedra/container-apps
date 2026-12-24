FROM python:3.11-alpine
ARG APP_VERSION
ENV APP_VERSION=$APP_VERSION PYTHONDONTWRITEBYTECODE=1
COPY server.py /server.py
ENTRYPOINT ["python3", "-u", "/server.py"]
