# The AWS helpers: `nca-aws machines`, `nca-aws volumes` and `nca-aws nat`. Build from the repository root:
#   docker build -f aws-handler/Dockerfile -t nca-aws .
#
# The first stage runs on the processor of the builder and makes only files that are the same for every
# processor. The second one runs nothing, so an image for arm64 needs no emulation.
ARG PYTHON=python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e

FROM --platform=$BUILDPLATFORM $PYTHON AS files
WORKDIR /build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
COPY aws-handler/requirements.txt ./
RUN pip install --no-compile --no-deps --only-binary :all: --require-hashes -r requirements.txt
COPY sdk/python/src/nabedra_container_apps /usr/local/lib/python3.13/site-packages/nabedra_container_apps
COPY aws-handler/nca_aws /usr/local/lib/python3.13/site-packages/nca_aws
COPY aws-handler/policies ./policies
COPY aws-handler/slim.py ./
RUN python slim.py

FROM $PYTHON
LABEL org.opencontainers.image.source=https://github.com/nabedra/container-apps \
      org.opencontainers.image.description="Machines, NAT and disks on AWS for Nabedra Container Apps"
COPY --from=files /out/ /
USER 65534:65534
WORKDIR /
CMD ["nca-aws"]
