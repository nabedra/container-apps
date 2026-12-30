FROM alpine@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
# Alpine deletes a package's old revisions (-rN), so an exact pin breaks at the next rebuild.
# `=~` keeps the upstream version and takes its current revision. NOTICE names the one inside.
RUN apk add --no-cache \
    bash=~5.3.9 bc=~1.08.2 binutils=~2.45.1 bison=~3.8.2 build-base=~0.5 \
    busybox-static=~1.38.0 coreutils=~9.11 diffutils=~3.12 e2fsprogs=~1.47.4 \
    e2fsprogs-extra=~1.47.4 elfutils-dev=~0.195 findutils=~4.11.0 flex=~2.6.4 gcc=~15.2.0 grep=~3.12 \
    linux-headers=~7.2.1 make=~4.4.1 musl-dev=~1.2.6 openssl-dev=~3.5.10 \
    openssl-libs-static=~3.5.10 perl=~5.44.0 pkgconf=~3.0.11 xz=~5.8.5 zlib-static=~1.4
# The kernel's objtool asks for a signal stack of SIGSTKSZ bytes. On a processor with AMX, as some of
# GitHub's runners have, Linux 7 refuses musl's 8192 and the kernel build stops. OpenSSH doesn't use it.
RUN sed -i 's/ SIGSTKSZ  *8192$/ SIGSTKSZ 65536/' /usr/include/bits/signal.h && \
    grep -q ' SIGSTKSZ 65536$' /usr/include/bits/signal.h
ENV SOURCE_DATE_EPOCH=1782864000 LC_ALL=C TZ=UTC
WORKDIR /work
