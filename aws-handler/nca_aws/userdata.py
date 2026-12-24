"""The user data of a new machine: what cloud-init runs when it starts for the first time.

One MIME message with three kinds of parts, in this order: the limit of 8 minutes (``limit.sh``), what
the launch template brings, and our start script (``start.sh``) with the owner's script and the
bootstrap of the invite. cloud-init runs scripts in the order of their file names, which is why ours
has a name that comes last.

The bootstrap holds the join token. It is only ever in this message, in cloud-init's own folder and in
a file of ours, all readable by root alone, and never an argument of a program.
"""

from __future__ import annotations

import base64
import email
import gzip
import hashlib
from email.message import Message
from email.mime.multipart import MIMEMultipart
from email.mime.nonmultipart import MIMENonMultipart
from email.policy import compat32
from importlib.resources import files

from .refusals import Refused

# AWS's limit for the user data, before it is written in base64.
LIMIT = 16 * 1024
_LAST = "zzz-nca-aws"
# How cloud-init tells the formats apart (docs.cloud-init.io, "User-data formats").
_FORMATS = {
    b"#!": "x-shellscript", b"#cloud-config-archive": "cloud-config-archive", b"#cloud-config": "cloud-config",
    b"#cloud-boothook": "cloud-boothook", b"#include-once": "x-include-once-url", b"#include": "x-include-url",
    b"#part-handler": "part-handler", b"## template: jinja": "jinja2",
}


def _part(content: bytes, subtype: str, filename: str | None = None) -> Message:
    part = MIMENonMultipart("text", subtype)
    if content.isascii():
        part["Content-Transfer-Encoding"] = "7bit"
        part.set_payload(content.decode("ascii"))
    else:
        part["Content-Transfer-Encoding"] = "base64"
        part.set_payload(base64.encodebytes(content).decode("ascii"))
    if filename:
        part.add_header("Content-Disposition", "attachment", filename=filename)
    return part


def _of_template(user_data: bytes) -> Message:
    """The template's user data, whatever format it has."""
    if user_data[:2] == b"\x1f\x8b":
        user_data = gzip.decompress(user_data)
    head = user_data[:4096].lower()
    if b"mime-version:" in head or head.startswith(b"content-type: multipart/"):
        return email.message_from_bytes(user_data)
    text = user_data.lstrip()
    for start, subtype in _FORMATS.items():
        if text.startswith(start):
            return _part(text, subtype)
    raise Refused("launch_template: cloud-init doesn't know the format of its user data; start it with #!/bin/sh or "
                  "#cloud-config")


def _here(name: str, content: str) -> str:
    """Shell lines that write ``content`` to a file of ours, exactly as it is."""
    end = "END_" + hashlib.sha256(content.encode()).hexdigest()[:16]
    return f"cat > /var/lib/nca-aws/{name} <<'{end}'\n{content.rstrip(chr(10))}\n{end}\n"


def compose(bootstrap: str, start_script: str = "", template: bytes = b"") -> bytes:
    """The user data for machines that join with ``bootstrap``."""
    here = files(__package__)
    head, body = here.joinpath("start.sh").read_text("utf-8").split("umask 077\n", 1)
    script = head + "umask 077\n"
    if start_script:
        # A script written on Windows ends its lines in a way no shell takes.
        script += _here("start_script", start_script.replace("\r\n", "\n"))
    script += _here("join", bootstrap) + body

    message = MIMEMultipart("mixed", boundary="nca-aws-" + hashlib.sha256(script.encode() + template).hexdigest()[:24])
    message.attach(_part(here.joinpath("limit.sh").read_bytes(), "cloud-boothook"))
    if template.strip():
        message.attach(_of_template(template))
    message.attach(_part(script.encode(), "x-shellscript", _LAST))
    whole = message.as_bytes(policy=compat32.clone(mangle_from_=False, max_line_length=None))
    if len(whole) > LIMIT:
        # cloud-init unpacks it. Only when needed, so that people can read it in the AWS console.
        whole = gzip.compress(whole, 9, mtime=0)
    if len(whole) > LIMIT:
        raise Refused("start_script: what the machine runs at its start is longer than the 16 KiB that AWS takes; make "
                      "start_script or the user data of the launch template shorter, for example by downloading a part")
    return whole
