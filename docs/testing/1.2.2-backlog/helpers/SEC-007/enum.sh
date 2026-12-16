#!/usr/bin/env bash
# SEC-007: runs INSIDE the tools container (OpenSSL 3.5 s_client). One handshake per suite.
# Usage: enum.sh IP PORT SNI(or -) CAFILE
# Prints "ACCEPT <proto> <suite> offered=<suite>" or "REFUSE <proto> <suite> alert=<n>" per suite
# offered alone, then "TRIED <proto> <n>" per protocol.
# A handshake is accepted when the summary names the pinned protocol and a cipher. (The
# "New, TLSv1.0, Cipher is X" line names the version a suite was introduced in, not the version
# negotiated; the first version of this script read it and missed SHA-1 suites. It is not used.)
ip=$1 port=$2 sni=$3
sn=()
[ "$sni" != "-" ] && sn=(-servername "$sni")

verdict() { # proto-label proto-name suite offered output
    local out=$5 proto cipher
    proto=$(sed -n 's/^ *Protocol *: //p' <<<"$out" | head -1)
    cipher=$(sed -n 's/^New, .*, Cipher is //p' <<<"$out" | head -1)
    if [ "$proto" = "$2" ] && [ -n "$cipher" ] && [ "$cipher" != 0000 ] && [ "$cipher" != "(NONE)" ]; then
        echo "ACCEPT $1 $cipher offered=$4"
    else
        echo "REFUSE $1 $3 alert=$(sed -n 's/.*SSL alert number \([0-9]*\).*/\1/p' <<<"$out" | head -1)"
    fi
}

# TLS 1.2 and below: every suite this OpenSSL knows, including NULL, anonymous and weak ones.
tried=0
for s in $(openssl ciphers -tls1_2 'ALL:COMPLEMENTOFALL:@SECLEVEL=0' | tr ':' ' '); do
    case $s in TLS_*) continue ;; esac
    tried=$((tried + 1))
    out=$(timeout 10 openssl s_client -connect "$ip:$port" "${sn[@]}" -tls1_2 -cipher "$s:@SECLEVEL=0" </dev/null 2>&1)
    verdict tls1_2 TLSv1.2 "$s" "$s" "$out"
done
echo "TRIED tls1_2 $tried"

# TLS 1.3: the five suites of RFC 8446 / 8447, one at a time.
tried=0
for s in TLS_AES_128_GCM_SHA256 TLS_AES_256_GCM_SHA384 TLS_CHACHA20_POLY1305_SHA256 TLS_AES_128_CCM_SHA256 TLS_AES_128_CCM_8_SHA256; do
    tried=$((tried + 1))
    out=$(timeout 10 openssl s_client -connect "$ip:$port" "${sn[@]}" -tls1_3 -ciphersuites "$s" </dev/null 2>&1)
    verdict tls1_3 TLSv1.3 "$s" "$s" "$out"
done
echo "TRIED tls1_3 $tried"
