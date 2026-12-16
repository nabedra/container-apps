"""The programs of the live containers of PYCOR-019 (busybox ``sh -c``) and what they must read back as.

NUM: a numbered writer. Each container makes a random tag, then writes 400 numbered lines to stdout and 400 to
stderr, "o <tag> <nnnn>" and "e <tag> <nnnn>", n = 1..400, and stays alive.

ODD: the awkward lines, once, then stays alive (an app) or ends (a job, ``ODD_JOB``).
  stdout bytes as written (octal escapes of printf)               expected message after daemon and SDK
  first LF                                                        "first"
  LF                                                              "" (an empty line)
  crlf-line CR LF                                                 "crlf-line"
  CR LF                                                           "" (an empty line ended by CRLF)
  3 spaces LF                                                     "   "
  mid CR cr-kept LF                                               "mid\\rcr-kept" (a CR inside stays)
  bad- FF FE -bytes LF                                            "bad-\\ufffd\\ufffd-bytes"
  lone- 80 -cont- C0 -c0 LF                                       "lone-\\ufffd-cont-\\ufffd-c0"
  h C3 A9 llo E2 98 83 E6 97 A5 E6 9C AC E8 AA 9E F0 9F 98 80 LF  "héllo ☃ 日本語 😀"
  S, 16,382 x, E, LF  (a line of 16,384 bytes)                    "S" + "x" * 16382 + "E"
  last-no-terminator (no LF; the program ends or sleeps)          "last-no-terminator"
  stderr: err-line LF; err-crlf CR LF                             "err-line"; "err-crlf"
Invalid bytes are single bytes that no UTF-8 sequence can start or continue with (FF, FE, 80, C0): one U+FFFD
each under every common decoder (Docker's json-file logger and the daemon's lossy decoding).
"""

LINES = 400

NUM = (
    "t=$(head -c 6 /dev/urandom | od -An -tx1 | tr -d ' \\n'); i=1; "
    f"while [ $i -le {LINES} ]; do "
    "n=$(printf '%04d' $i); echo \"o $t $n\"; echo \"e $t $n\" >&2; i=$((i+1)); done; "
    "exec sleep 100000"
)

_ODD = (
    "printf 'first\\n'; printf '\\n'; printf 'crlf-line\\r\\n'; printf '\\r\\n'; printf '   \\n'; "
    "printf 'mid\\rcr-kept\\n'; printf 'bad-\\377\\376-bytes\\n'; printf 'lone-\\200-cont-\\300-c0\\n'; "
    "printf 'h\\303\\251llo \\342\\230\\203 \\346\\227\\245\\346\\234\\254\\350\\252\\236 \\360\\237\\230\\200\\n'; "
    "printf 'S'; head -c 16382 /dev/zero | tr '\\0' 'x'; printf 'E\\n'; "
    "printf 'err-line\\n' >&2; printf 'err-crlf\\r\\n' >&2; "
    "printf 'last-no-terminator'; "
)
ODD_APP = _ODD + "exec sleep 100000"
ODD_JOB = _ODD + "exit 0"

ODD_STDOUT = [
    "first", "", "crlf-line", "", "   ", "mid\rcr-kept", "bad-��-bytes", "lone-�-cont-�-c0",
    "héllo ☃ 日本語 \U0001f600", "S" + "x" * 16382 + "E", "last-no-terminator",
]
ODD_STDERR = ["err-line", "err-crlf"]
