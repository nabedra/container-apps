FROM alpine@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
RUN apk add --no-cache \
    bash=5.3.9-r2 bc=1.08.2-r1 binutils=2.45.1-r1 bison=3.8.2-r3 build-base=0.5-r4 \
    busybox-static=1.38.0-r13 coreutils=9.11-r3 diffutils=3.12-r0 e2fsprogs=1.47.4-r0 \
    e2fsprogs-extra=1.47.4-r0 elfutils-dev=0.195-r0 findutils=4.11.0-r2 flex=2.6.4-r8 gcc=15.2.0-r9 grep=3.12-r0 \
    linux-headers=7.2.1-r0 make=4.4.1-r4 musl-dev=1.2.6-r7 openssl-dev=3.5.10-r0 \
    openssl-libs-static=3.5.10-r0 perl=5.44.0-r0 pkgconf=3.0.11-r0 xz=5.8.5-r0 zlib-static=1.4-r0
ENV SOURCE_DATE_EPOCH=1782864000 LC_ALL=C TZ=UTC
WORKDIR /work
