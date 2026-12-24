"""What AWS refuses, in one sentence that says what to change.

Three ways a run can go wrong:

- ``Refused``: it can't work until somebody changes something. The cluster is told why and the run
  ends with 0, so nobody asks AWS the same thing in a tight loop.
- ``Later``: it may work in a moment. The run ends with an error and the cluster starts it again.
- Anything else is a defect and ends the run with an error too.
"""

from __future__ import annotations

import re
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, PartialCredentialsError


class Refused(Exception):
    """Can't work until somebody changes something; the text is for the owner."""


class Later(Exception):
    """May work in a moment: the cluster runs the event again."""


# Refusals of the kind "not now". InsufficientInstanceCapacity also comes with a 5xx status, but the
# launch looks at it before it asks here.
_TRANSIENT = frozenset({
    "RequestLimitExceeded", "Throttling", "ThrottlingException", "ThrottledException", "RequestThrottled",
    "RequestThrottledException", "TooManyRequestsException", "EC2ThrottledException", "SlowDown", "BandwidthLimitExceeded",
    "InternalError", "InternalFailure", "InternalServerError", "ServerInternal", "ServiceUnavailable", "Unavailable",
    "RequestTimeout", "RequestTimeoutException", "RequestExpired", "ExpiredToken", "ExpiredTokenException",
    "RequestInProgress", "ConcurrentTagAccess", "DependencyTimeout",
})
_NO_RIGHT = frozenset({"UnauthorizedOperation", "AccessDenied", "AccessDeniedException", "UnauthorizedAccess"})
_BAD_KEYS = frozenset({"AuthFailure", "InvalidClientTokenId", "UnrecognizedClientException", "SignatureDoesNotMatch",
                       "InvalidAccessKeyId", "MissingAuthenticationToken"})

_ARN = re.compile(r"arn:[\w-]+:[\w-]*:[\w-]*:\d*:(\S+)")
_ACCOUNT = re.compile(r"(?<![\w-])\d{12}(?![\w-])")
_ENCODED = re.compile(r"\s*Encoded authorization failure message:.*", re.S)


def code_of(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or error.response.get("ErrorCode") or "")


def text_of(error: ClientError) -> str:
    """AWS's own sentence without the encoded part, account numbers and full resource names."""
    text = str(error.response.get("Error", {}).get("Message") or error.response.get("Message") or "")
    text = _ENCODED.sub("", text)
    text = _ARN.sub(lambda m: m[1], text)
    return " ".join(_ACCOUNT.sub("...", text).split())


def is_transient(error: ClientError) -> bool:
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    return code_of(error) in _TRANSIENT or status >= 500 or status == 429


def no_right(error: ClientError, policy: str) -> str:
    text = text_of(error)
    found = re.search(r"perform:? \(?([a-z0-9-]+:\w+)", text)
    service = "elasticfilesystem" if error.operation_name.endswith(("AccessPoint", "AccessPoints")) else "ec2"
    action = found[1] if found else f"{service}:{error.operation_name}"
    resource = re.search(r"on resource:? (\S+)", text)
    on = f" on {resource[1].rstrip('.')}" if resource else ""
    if action == "iam:PassRole":
        return (f"AWS doesn't let the controllers give the role{on.removeprefix(' on').replace('role/', '')} to a machine: "
                f"the policy {policy} allows names that start with nca-; use such a name, or add the role to "
                f"\"Resource\" of its iam:PassRole line")
    if "explicit deny" in text:
        return f"a policy of the AWS account forbids {action}{on}; ask whoever manages the account to allow it for the " \
               f"controllers' IAM role"
    return f"the controllers' IAM role has no right to {action}{on}; give it the policy {policy} of the AWS helpers"


def explain(error: Exception, policy: str, sentences: dict[str, str] | None = None) -> Refused | Later:
    """``error`` of a call to AWS as what the run does next. ``sentences`` holds the meaning of
    codes that only the caller can explain."""
    if isinstance(error, (NoCredentialsError, PartialCredentialsError)):
        return Refused("the controllers have no rights on AWS: give their EC2 instances an IAM role with the policies of "
                       "the AWS helpers (aws-handler/policies)")
    if isinstance(error, BotoCoreError):
        # No connection, no answer in time, a reply that was cut off.
        return Later(f"AWS did not answer: {type(error).__name__}")
    if not isinstance(error, ClientError):
        raise error
    code, text = code_of(error), text_of(error)
    if code in (sentences or {}):
        return Refused((sentences or {})[code])
    if code in _NO_RIGHT:
        return Refused(no_right(error, policy))
    if code in _BAD_KEYS:
        return Refused("AWS doesn't accept the keys of this run; check the IAM role of the controllers, and any AWS_ "
                       "variable set in the env of the job")
    if code == "OptInRequired":
        return Refused("this AWS account can't use EC2 in this region yet; enable the region or finish the account's "
                       "registration in the AWS console")
    if is_transient(error):
        return Later(f"{error.operation_name}: {code}: {text}")
    return Refused(f"AWS refused {error.operation_name}: {code}: {text}")


def quoted(names: Any) -> str:
    """``["m7i.large", "m7i.xlarge"]``, as the owner wrote it."""
    return "[" + ", ".join(f'"{name}"' for name in names) + "]"
