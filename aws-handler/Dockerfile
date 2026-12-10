# The reference AWS handler. Build from the repository root (it installs the SDK in sdk/python):
#   docker build -f aws-handler/Dockerfile -t ghcr.io/acme/nca-aws-handler:1.1.0 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

COPY sdk/python /tmp/sdk
RUN pip install "boto3==1.35.*" /tmp/sdk && rm -rf /tmp/sdk

COPY aws-handler/aws_handler.py /app/aws_handler.py

USER 65534:65534
WORKDIR /app
ENTRYPOINT ["python", "/app/aws_handler.py"]
