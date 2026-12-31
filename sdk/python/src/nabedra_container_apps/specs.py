"""Read-only, validated v3 declarations. Wire durations use integer milliseconds.

Validation walks known fields in document order, then unknown fields in lexical
order. Mapping entries are ordered by key. Stateful checks belong to admission.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, TypedDict, TypeVar, Unpack, cast
from urllib.parse import urlsplit

from ._units import JSON, Duration, Size, format_duration, format_size, invalid, parse_duration_ms, parse_size
from .errors import ValidationError

if TYPE_CHECKING:
    from .aws import IAM, Bucket

__all__ = [
    "Secret",
    "Metric",
    "Autoscale",
    "Route",
    "Volume",
    "Rollout",
    "Login",
    "PrivateImage",
    "App",
    "Job",
    "Webhook",
    "UsageWebhook",
    "MachineScale",
    "Updates",
    "Sandboxes",
]

_T = TypeVar("_T")

_U32_MAX = 2**32 - 1
_MIN_MEMORY = 6 * 2**20  # Docker's minimum (admin API v3)

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LABEL_KEY = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_METRIC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_:]{0,127}")
_INTERVAL = re.compile(r"([1-9][0-9]*)(s|m|h|d)")
_INTERVAL_MS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_TIMEZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# OCI image reference: [registry[:port]/]repository[:tag][@sha256:<64 hex>]. The first component
# is a registry host only when it has a "." or a port, or is "localhost" (Docker's rule).
_HOST_PART = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_HOST = (
    rf"(?:(?:{_HOST_PART}(?:\.{_HOST_PART})+|localhost|\[[0-9A-Fa-f:.]+\])(?::[0-9]{{1,5}})?"
    rf"|{_HOST_PART}:[0-9]{{1,5}})"
)
_REPO_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_IMAGE = re.compile(
    rf"(?:{_HOST}/)?{_REPO_PART}(?:/{_REPO_PART})*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?"
)

# Committed event types (admin API v3) and the prefixes of "<prefix>.*" patterns. ``webhook.test``
# is never committed, so nothing can subscribe to it.
_EVENT_TYPES = frozenset(
    {
        "app.created", "app.updated", "app.ready", "app.degraded", "app.rollout", "app.stopped", "app.deleted",
        "pod.scheduled", "pod.started", "pod.ready", "pod.draining", "pod.stopped", "pod.failed",
        "machine.joined", "machine.ready", "machine.suspected", "machine.lost", "machine.drained",
        "machine.left", "machine.idle",
        "capacity.needed", "capacity.failed",
        "volume.create", "volume.attach", "volume.detach", "volume.resize", "volume.delete",
        "route.ready", "route.failed",
        "run.started", "run.succeeded", "run.failed", "run.cancelled",
        "certificate.added", "certificate.removed", "certificate.expiring", "certificate.expired",
        "certificate.issued", "certificate.failed",
        "usage.delivery_failing", "usage.delivery_recovered",
        "update.available", "update.started", "update.machine_updated", "update.machine_failed",
        "update.finished", "update.stopped",
        "sandbox.created", "sandbox.waiting", "sandbox.starting", "sandbox.running",
        "sandbox.sleeping", "sandbox.asleep", "sandbox.waking", "sandbox.resizing",
        "sandbox.resized", "sandbox.url_changed", "sandbox.saving", "sandbox.saved",
        "sandbox.copied", "sandbox.copy_failed", "sandbox.evicting", "sandbox.detached",
        "sandbox.failed", "sandbox.operation_failed", "sandbox.removing", "sandbox.removed",
        "sandbox.snapshot_lost", "sandbox.snapshot_removed",
    }
)  # fmt: skip
# What an infrastructure responder may listen to, beside every volume request. ``capacity.*`` was
# always allowed, so it stays although it also matches ``capacity.failed``.
_ACTIONABLE = ("capacity.needed", "capacity.*", "machine.idle", "machine.lost")
_EVENT_PREFIXES = ("app", "pod", "machine", "capacity", "volume", "route", "run", "certificate", "usage", "update", "sandbox")

_MONTH_DAYS = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)  # by month number; February 29 apart
# The five fields of a cron expression (admin API v3), as the daemon has them (``jobs::CRONTAB_FIELDS``):
# (name in messages, lowest, highest, names; ``names[i]`` is the value ``lowest + i``).
_CRON_FIELDS: tuple[tuple[str, int, int, tuple[str, ...]], ...] = (
    ("minute", 0, 59, ()),
    ("hour", 0, 23, ()),
    ("day-of-month", 1, 31, ()),
    ("month", 1, 12, ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")),
    ("day-of-week", 0, 7, ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")),
)
# What separates the fields: the daemon's ``split_whitespace`` (Unicode White_Space). ``str.split()``
# would also split at U+001C..U+001F.
_CRON_SPACE = re.compile("[\t\n\x0b\x0c\r \x85\xa0  -     　]+")


# ── paths (admin API v3) ────────────────────────────────────────────────────────────────────────


def _field(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _index(path: str, index: int) -> str:
    return f"{path}[{index}]"


def _key(path: str, key: str) -> str:
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _moved(prefix: str, error: ValidationError) -> ValidationError:
    """``error`` re-rooted under ``prefix`` (``reserved_memory`` is ``reserved_memory``)."""
    inner = error.path or ""
    reason = error.message
    if inner and reason.startswith(f"{inner}: "):
        reason = reason[len(inner) + 2 :]
    if not inner:
        joined = prefix
    elif inner.startswith("["):
        joined = prefix + inner
    else:
        joined = f"{prefix}.{inner}"
    return invalid(joined, reason)


def _within(path: str, build: Callable[[], _T]) -> _T:
    """Runs ``build`` (a constructor), re-rooting its validation errors under ``path``."""
    if not path:
        return build()
    try:
        return build()
    except ValidationError as error:
        raise _moved(path, error) from None


# ── value checks ────────────────────────────────────────────────────────────────────────────


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_int(value: object, path: str, *, minimum: int, maximum: int = _U32_MAX) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise invalid(path, "must be an integer")
    if value < minimum:
        raise invalid(path, f"must be at least {minimum}")
    if value > maximum:
        raise invalid(path, f"must be at most {maximum}")
    return value


def _check_bool(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise invalid(path, "must be true or false")
    return value


def _check_number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise invalid(path, "must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise invalid(path, "is too large") from None
    if not math.isfinite(number):
        raise invalid(path, "must be a finite number")
    return number


def _check_millicores(value: object, path: str) -> int:
    """Cores as whole millicores: positive and a multiple of 0.001 (admin API v3)."""
    cores = _check_number(value, path)
    if cores <= 0:
        raise invalid(path, "must be greater than 0")
    if cores > 1e12:
        raise invalid(path, "is too large")
    exact = Decimal(str(cores)) * 1000
    milli = int(exact)
    if milli != exact or milli < 1:
        raise invalid(path, "must be a multiple of 0.001 cores")
    return milli


def _check_port(value: object, path: str) -> int:
    return _check_int(value, path, minimum=1, maximum=65535)


def _check_string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise invalid(path, "must be a string")
    return value


def _check_dns_label(value: object, path: str) -> str:
    _check_string(value, path)
    assert isinstance(value, str)
    if not 1 <= len(value) <= 63 or _DNS_LABEL.fullmatch(value) is None:
        raise invalid(path, "must be a lowercase DNS label: 1-63 characters of a-z, 0-9 and inner '-'")
    return value


def _check_choice(value: object, path: str, choices: Sequence[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise invalid(path, "must be one of " + ", ".join(f'"{choice}"' for choice in choices))
    return value


def _is_control(char: str) -> bool:
    code = ord(char)
    return code < 0x20 or 0x7F <= code < 0xA0


def _sequence(value: object, path: str, what: str) -> list[Any]:
    """A copy of a list argument; ``None`` is empty. A string is not a list here."""
    if value is None:
        return []
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise invalid(path, f"must be a list of {what}")
    return list(value)


def _mapping(value: object, path: str, what: str) -> dict[Any, Any]:
    """A copy of a mapping argument; ``None`` is empty."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise invalid(path, f"must be a mapping of {what}")
    return dict(value)


def _string_keys(entries: Mapping[Any, Any], path: str, reason: str) -> list[str]:
    """The keys of a mapping field in document order (admin API v3: map entries by key), after
    checking that every key is a string (a defect of the field itself, reported at ``path``)."""
    if any(not isinstance(key, str) for key in entries):
        raise invalid(path, reason)
    return sorted(entries)


def _check_label_key(value: object, path: str) -> str:
    """A label key (admin API v3): 1-63 characters of ``[a-z0-9]([a-z0-9._-]*[a-z0-9])?``."""
    if not isinstance(value, str) or not 1 <= len(value) <= 63 or _LABEL_KEY.fullmatch(value) is None:
        raise invalid(path, "a label key is 1-63 characters of a-z, 0-9 and inner '.', '_' or '-'")
    return value


def _check_labels(value: object, path: str) -> dict[str, str]:
    """Labels (admin API v3): keys 1-63 of ``[a-z0-9]([a-z0-9._-]*[a-z0-9])?``, values at most 255
    characters without control characters. Checked by key; returned in the caller's order."""
    given = _mapping(value, path, "label keys to values")
    for key in _string_keys(given, path, "label keys must be strings"):
        item = given[key]
        at = _key(path, key)
        _check_label_key(key, at)
        if not isinstance(item, str):
            raise invalid(at, "must be a string")
        if len(item) > 255:
            raise invalid(at, "must be at most 255 characters")
        if any(_is_control(char) for char in item):
            raise invalid(at, "must not contain control characters")
    return dict(given)


def _check_size(value: object, path: str) -> int:
    return parse_size(value, path=path)


def _check_duration(value: object, path: str) -> int:
    return parse_duration_ms(value, path=path)


def _check_image(value: object, path: str) -> str:
    reason = "must be an OCI image reference [registry[:port]/]repository[:tag][@sha256:<64 hex>] with a lowercase repository"
    if not isinstance(value, str) or not value or len(value) > 512 or _IMAGE.fullmatch(value) is None:
        raise invalid(path, reason)
    name = value.partition("@")[0]
    if name.rfind(":") > name.rfind("/"):
        name = name[: name.rfind(":")]
    if len(name) > 255:
        raise invalid(path, "the image name must be at most 255 characters")
    return value


def _normalize_image(reference: str) -> str:
    """The image reference as the daemon compares it (admin API v3): ``postgres`` is
    ``docker.io/library/postgres:latest``; the registry host is lowercase."""
    name, _, digest = reference.partition("@")
    tag = ""
    colon = name.rfind(":")
    if colon > name.rfind("/"):
        name, tag = name[:colon], name[colon + 1 :]
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost" or first.startswith("[")):
        host, repository = first.lower(), rest
    else:
        host, repository = "docker.io", name
    if host == "docker.io" and "/" not in repository:
        repository = "library/" + repository
    if not tag and not digest:
        tag = "latest"
    return f"{host}/{repository}" + (f":{tag}" if tag else "") + (f"@{digest}" if digest else "")


def _check_event(value: object, path: str) -> str:
    """An event type of admin API v3 or a ``"<prefix>.*"`` pattern."""
    if not isinstance(value, str):
        raise invalid(path, "must be a string")
    if value.endswith(".*"):
        if value[:-2] in _EVENT_PREFIXES:
            return value
        raise invalid(path, "a pattern is \"<prefix>.*\" with prefix " + ", ".join(_EVENT_PREFIXES))
    if value not in _EVENT_TYPES:
        raise invalid(path, "must be a cluster event type such as \"capacity.needed\" or a pattern such as \"volume.*\"")
    return value


def _check_https_url(value: object, path: str) -> str:
    reason = "must be an absolute https:// URL with a host, without user information or fragment"
    if not isinstance(value, str) or not value:
        raise invalid(path, reason)
    if any(char.isspace() or _is_control(char) for char in value) or "#" in value:
        raise invalid(path, reason)
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise invalid(path, reason) from None
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise invalid(path, reason)
    return value


def _check_domain(value: object, path: str) -> str:
    """A route ``domain``: a lowercase host name with at least two labels, not an IP address."""
    if not isinstance(value, str):
        raise invalid(path, "must be a string")
    labels = value.split(".")
    if len(value) > 253 or len(labels) < 2 or any(_DOMAIN_LABEL.fullmatch(label) is None for label in labels):
        raise invalid(
            path, "must be a lowercase host name with at least two labels, without scheme, port, wildcard or trailing dot"
        )
    if labels[-1].isdigit():
        raise invalid(path, "must be a host name, not an IP address")
    return value


def _check_route_path(value: object, path: str) -> str:
    """A route ``path``: a prefix starting with ``/``, without ``?``, ``#``, ``//`` or a trailing ``/``."""
    if not isinstance(value, str) or not value.startswith("/"):
        raise invalid(path, "must start with \"/\"")
    if "?" in value or "#" in value:
        raise invalid(path, "must not contain \"?\" or \"#\"")
    if "//" in value:
        raise invalid(path, "must not contain \"//\"")
    if value != "/" and value.endswith("/"):
        raise invalid(path, "must not end with \"/\" (except the root path \"/\")")
    return value


def _check_metric_name(value: object, path: str) -> str:
    if not isinstance(value, str) or _METRIC_NAME.fullmatch(value) is None:
        raise invalid(path, "a metric name is 1-128 characters of letters, digits, '_' and ':', not starting with a digit")
    return value


def _passes(check: Callable[[object, str], object], value: object) -> bool:
    """Whether ``value`` passes ``check`` (used to look ahead without reporting anything)."""
    try:
        check(value, "")
    except ValidationError:
        return False
    return True


def _check_schedule(value: object, path: str) -> int | str:
    """A cron ``schedule``: the interval in ms, or the cron expression with whitespace collapsed."""
    reason = "must be an interval such as \"5m\" (at least 1m) or a five-field cron expression such as \"0 3 * * *\""
    if not isinstance(value, str):
        raise invalid(path, reason)
    match = _INTERVAL.fullmatch(value)
    if match is not None:
        # The daemon counts the interval in unsigned 64-bit milliseconds (``units::parse_duration_ms``).
        ms = int(match.group(1)) * _INTERVAL_MS[match.group(2)] if len(match.group(1)) <= 20 else 1 << 64
        if ms >= 1 << 64:
            raise invalid(path, reason)
        if ms < 60_000:
            raise invalid(path, "an interval must be at least 1m")
        return ms
    fields = [field for field in _CRON_SPACE.split(value) if field]
    if len(fields) != 5:
        raise invalid(path, reason)
    expression = " ".join(fields)
    for text, field in zip(fields, _CRON_FIELDS):
        try:
            _cron_values(text, field)
        except ValueError as e:
            raise invalid(
                path,
                f"{_quoted(expression)} is not a valid cron expression (minute hour day-of-month month day-of-week): {e}",
            ) from None
    return expression


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _cron_values(text: str, field: tuple[str, int, int, tuple[str, ...]]) -> set[int]:
    """The values one field of a five-field expression selects (``jobs::crontab_values``), or
    ``ValueError`` saying why it is not in the grammar of admin API v3: a comma-separated list of
    ``*``, a value, a range ``a-b`` (``a <= b``; two numbers or two names), ``*/n`` or ``a-b/n``
    (``n >= 1``). A value is a decimal number in the field's range or, in the month and
    day-of-week fields, a three-letter name in any case."""
    what, lowest, highest, _ = field

    def bad(why: str) -> ValueError:
        return ValueError(f"the {what} field {_quoted(text)}: {why}")

    values: set[int] = set()
    for item in text.split(","):
        if not item:
            raise bad("a list item is empty")
        base, slash, step = item.partition("/")
        every = 1
        if slash:
            number = _cron_number(step)
            if number is None or number < 1:
                raise bad(f"the step {_quoted(step)} is not a whole number of at least 1")
            every = number
        if base == "*":
            first, last = lowest, highest
        else:
            a, dash, b = base.partition("-")
            try:
                x, x_named = _cron_value(a, field)
                if dash:
                    y, y_named = _cron_value(b, field)
            except ValueError as e:
                raise bad(str(e)) from None
            if not dash:
                if slash:
                    raise bad(f"a step follows `*` or a range such as 1-5, not the single value {_quoted(a)}")
                first = last = x
            else:
                if x_named != y_named:
                    raise bad(f"the range {_quoted(base)} mixes a name and a number")
                if x > y:
                    raise bad(f"the range {_quoted(base)} is reversed")
                first, last = x, y
        values.update(range(first, last + 1, every))
    return values


def _cron_number(token: str) -> int | None:
    """A decimal number of ASCII digits, leading zeros allowed (``jobs::crontab_number``: one too
    large for 32 bits reads as 2**32 - 1)."""
    if not token or not (token.isascii() and token.isdigit()):
        return None
    digits = token.lstrip("0")
    if not digits:
        return 0
    return min(int(digits), (1 << 32) - 1) if len(digits) <= 10 else (1 << 32) - 1


def _cron_value(token: str, field: tuple[str, int, int, tuple[str, ...]]) -> tuple[int, bool]:
    """One value of a field and whether it was written as a name (``jobs::crontab_value``)."""
    _, lowest, highest, names = field
    number = _cron_number(token)
    if number is not None:
        if not lowest <= number <= highest:
            raise ValueError(f"{token} is out of range {lowest}-{highest}")
        return number, False
    if token.isascii() and token.upper() in names:
        return lowest + names.index(token.upper()), True
    if names:
        raise ValueError(f"{_quoted(token)} is not a number or a three-letter name {names[0]}..{names[-1]}")
    raise ValueError(f"{_quoted(token)} is not a number")


# ── whether a cron expression occurs ──────────────────────────────────────────────────────
#
# The daemon refuses at ``schedule`` an expression that has no occurrence after now
# (``daemon/src/contract/validate/cron.rs`` ``occurs``: its scheduler's calendar in ``timezone``, with
# that zone's daylight-saving rules). The SDK checks the same rule in UTC only and never loads
# zone rules, so building a declaration reads no file. What decides the verdict here:
#
# - each field is the set of values it selects (``_cron_values``, the daemon's ``jobs::crontab``);
#   in the day of week 7 is Sunday, as 0 is (``*/2`` and ``0-7/2`` are 0, 2, 4, 6; ``5-7`` is
#   Friday to Sunday);
# - a day matches when its day of month AND its day of week are both in their sets (admin API v3:
#   not classic cron's "either" rule), in a month of its real length (February has 29 days in a
#   year divisible by 4, except a century not divisible by 400);
# - the calendar ends with the year 2100.
#
# So an expression that matches no valid date at all (``0 0 30 2 *``, ``0 0 31 4 *``) is refused
# here, in any zone. One whose every match falls in a daylight-saving gap of its zone
# (``* 2 31 3 0`` in ``Europe/Madrid``) is not: the daemon refuses it at deploy.

_CRON_LAST_YEAR = 2100


def _cron_never_occurs(expression: str, zone_name: str) -> str | None:
    """Why the five-field ``expression`` (each field already checked) never occurs, evaluated
    in UTC, or ``None`` when it has an occurrence after now. ``zone_name`` only names the zone
    in the message, as the daemon's does."""
    fields = expression.split(" ")
    minutes, hours, days, months, weekdays7 = (sorted(_cron_values(text, field)) for text, field in zip(fields, _CRON_FIELDS))
    weekdays = {day % 7 for day in weekdays7}  # 0 Sunday; 7 is Sunday too
    now = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    for year in range(now.year, _CRON_LAST_YEAR + 1):
        leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        for number in months:
            length = 29 if number == 2 and leap else _MONTH_DAYS[number]
            for day_of_month in days:
                if day_of_month > length:
                    break
                date = _dt.date(year, number, day_of_month)
                if date < now.date() or date.isoweekday() % 7 not in weekdays:
                    continue
                for h in hours:
                    for m in minutes:
                        if _dt.datetime(year, number, day_of_month, h, m) > now:
                            return None
    where = "" if zone_name == "UTC" else f" in time zone {zone_name}"
    return f"{json.dumps(expression)} never occurs: no date and time matches it{where}"


# ── reading wire JSON ──────────────────────────────────────────────────────────────────────
#
# ``from_dict`` reports the first defect in document order (admin API v3, decision 59): the fields of
# a declaration in the order of admin API v3, a field before the fields inside it, list items by
# index and map entries by key. ``Cls._read`` therefore never reads anything that can fail
# ahead of the constructor: a missing required field, a wire size or duration, and every nested
# declaration (one, or each item of a list or map) become a ``_Later``, which the constructor
# reads with ``_now`` when its checks reach that field. All paths inside ``_read`` are relative
# to the object being read; ``_within`` roots them.


class _Later:
    """A part of a ``from_dict`` input read when the constructor reaches its field. ``data``
    is the wire JSON of a nested declaration, for a parent rule that looks ahead into it
    (a duplicate route, volume name or autoscaling rule)."""

    __slots__ = ("_read", "data")

    def __init__(self, read: Callable[..., Any], data: object = None) -> None:
        self._read = read
        self.data = data

    def __call__(self, *context: Any) -> Any:
        return self._read(*context)


def _now(value: Any, *context: Any) -> Any:
    """``value``, or what it reads now when it is a :class:`_Later` (``context`` goes to the
    reader, such as whether an app has a metrics port and public routes)."""
    return value(*context) if isinstance(value, _Later) else value


def _refused(name: str, reason: str) -> _Later:
    """A field that fails with ``reason`` when the constructor reaches it."""

    def fail(*_: Any) -> Any:
        raise invalid(name, reason)

    return _Later(fail)


def _converted(convert: Callable[[object, str], Any], value: object, name: str) -> Any:
    """``value`` converted by ``convert`` when the constructor reaches it; ``None`` and strings
    (already the constructor's form) pass unchanged so an omitted value stays ``None``."""
    if value is None or isinstance(value, str):
        return value
    return _Later(lambda *_: convert(value, name))


def _bytes_to_size(value: object, path: str) -> Any:
    """A wire size (integer bytes) as its canonical size string."""
    if not _is_int(value):
        raise invalid(path, "must be an integer number of bytes")
    assert isinstance(value, int)
    if value <= 0:
        raise invalid(path, "must be positive")
    if value >= 1 << 63:
        raise invalid(path, "is too large")
    return format_size(value)


def _ms_to_duration(value: object, path: str, zero: bool = False) -> Any:
    """A wire duration (integer milliseconds) as its ``Duration`` string."""
    if not _is_int(value):
        raise invalid(path, "must be an integer number of milliseconds")
    assert isinstance(value, int)
    if value < 0 or (value == 0 and not zero):
        raise invalid(path, "must be positive")
    if value >= 1 << 63:
        raise invalid(path, "is too large")
    return format_duration(value)


def _size_in(value: object, name: str) -> Any:
    return _converted(_bytes_to_size, value, name)


def _duration_in(value: object, name: str) -> Any:
    return _converted(_ms_to_duration, value, name)


def _nested(read: Callable[[object, str], Any], value: object, name: str) -> _Later:
    """The nested declaration ``value`` at ``name``, read at its turn."""
    return _Later(partial(read, value, name), value)


def _read_list(value: object, name: str, read: Callable[[object, str], Any]) -> Any:
    """A wire list of nested declarations as a list of :class:`_Later` items, each read when the
    constructor reaches its index. Anything else (``None``, a value that is not a list, a
    missing field) passes to the constructor, which reports it at ``name``."""
    if isinstance(value, (str, bytes, bytearray, _Later)) or not isinstance(value, Sequence):
        return value
    return [_nested(read, item, _index(name, index)) for index, item in enumerate(value)]


def _read_map(value: object, name: str, read: Callable[[object, str], Any]) -> Any:
    """A wire object of nested declarations as a dict of :class:`_Later` values, each read when
    the constructor reaches its key. Anything else passes to the constructor."""
    if not isinstance(value, Mapping):
        return value
    return {key: _nested(read, item, _key(name, str(key))) for key, item in value.items()}


def _ahead(item: object, names: Sequence[str]) -> Mapping[Any, Any] | None:
    """The wire JSON behind ``item`` when it is a nested declaration not read yet whose shape
    is a JSON object, else ``None``. A parent rule about the
    item's leading fields (a duplicate) uses it to report at that field before the item's later
    fields are read; when the shape or a leading field is wrong, reading the item reports it."""
    data = item.data if isinstance(item, _Later) else None
    if not isinstance(data, Mapping):
        return None
    return data


# True while ``_Spec._from_answer`` reads a declaration the server returned. A ``ContextVar``:
# each thread and each asyncio task sees only its own value.
_ANSWER: ContextVar[bool] = ContextVar("_ANSWER", default=False)


class _Fields:
    """One JSON object of a ``from_dict`` input: rejects unknown fields (ignores them in a server
    answer); a missing required field is reported when the constructor reaches it."""

    def __init__(self, data: object, path: str, names: Sequence[str]) -> None:
        if not isinstance(data, Mapping):
            raise invalid(path, "must be a JSON object")
        self._data: Mapping[Any, Any] = data
        self._unknown = [] if _ANSWER.get() else sorted(str(name) for name in data if name not in names)

    def build(self, path: str, build: Callable[[], _T]) -> _T:
        result = _within(path, build)
        if self._unknown:
            raise invalid(_field(path, self._unknown[0]), "unknown field")
        return result

    def need(self, name: str) -> Any:
        return self._data[name] if name in self._data else _refused(name, "required")

    def get(self, name: str, default: Any = None) -> Any:
        return self._data[name] if name in self._data else default

    def optional(self, name: str) -> Any:
        """A field that may be omitted but cannot be explicitly null on the wire."""
        value = self.get(name)
        return _refused(name, "cannot be null") if name in self._data and value is None else value

    def spec(self, name: str, read: Callable[[object, str], Any]) -> Any:
        """A required nested declaration, read at its turn."""
        return _nested(read, self._data[name], name) if name in self._data else _refused(name, "required")

    def build_absolute(self, path: str, build: Callable[[], _T]) -> _T:
        """As :meth:`build`, for a constructor whose errors already carry their whole path
        (``image.credentials.password``): nothing is re-rooted."""
        result = build()
        if self._unknown:
            raise invalid(_field(path, self._unknown[0]), "unknown field")
        return result


# ── repr ───────────────────────────────────────────────────────────────────────────────────


def _show(value: object) -> str:
    if isinstance(value, tuple):
        return "[" + ", ".join(_show(item) for item in value) + "]"
    if isinstance(value, MappingProxyType):
        return "{" + ", ".join(f"{key!r}: {_show(item)}" for key, item in value.items()) + "}"
    return repr(value)


def _call(name: str, args: Sequence[object], keywords: Sequence[tuple[str, object, object]]) -> str:
    """``Name(arg, key=value, ...)`` showing only keywords that differ from their default."""
    parts = [_show(arg) for arg in args]
    parts += [f"{key}={_show(value)}" for key, value, default in keywords if value != default]
    return f"{name}({', '.join(parts)})"


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ── base ───────────────────────────────────────────────────────────────────────────────────


def _rebuild(cls: type[_Spec], data: JSON) -> _Spec:
    return cls.from_dict(data)


class _Spec:
    """Read-only declaration compared by its normalized form (admin API v3)."""

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only; build a new one instead")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def _set(self, **values: object) -> None:
        for name, value in values.items():
            object.__setattr__(self, name, value)

    def to_dict(self) -> JSON:
        """The wire JSON of admin API v3, with defaults filled and optional fields omitted where appropriate."""
        raise NotImplementedError

    @classmethod
    def from_dict(cls, data: JSON) -> Self:
        """Reads the wire JSON of admin API v3 (``to_dict()`` output or a server answer). Omitted
        fields take their defaults; unknown fields and invalid values raise ``ValidationError``."""
        return cls._read(data, "")

    @classmethod
    def _from_answer(cls, data: JSON) -> Self:
        """As :meth:`from_dict`, for a declaration the server returned: a field this SDK does not
        know is ignored at every level, as a newer server may send one."""
        token = _ANSWER.set(True)
        try:
            return cls._read(data, "")
        finally:
            _ANSWER.reset(token)

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        raise NotImplementedError

    def _canonical(self) -> Any:
        """The normalized form used for equality and hashing."""
        return self.to_dict()

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self) or not isinstance(other, _Spec):
            return NotImplemented
        return bool(self._canonical() == other._canonical())

    def __hash__(self) -> int:
        return hash(_canonical_json(self._canonical()))

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, (type(self), self.to_dict()))


# ── Secret ─────────────────────────────────────────────────────────────────────────────────


def _hostname(value: object, path: str) -> str:
    if not isinstance(value, str) or len(value) > 253 or not all(_DOMAIN_LABEL.fullmatch(p) for p in value.split(".")):
        raise invalid(path, "supply a lowercase DNS name")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return value
    raise invalid(path, "supply a host name instead of an IP address")


class Secret(_Spec):
    """Reference to a stored secret by name, never its value (plan: ``secrets.md``). Values are
    set with ``cluster.secrets.set()``. In a sandbox, ``only_for`` limits substitution to
    HTTPS headers sent to those hosts. The guest sees a placeholder."""

    name: str

    only_for: tuple[str, ...] | None

    def __init__(self, name: str, *, only_for: Sequence[str] | None = None) -> None:
        checked = _check_dns_label(name, "name")
        hosts = None
        if only_for is not None:
            hosts = tuple(_sequence(only_for, "only_for", "host names"))
            if not hosts:
                raise invalid("only_for", "supply at least one HTTPS host name")
            for i, host in enumerate(hosts):
                path = _index("only_for", i)
                _hostname(_check_string(host, path).removeprefix("*."), path)
        self._set(name=checked, only_for=hosts)

    def _unrestricted(self, path: str) -> None:
        if self.only_for is not None:
            raise invalid(_field(path, "only_for"), "only applies to sandbox env and files")

    def to_dict(self) -> JSON:
        result: JSON = {"secret": self.name}
        if self.only_for is not None:
            result["only_for"] = list(self.only_for)
        return result

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("secret", "only_for"))
        name = fields.need("secret")
        # The wire field is "secret", the constructor's argument "name": check at the wire path.
        return fields.build(path, lambda: cls(_check_dns_label(_now(name), "secret"), only_for=fields.get("only_for")))

    def __repr__(self) -> str:
        return _call("Secret", [self.name], [("only_for", self.only_for, None)])


def _read_env_value(value: object, path: str) -> Any:
    if isinstance(value, Mapping):
        return Secret._read(value, path)
    return value  # strings, and anything else for the constructor to reject (at its turn)


# ── autoscaling ────────────────────────────────────────────────────────────────────────────


class Metric(_Spec):
    """An app autoscaling rule (plan: ``app/scaling.md``). Build it with :meth:`cpu`,
    :meth:`memory`, :meth:`requests` or :meth:`custom`.

    CPU and memory targets are percentages of each pod's maximum (``0 < target <= 100``).
    Reaching the target calls for another pod. The maximum defaults to the reservation.
    A requests target counts simultaneous HTTP requests per pod on public routes.
    ``custom``: a named metric with a positive per-pod ``target``, ``aggregation`` ``"total"``
    (``ceil(total / target)``) or ``"mean"``, ``source`` ``"app"`` (scraped from
    ``metrics_port``) or ``"external"`` (``apps.metrics_push``), and ``max_age`` after which a
    sample is stale. Only custom rules have ``name``, ``aggregation``, ``source`` and ``max_age``.
    """

    type: Literal["cpu", "memory", "requests", "custom"]
    target: float
    name: str | None
    aggregation: Literal["total", "mean"] | None
    source: Literal["app", "external"] | None
    max_age: Duration | None

    def __init__(
        self,
        type: Literal["cpu", "memory", "requests", "custom"],
        *,
        target: float,
        name: str | None = None,
        aggregation: Literal["total", "mean"] | None = None,
        source: Literal["app", "external"] | None = None,
        max_age: Duration | None = None,
    ) -> None:
        # Document order (admin API v3): type, then name, target, aggregation, source, max_age.
        kind = _check_choice(_now(type), "type", ("cpu", "memory", "requests", "custom"))
        if kind == "custom":
            _check_metric_name(name, "name")
            value = _check_number(_now(target), "target")
            if value <= 0:
                raise invalid("target", "must be greater than 0")
            aggregation = aggregation if aggregation is not None else "total"
            _check_choice(aggregation, "aggregation", ("total", "mean"))
            source = _now(source)
            source = source if source is not None else "app"
            _check_choice(source, "source", ("app", "external"))
            max_age = _now(max_age)
            age = _check_duration(max_age if max_age is not None else "60s", "max_age")
            self._set(type=kind, target=value, name=name, aggregation=aggregation, source=source,
                      max_age=format_duration(age))
            return
        if kind == "requests":
            value = _check_int(_now(target), "target", minimum=1, maximum=2**64 - 1)
        else:
            value = _check_number(_now(target), "target")
            if not 0 < value <= 100:
                raise invalid("target", "must be a percentage greater than 0 and at most 100")
        for field_name, given in (("name", name), ("aggregation", aggregation), ("source", source), ("max_age", max_age)):
            if given is not None:
                raise invalid(field_name, f"only custom rules take {field_name}")
        self._set(type=kind, target=value, name=None, aggregation=None, source=None, max_age=None)

    @classmethod
    def cpu(cls, *, target: float) -> Self:
        """Scale when CPU use reaches ``target`` percent of each pod's ``max_cpu``. A pod without
        a maximum counts as 2 cores, or as what it reserves if that is more."""
        return cls("cpu", target=target)

    @classmethod
    def memory(cls, *, target: float) -> Self:
        """Scale when memory use reaches ``target`` percent of each pod's ``max_memory``. A pod
        without a maximum counts as 1 GiB, or as what it reserves if that is more."""
        return cls("memory", target=target)

    @classmethod
    def requests(cls, *, concurrent: int) -> Self:
        """Allow for ``concurrent`` simultaneous public HTTP requests per pod, including waiting requests."""
        return cls("requests", target=concurrent)

    @classmethod
    def custom(
        cls,
        name: str,
        *,
        target: float,
        aggregation: Literal["total", "mean"] = "total",
        source: Literal["app", "external"] = "app",
        max_age: Duration = "60s",
    ) -> Self:
        """Scale on a named metric; ``target`` is the desired value per pod."""
        return cls("custom", target=target, name=name, aggregation=aggregation, source=source, max_age=max_age)

    def to_dict(self) -> JSON:
        if self.type != "custom":
            return {"type": self.type, "target": self.target}
        assert self.max_age is not None
        return {
            "type": self.type,
            "name": self.name,
            "target": self.target,
            "aggregation": self.aggregation,
            "source": self.source,
            "max_age": parse_duration_ms(self.max_age),
        }

    _FIELDS: ClassVar[tuple[str, ...]] = ("type", "name", "target", "aggregation", "source", "max_age")

    @classmethod
    def _read(cls, data: object, path: str, scrapes: bool | None = None, routed: bool | None = None) -> Self:
        """Check the app's metrics port and public routes in field order. Outside an app
        both flags are unknown and these checks wait until the rule is attached to one."""
        fields = _Fields(data, path, cls._FIELDS)
        kind = fields.need("type")
        if routed is False and kind == "requests":
            kind = _refused("type", _NEEDS_ROUTE)
        target = fields.need("target")
        name = fields.get("name")
        aggregation = fields.get("aggregation")
        source = fields.get("source")
        max_age = _duration_in(fields.get("max_age"), "max_age")
        if scrapes is False and kind == "custom":
            source = _Later(partial(_unscraped_source, source))
        return fields.build(
            path,
            lambda: cls(kind, target=target, name=name, aggregation=aggregation, source=source, max_age=max_age),
        )

    def __repr__(self) -> str:
        if self.type == "requests":
            return f"Metric.requests(concurrent={self.target!r})"
        if self.type != "custom":
            return f"Metric.{self.type}(target={self.target!r})"
        return _call(
            "Metric.custom",
            [self.name],
            [
                ("target", self.target, object()),
                ("aggregation", self.aggregation, "total"),
                ("source", self.source, "app"),
                ("max_age", self.max_age, "1m"),
            ],
        )


_NEEDS_METRICS_PORT = "a rule with source=\"app\" needs metrics_port"
_NEEDS_ROUTE = "a requests rule needs a public route"


def _unscraped_source(value: object, *_: Any) -> Any:
    """The ``source`` of a custom rule of an app whose pod spec has no ``metrics_port``:
    ``"app"`` (also the default) is refused at ``source``, before ``max_age`` and later rules."""
    source = "app" if value is None else value
    _check_choice(source, "source", ("app", "external"))
    if source == "app":
        raise invalid("source", _NEEDS_METRICS_PORT)
    return value


def _metric_lead(item: object) -> tuple[str, str | None] | None:
    """``(type, name)`` of an autoscaling rule not read yet whose leading fields are valid
    (``name`` only for a custom rule), for the duplicate check before its later fields."""
    data = _ahead(item, Metric._FIELDS)
    if data is None:
        return None
    kind = data.get("type")
    if kind in ("cpu", "memory", "requests"):
        return (kind, None)
    name = data.get("name")
    if kind == "custom" and _passes(_check_metric_name, name):
        return ("custom", name)
    return None


class Autoscale(_Spec):
    """App autoscaling policy for ``App(scale=...)`` (plan: ``app/scaling.md``).

    Omit ``max`` for no pod ceiling. When set, ``max`` must be positive and at least ``min``.
    The default rule is ``Metric.cpu(target=70)``. The largest recommendation wins.
    Supply at most one rule each for CPU, memory and requests. Custom names are unique.
    With ``min=0``, an authorized TCP connection to the primary port or a request on a route
    can wake the app. A portless app needs an ``external``, ``total`` custom rule to wake it.
    """

    min: int
    max: int | None
    rules: tuple[Metric, ...]
    scale_up_cooldown: Duration
    scale_down_cooldown: Duration

    def __init__(
        self,
        *,
        min: int = 1,
        max: int | None = None,
        rules: Sequence[Metric] | None = None,
        scale_up_cooldown: Duration = "30s",
        scale_down_cooldown: Duration = "5m",
    ) -> None:
        lowest = _check_int(min, "min", minimum=0)
        highest = None if max is None else _check_int(max, "max", minimum=1)
        if highest is not None and lowest > highest:
            raise invalid("min", "must be at most max")
        if rules is None:
            policy: list[Metric] = [Metric.cpu(target=70)]
        else:
            policy = _sequence(rules, "rules", "Metric rules")
            if not policy:
                raise invalid("rules", "must not be empty; omit it for the default CPU rule")
        seen_types: set[str] = set()
        seen_names: set[str] = set()

        def claim(at: str, kind: str, name: str | None) -> None:
            # Report a duplicate type or custom name at the later rule.
            if kind == "custom":
                if name in seen_names:
                    raise invalid(_field(at, "name"), "two custom rules have this name")
            elif kind in seen_types:
                raise invalid(_field(at, "type"), f"there is already a {kind} rule")

        for index, item in enumerate(policy):
            at = _index("rules", index)
            lead = _metric_lead(item)
            if lead is not None:  # a duplicate is reported before the rule's later fields
                claim(at, *lead)
            rule = policy[index] = _now(item)
            if not isinstance(rule, Metric):
                raise invalid(at, "must be a Metric (Metric.cpu, Metric.memory, Metric.requests or Metric.custom)")
            claim(at, rule.type, rule.name)
            if rule.type == "custom":
                assert rule.name is not None
                seen_names.add(rule.name)
            seen_types.add(rule.type)
        up = _check_duration(_now(scale_up_cooldown), "scale_up_cooldown")
        down = _check_duration(_now(scale_down_cooldown), "scale_down_cooldown")
        self._set(
            min=lowest,
            max=highest,
            rules=tuple(policy),
            scale_up_cooldown=format_duration(up),
            scale_down_cooldown=format_duration(down),
        )

    def to_dict(self) -> JSON:
        return {
            "min": self.min,
            **({"max": self.max} if self.max is not None else {}),
            "rules": [rule.to_dict() for rule in self.rules],
            "scale_up_cooldown": parse_duration_ms(self.scale_up_cooldown),
            "scale_down_cooldown": parse_duration_ms(self.scale_down_cooldown),
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["rules"] = sorted((rule._canonical() for rule in self.rules), key=_canonical_json)
        return data

    @classmethod
    def _read(cls, data: object, path: str, scrapes: bool | None = None, routed: bool | None = None) -> Self:
        """Pass the app's metrics port and route availability through to :meth:`Metric._read`."""
        fields = _Fields(data, path, ("min", "max", "rules", "scale_up_cooldown", "scale_down_cooldown"))
        lowest = fields.get("min", 1)
        highest = fields.get("max")
        rules = _read_list(fields.optional("rules"), "rules", partial(Metric._read, scrapes=scrapes, routed=routed))
        up = _duration_in(fields.get("scale_up_cooldown", 30_000), "scale_up_cooldown")
        down = _duration_in(fields.get("scale_down_cooldown", 300_000), "scale_down_cooldown")
        return fields.build(
            path,
            lambda: cls(min=lowest, max=highest, rules=rules, scale_up_cooldown=up, scale_down_cooldown=down),
        )

    def __repr__(self) -> str:
        default_rules = (Metric.cpu(target=70),)
        return _call(
            "Autoscale",
            [],
            [
                ("min", self.min, 1),
                ("max", self.max, None),
                ("rules", self.rules, default_rules),
                ("scale_up_cooldown", self.scale_up_cooldown, "30s"),
                ("scale_down_cooldown", self.scale_down_cooldown, "5m"),
            ],
        )


# ── routes and volumes ──────────────────────────────────────────────────────────────


class Route(_Spec):
    """Public HTTP(S) ingress to an app's ``port`` (plan: ``app/routes.md``).

    ``domain``: a lowercase host name with at least two labels (no scheme, port, wildcard or IP
    address). ``path``: a path prefix starting with ``/``, without ``?``, ``#``, ``//`` or a
    trailing ``/`` (other than ``/`` itself). ``https``: ``True`` (ACME), ``False`` (plain HTTP)
    or ``"internal"`` (a certificate from the ingress proxy's own local CA; each ingress machine
    has its own root).
    """

    domain: str
    path: str
    https: bool | Literal["internal"]

    _FIELDS: ClassVar[tuple[str, ...]] = ("domain", "path", "https")

    def __init__(self, domain: str, *, path: str = "/", https: bool | Literal["internal"] = True) -> None:
        domain = _check_domain(_now(domain), "domain")
        path = _check_route_path(path, "path")
        if not isinstance(https, bool) and https != "internal":
            raise invalid("https", "must be True, False or \"internal\"")
        self._set(domain=domain, path=path, https=https)

    @property
    def id(self) -> str:
        """The route ID: ``domain`` followed by ``path`` (``"api.example.com/"``); read-only."""
        return self.domain + self.path

    def to_dict(self) -> JSON:
        return {"domain": self.domain, "path": self.path, "https": self.https}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS)
        domain = fields.need("domain")
        prefix = fields.get("path", "/")
        https = fields.get("https", True)
        return fields.build(path, lambda: cls(domain, path=prefix, https=https))

    def __repr__(self) -> str:
        return _call("Route", [self.domain], [("path", self.path, "/"), ("https", self.https, True)])


_UNSET = object()


class Volume(_Spec):
    """Storage an app mounts, declared in ``App(volumes={container_path: Volume(...)})`` (plan:
    ``app/volumes.md``).

    ``name``: a DNS label, unique within the app. ``type``: ``"ephemeral"`` (one per pod, gone
    with it), ``"local"`` or ``"persistent"`` (one per replica slot; ``size`` required) or ``"shared"`` (one per
    app, from a volume responder). ``retain``: keep persistent or shared data when the volume is
    removed.
    """

    name: str
    type: Literal["ephemeral", "local", "persistent", "shared"]
    size: Size | None
    retain: bool

    _FIELDS: ClassVar[tuple[str, ...]] = ("name", "type", "size", "retain")

    def __init__(
        self,
        name: str,
        *,
        type: Literal["ephemeral", "local", "persistent", "shared"] = "ephemeral",
        size: Size | None = None,
        retain: bool = cast(bool, _UNSET),
    ) -> None:
        name = _check_dns_label(_now(name), "name")
        kind = _check_choice(type, "type", ("ephemeral", "local", "persistent", "shared"))
        size = _now(size)
        size_bytes: int | None = None
        if size is not None:
            size_bytes = _check_size(size, "size")
        elif kind in ("persistent", "local"):
            raise invalid("size", "is required for local and persistent volumes")
        if kind == "ephemeral" and retain is not _UNSET:
            raise invalid("retain", "does not apply to ephemeral volumes")
        retain = kind != "ephemeral" if retain is _UNSET else _check_bool(retain, "retain")
        self._set(name=name, type=kind, size=None if size_bytes is None else format_size(size_bytes), retain=retain)

    def to_dict(self) -> JSON:
        return {
            "name": self.name,
            "type": self.type,
            "size": None if self.size is None else parse_size(self.size),
            **({} if self.type == "ephemeral" else {"retain": self.retain}),
        }

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS)
        name = fields.need("name")
        kind = fields.get("type", "ephemeral")
        size = _size_in(fields.get("size"), "size")
        retain = fields.get("retain", _UNSET)
        return fields.build(path, lambda: cls(name, type=kind, size=size, retain=retain))

    def __repr__(self) -> str:
        return _call(
            "Volume",
            [self.name],
            [("type", self.type, "ephemeral"), ("size", self.size, None), ("retain", self.retain, self.type != "ephemeral")],
        )


# ── rollouts ───────────────────────────────────────────────────────────────────────────────

_MAX_STEPS = 20
_WAIT_MS = (10_000, 30 * 86_400_000)
_MAX_KEEP_MS = 7 * 86_400_000
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
# Headers that never say who the user is: the ingress writes them itself, or they are of one connection.
_NOT_A_USER = frozenset(
    {
        "cookie", "host", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
        "connection", "content-length", "te", "transfer-encoding", "upgrade",
    }
)  # fmt: skip


class Rollout(_Spec):
    """How the new versions of an app reach its visitors, for ``App(rollout=...)``.

    ``steps``: the percentages of visitors that get a new version, one after another. Everybody
    follows after the last one, so 100 is not a step. With a first step of 0 nobody gets it yet,
    and the link in ``apps.status(id).rollout.preview`` opens it. ``wait``: how long each step
    lasts, from 10 seconds to 30 days. ``None`` holds each step until ``apps.promote``. ``keep``:
    how long the version before stays ready once everybody has the new one, so that
    ``apps.rollback`` takes a second, at most 7 days. ``user_header``: the request header that
    says who the user is, for clients that keep no cookies.

    A visitor who has the new version keeps it while the share grows. When it breaks, everybody
    goes back to the version before and the deployment fails. The app needs a route and no
    ``local`` or ``persistent`` volume. Without a ``Rollout`` everybody gets a new version within
    seconds.
    """

    steps: tuple[int, ...]
    wait: Duration | None
    keep: Duration
    user_header: str | None

    _FIELDS: ClassVar[tuple[str, ...]] = ("steps", "wait", "keep", "user_header")

    def __init__(
        self,
        steps: Sequence[int],
        *,
        wait: Duration | None = "10m",
        keep: Duration = "10m",
        user_header: str | None = None,
    ) -> None:
        shares = _sequence(_now(steps), "steps", "percentages")
        if not shares:
            raise invalid("steps", "must have at least one percentage")
        if len(shares) > _MAX_STEPS:
            raise invalid("steps", f"must have at most {_MAX_STEPS} percentages")
        for i, share in enumerate(shares):
            at = _index("steps", i)
            _check_int(share, at, minimum=0)
            if share > 99:
                raise invalid(at, "must be at most 99: everybody follows by itself after the last step")
            if i and share <= shares[i - 1]:
                raise invalid(at, "must be larger than the step before")
        wait = _now(wait)
        if wait is not None:
            pause = _check_duration(wait, "wait")
            if not _WAIT_MS[0] <= pause <= _WAIT_MS[1]:
                raise invalid("wait", "must be from 10 seconds to 30 days, or None to wait for promote")
            wait = format_duration(pause)
        kept = parse_duration_ms(_now(keep), path="keep", zero=True)
        if kept > _MAX_KEEP_MS:
            raise invalid("keep", "must be at most 7 days")
        if user_header is not None:
            _check_string(user_header, "user_header")
            if _HEADER_NAME.fullmatch(user_header) is None:
                raise invalid("user_header", "must be the name of a request header, such as \"X-User-Id\"")
            if user_header.lower() in _NOT_A_USER:
                raise invalid("user_header", f"{user_header} cannot say who the user is")
        self._set(steps=tuple(shares), wait=wait, keep=format_duration(kept), user_header=user_header)

    @classmethod
    def canary(
        cls,
        share: int = 10,
        *,
        wait: Duration | None = "10m",
        keep: Duration = "10m",
        user_header: str | None = None,
    ) -> Self:
        """``share`` percent of the visitors for ``wait``, then everybody: ``Rollout([share], ...)``."""
        return cls([share], wait=wait, keep=keep, user_header=user_header)

    @classmethod
    def blue_green(cls, *, keep: Duration = "1h", user_header: str | None = None) -> Self:
        """Nobody until ``apps.promote``, then everybody at once: ``Rollout([0], wait=None, ...)``."""
        return cls([0], wait=None, keep=keep, user_header=user_header)

    def to_dict(self) -> JSON:
        return {
            "steps": list(self.steps),
            "wait": None if self.wait is None else parse_duration_ms(self.wait),
            "keep": parse_duration_ms(self.keep, zero=True),
            "user_header": self.user_header,
        }

    def _canonical(self) -> Any:
        # The names of headers have no case.
        return {**self.to_dict(), "user_header": self.user_header and self.user_header.lower()}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS)
        steps = fields.need("steps")
        wait = _duration_in(fields.get("wait", 600_000), "wait")  # null: until promote
        keep = _converted(partial(_ms_to_duration, zero=True), fields.get("keep", 600_000), "keep")
        user_header = fields.get("user_header")
        return fields.build(path, lambda: cls(steps, wait=wait, keep=keep, user_header=user_header))

    def __repr__(self) -> str:
        return _call(
            "Rollout",
            [self.steps],
            [("wait", self.wait, "10m"), ("keep", self.keep, "10m"), ("user_header", self.user_header, None)],
        )


def _route_lead(item: object) -> tuple[str, str] | None:
    """``(domain, path)`` of a route not read yet whose two leading fields are valid."""
    data = _ahead(item, Route._FIELDS)
    if data is None:
        return None
    domain, path = data.get("domain"), data.get("path", "/")
    if not (_passes(_check_domain, domain) and _passes(_check_route_path, path)):
        return None
    return (str(domain), str(path))


def _volume_lead(item: object) -> str | None:
    """``name`` of a volume not read yet whose name is valid."""
    data = _ahead(item, Volume._FIELDS)
    name = None if data is None else data.get("name")
    return name if _passes(_check_dns_label, name) else None


class _Resource(_Spec):
    """Version metadata comes from reads and is excluded from writes and equality."""

    version: int | None = None


def _segments(path: str) -> list[str]:
    """The components of an absolute path as the daemon compares them: empty and ``.`` segments drop out."""
    return [s for s in path.split("/")[1:] if s not in ("", ".")]


def _check_path(path: str, at: str, used: Sequence[str]) -> None:
    """A file path: normalized, not reserved, not at, above or below another file or a volume key in ``used``."""
    if (not path.startswith("/") or any(p in ("", ".", "..") for p in path.split("/")[1:])
            or any(_is_control(c) for c in path) or "\\" in path):
        raise invalid(at, "must be a normalized absolute container path")
    for reserved in ("/proc", "/sys", "/dev", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf"):
        if path == reserved or path.startswith(reserved + "/") or reserved.startswith(path + "/"):
            raise invalid(at, "reserved system path")
    own = _segments(path)
    if any(own[:len(other)] == other or other[:len(own)] == own for other in map(_segments, used)):
        raise invalid(at, "overlaps another file or mount")


def _check_volume_path(path: str, at: str) -> None:
    """A volume key: absolute, not ``/``, no trailing ``/``, no ``//``, no ``..``
    segment and no control character. Reserved paths and overlaps are rules of the files, not of the mounts."""
    if not path.startswith("/"):
        raise invalid(at, "must be an absolute container path")
    if path == "/":
        raise invalid(at, "cannot mount a volume at '/'")
    if path.endswith("/"):
        raise invalid(at, "must not end with '/'")
    segments = path.split("/")[1:]
    if "" in segments:
        raise invalid(at, "must not contain '//'")
    if ".." in segments:
        raise invalid(at, "must not contain a '..' segment")
    if any(_is_control(c) for c in path):
        raise invalid(at, "must not contain control characters")


# The daemon sets every other NCA_ variable itself; these are the settings of the AWS helpers.
_AWS_SETTING = "NCA_AWS_"


def _contents(value: object, field: str) -> Mapping[str, str | Secret]:
    entries = _mapping(value, field, "strings or Secret references")
    result: dict[str, str | Secret] = {}
    total = 0
    for name in _string_keys(entries, field, "keys must be strings"):
        at = _key(field, name)
        if field == "env":
            if not _ENV_NAME.fullmatch(name) or name in ("PORT", "METRICS_PORT") or (
                name.startswith("NCA_") and not name.startswith(_AWS_SETTING)
            ):
                raise invalid(at, "invalid or reserved environment variable")
        else:
            _check_path(name, at, tuple(result))
        item = _now(entries[name])
        if isinstance(item, str):
            if field == "env" and "\x00" in item:
                raise invalid(at, "must not contain NUL")
            try:
                length = len(item.encode())
                total += length
            except UnicodeError:
                raise invalid(at, "must be UTF-8") from None
            if field == "files" and total > 2**20:
                raise invalid(at, "combined file content exceeds 1 MiB")
        elif not isinstance(item, Secret):
            raise invalid(at, "must be a string or Secret")
        else:
            item._unrestricted(at)
        result[name] = item
    return MappingProxyType(result)


def _values(entries: Mapping[str, str | Secret]) -> JSON:
    return {k: v.to_dict() if isinstance(v, Secret) else v for k, v in entries.items()}


# ── private images ─────────────────────────────────────────────────────────────────────────
#
# A private image only ever stands at a workload's ``image``, so its classes report errors at
# their whole path from there (``image.ref``, ``image.credentials.password``), also when they are
# built on their own before the app that uses them.

_IMAGE_AT = "image"
_CREDENTIALS_AT = "image.credentials"
_LITERAL_SECRET = "must be a Secret(\"name\") reference, never the value itself"
_ECR_HOST = re.compile(r"[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com")


def _secret_reference(value: object, path: str) -> Secret:
    """A ``Secret`` that a credential names; any other value (a literal above all) is refused
    without quoting it."""
    if not isinstance(value, Secret):
        raise invalid(path, _LITERAL_SECRET)
    value._unrestricted(path)
    return value


def _read_secret_reference(value: object, path: str) -> Any:
    """A wire secret reference (``{"secret": "<name>"}``) read when the constructor reaches it;
    anything else passes to the constructor, which refuses it."""
    if isinstance(value, Mapping):
        return _Later(lambda *_: Secret._read(value, path))
    return value


def _check_plain_text(value: object, path: str, reason: str, *, max_length: int) -> str:
    if (not isinstance(value, str) or not value or len(value) > max_length
            or any(_is_control(char) or char.isspace() for char in value)):
        raise invalid(path, reason)
    return value


def _image_host(reference: str) -> str:
    """The registry host of an image reference, lowercase (``docker.io`` when it names none)."""
    return _normalize_image(reference).partition("/")[0]


class _Credentials(_Spec):
    """How a pull of a :class:`PrivateImage` is authorized: :class:`Login` or
    ``nabedra_container_apps.aws.IAM``."""

    _ecr_only: ClassVar[bool] = False


class Login(_Credentials):
    """A registry login for :class:`PrivateImage` (any registry): ``username`` and the current
    value of the secret ``password`` names. Wire form:
    ``{"type": "login", "username": "...", "password": {"secret": "<name>"}}``."""

    username: str
    password: Secret

    def __init__(self, *, username: str, password: Secret) -> None:
        username = _check_plain_text(
            _now(username), f"{_CREDENTIALS_AT}.username",
            "must be a non-empty string of at most 256 characters without spaces or control characters",
            max_length=256,
        )
        self._set(username=username, password=_secret_reference(_now(password), f"{_CREDENTIALS_AT}.password"))

    def to_dict(self) -> JSON:
        return {"type": "login", "username": self.username, "password": self.password.to_dict()}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("type", "username", "password"))
        username = fields.get("username", _refused(_field(path, "username"), "required"))
        password = _read_secret_reference(
            fields.get("password", _refused(_field(path, "password"), "required")), _field(path, "password")
        )
        return fields.build_absolute(path, lambda: cls(username=username, password=password))

    def __repr__(self) -> str:
        return f"Login(username={self.username!r}, password={self.password!r})"


def _read_credentials(data: object, path: str) -> Any:
    """``image.credentials`` on the wire: ``{"type": "login", ...}`` or ``{"type": "aws_iam", ...}``."""
    if not isinstance(data, Mapping):
        return data  # refused by PrivateImage at its turn
    kind = data.get("type")
    if kind == "login":
        return Login._read(data, path)
    if kind == "aws_iam":
        from .aws import IAM

        return IAM._read(data, path)
    if "type" not in data:
        raise invalid(_field(path, "type"), "required")
    raise invalid(_field(path, "type"), "must be one of \"login\", \"aws_iam\"")


class PrivateImage(_Spec):
    """An image pulled with credentials, for ``App(image=...)`` and ``Job(image=...)``.

    ``ref``: the OCI image reference. ``credentials``: :class:`Login` (any registry) or
    ``nabedra_container_apps.aws.IAM`` (Amazon ECR only: a host
    ``<account>.dkr.ecr.<region>.amazonaws.com``). Changing the credentials never restarts pods.
    Wire form: ``{"ref": "...", "credentials": {...}}``.
    """

    ref: str
    credentials: Login | IAM

    def __init__(self, ref: str, *, credentials: Login | IAM) -> None:
        ref = _check_image(_now(ref), f"{_IMAGE_AT}.ref")
        credentials = _now(credentials)
        if not isinstance(credentials, _Credentials):
            raise invalid(_CREDENTIALS_AT, "must be Login(...) or IAM(...) from nabedra_container_apps.aws")
        if credentials._ecr_only and _ECR_HOST.fullmatch(_image_host(ref)) is None:
            raise invalid(
                _CREDENTIALS_AT,
                "IAM credentials need an Amazon ECR image whose host is <account>.dkr.ecr.<region>.amazonaws.com",
            )
        self._set(ref=ref, credentials=credentials)

    def to_dict(self) -> JSON:
        return {"ref": self.ref, "credentials": self.credentials.to_dict()}

    def _canonical(self) -> Any:
        return {"ref": _normalize_image(self.ref), "credentials": self.credentials._canonical()}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("ref", "credentials"))
        ref = fields.get("ref", _refused(_field(path, "ref"), "required"))
        given = fields.get("credentials", _refused(_field(path, "credentials"), "required"))
        credentials: Any = given if isinstance(given, _Later) else _Later(
            lambda *_: _read_credentials(given, _field(path, "credentials"))
        )
        return fields.build_absolute(path, lambda: cls(ref, credentials=credentials))

    def __repr__(self) -> str:
        return f"PrivateImage({self.ref!r}, credentials={self.credentials!r})"


# An image that ``nca`` names by a word, ``{"builtin": "aws"}`` on the wire: each build knows the
# digest that belongs to it. In Python it is this string, which no registry reference can be.
_BUILTIN = "builtin://"
_BUILTIN_AWS = _BUILTIN + "aws"
_ONLY_RESPONDERS = "only a Job with infrastructure=True can run an image that is built into nca"


def _check_workload_image(value: object) -> str:
    """``image`` when it is a string: an OCI reference or a built-in image."""
    # A newer cluster may name one that this SDK doesn't know.
    if value == _BUILTIN_AWS or (_ANSWER.get() and isinstance(value, str) and value.startswith(_BUILTIN)):
        return value
    return _check_image(value, _IMAGE_AT)


def _is_builtin(image: str | PrivateImage) -> bool:
    return isinstance(image, str) and image.startswith(_BUILTIN)


def _read_builtin(data: object, path: str) -> str:
    fields = _Fields(data, path, ("builtin",))
    word = fields.get("builtin")
    if not isinstance(word, str) or not (word == "aws" or _ANSWER.get()):
        raise invalid(_field(path, "builtin"), "must be \"aws\"")
    return fields.build(path, lambda: _BUILTIN + word)


def _read_image(value: object) -> Any:
    """A workload's wire ``image``: a reference string, or a built-in or private image object
    read when the constructor reaches the field."""
    if isinstance(value, Mapping) and "builtin" in value:
        return _Later(lambda *_: _read_builtin(value, _IMAGE_AT))
    if isinstance(value, Mapping):
        return _Later(lambda *_: PrivateImage._read(value, _IMAGE_AT))
    return value


_MAXIMUMS = ("max_cpu", "max_memory")
_UNLIMITED = "unlimited"  # the wire's word for a maximum of None


def _maximum_in(value: object, name: str) -> Any:
    """A wire maximum as the constructor takes it: there ``null`` is what the pod reserves."""
    if value is None:
        return "reserved"
    if value == "reserved":
        return _refused(name, "must be a number, null or \"unlimited\"")
    return None if value == _UNLIMITED else value


class _Workload(_Resource):
    """Shared template. Fields are flat in both declaration types."""

    id: str
    image: str | PrivateImage
    command: tuple[str, ...] | None
    env: Mapping[str, str | Secret]
    reserved_cpu: float
    max_cpu: float | None
    reserved_memory: Size
    max_memory: Size | None
    files: Mapping[str, str | Secret]
    stop_timeout: Duration
    labels: Mapping[str, str]
    requires: Mapping[str, str]
    connects_to: tuple[str, ...]
    _follow: frozenset[str]  # the maximums that are "reserved"

    _FIELDS = ("id", "image", "command", "env", "reserved_cpu", "max_cpu",
               "reserved_memory", "max_memory", "files", "stop_timeout", "labels", "requires", "connects_to")

    def __init__(
        self,
        id: str,
        *,
        image: str | PrivateImage,
        command: Sequence[str] | None = None,
        env: Mapping[str, str | Secret] | None = None,
        reserved_cpu: float = 0.25,
        max_cpu: float | Literal["reserved"] | None = "reserved",
        reserved_memory: Size = "256Mi",
        max_memory: Size | Literal["reserved"] | None = "reserved",
        files: Mapping[str, str | Secret] | None = None,
        stop_timeout: Duration = "30s",
        labels: Mapping[str, str] | None = None,
        requires: Mapping[str, str] | None = None,
        connects_to: Sequence[str] | None = None,
    ) -> None:
        id = _check_dns_label(_now(id), "id")
        image = _now(image)
        if not isinstance(image, PrivateImage):
            image = _check_workload_image(image)
        argv = _sequence(command, "command", "strings")
        if command is not None and not argv:
            raise invalid("command", "must not be empty")
        for i, arg in enumerate(argv):
            if not isinstance(arg, str) or "\x00" in arg:
                raise invalid(_index("command", i), "must be a string without NUL")
        env = _contents(env, "env")
        cpu = _check_millicores(reserved_cpu, "reserved_cpu")
        fastest = cpu / 1000 if max_cpu == "reserved" else _now(max_cpu)
        cap = None if fastest is None else _check_millicores(fastest, "max_cpu")
        if cap is not None and cap < cpu:
            raise invalid("max_cpu", "must be at least reserved_cpu")
        memory = _check_size(_now(reserved_memory), "reserved_memory")
        if memory < _MIN_MEMORY:
            raise invalid("reserved_memory", "must be at least 6Mi")
        most = memory if max_memory == "reserved" else _now(max_memory)
        limit = None if most is None else _check_size(most, "max_memory")
        if limit is not None and limit < memory:
            raise invalid("max_memory", "must be at least reserved_memory")
        files = _contents(files, "files")
        grace = _check_duration(_now(stop_timeout), "stop_timeout")
        labels = _check_labels(labels, "labels")
        requires = _check_labels(requires, "requires")
        grants = _sequence(connects_to, "connects_to", "app IDs")
        seen: set[str] = set()
        for i, target in enumerate(grants):
            at = _index("connects_to", i)
            app_id = _check_dns_label(_check_string(target, at).removesuffix("/udp"), at)
            if isinstance(self, App) and app_id == id:
                raise invalid(at, "cannot grant access to itself")
            if target in seen:
                raise invalid(at, "duplicate grant")
            seen.add(target)
        self._set(
            id=id, image=image, command=tuple(argv) if argv else None, env=env,
            reserved_cpu=cpu / 1000, max_cpu=None if cap is None else cap / 1000,
            reserved_memory=format_size(memory), max_memory=None if limit is None else format_size(limit),
            files=files, stop_timeout=format_duration(grace), labels=MappingProxyType(labels),
            requires=MappingProxyType(requires), connects_to=tuple(grants),
            _follow=frozenset(
                name for name, value in zip(_MAXIMUMS, (max_cpu, max_memory)) if value == "reserved"
            ),
        )

    @staticmethod
    def _template(fields: _Fields) -> JSON:
        return {
            "id": fields.need("id"), "image": _read_image(fields.need("image")), "command": fields.get("command"),
            "env": _read_map(fields.optional("env"), "env", _read_env_value),
            "reserved_cpu": fields.get("reserved_cpu", 0.25), "max_cpu": _maximum_in(fields.get("max_cpu"), "max_cpu"),
            "reserved_memory": _size_in(fields.get("reserved_memory", "256Mi"), "reserved_memory"),
            "max_memory": _size_in(_maximum_in(fields.get("max_memory"), "max_memory"), "max_memory"),
            "files": _read_map(fields.optional("files"), "files", _read_env_value),
            "stop_timeout": _duration_in(fields.get("stop_timeout", "30s"), "stop_timeout"),
            "labels": fields.optional("labels"), "requires": fields.optional("requires"),
            "connects_to": fields.optional("connects_to"),
        }

    def _wire_image(self) -> str | JSON:
        if isinstance(self.image, PrivateImage):
            return self.image.to_dict()
        return {"builtin": self.image.removeprefix(_BUILTIN)} if _is_builtin(self.image) else self.image

    def _wire_maximum(self, name: str, value: float | int | None) -> float | int | str | None:
        return None if name in self._follow else _UNLIMITED if value is None else value

    def to_dict(self) -> JSON:
        most = None if self.max_memory is None else parse_size(self.max_memory)
        return {
            "id": self.id, "image": self._wire_image(),
            "command": list(self.command) if self.command else None,
            "env": _values(self.env), "reserved_cpu": self.reserved_cpu,
            "max_cpu": self._wire_maximum("max_cpu", self.max_cpu),
            "reserved_memory": parse_size(self.reserved_memory),
            "max_memory": self._wire_maximum("max_memory", most),
            "files": _values(self.files), "stop_timeout": parse_duration_ms(self.stop_timeout),
            "labels": dict(self.labels), "requires": dict(self.requires), "connects_to": list(self.connects_to),
        }

    def _canonical(self) -> JSON:
        data = self.to_dict()
        if isinstance(self.image, PrivateImage):
            data["image"] = self.image._canonical()
        elif not _is_builtin(self.image):
            data["image"] = _normalize_image(self.image)
        data["max_cpu"] = data["max_cpu"] or data["reserved_cpu"]
        data["max_memory"] = data["max_memory"] or data["reserved_memory"]
        data["connects_to"] = sorted(self.connects_to)
        return data

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.id!r}, image={self.image!r})"


def _read_route(value: object, path: str) -> Route:
    if isinstance(value, str):
        return _within(path, lambda: Route(value))
    return Route._read(value, path)


class _AppChanges(TypedDict, total=False):
    """The constructor inputs that can be supplied to App.replace."""

    id: str
    image: str | PrivateImage
    command: Sequence[str] | None
    env: Mapping[str, str | Secret] | None
    reserved_cpu: float
    max_cpu: float | Literal["reserved"] | None
    reserved_memory: Size
    max_memory: Size | Literal["reserved"] | None
    files: Mapping[str, str | Secret] | None
    stop_timeout: Duration
    labels: Mapping[str, str] | None
    requires: Mapping[str, str] | None
    connects_to: Sequence[str] | None
    port: int | None
    health: str | None
    metrics_port: int | None
    routes: Sequence[str | Route] | None
    volumes: Mapping[str, Volume] | None
    scale: int | Autoscale
    max_runtime: Duration | None
    rollout: Rollout | None


class App(_Workload):
    """A service or portless worker with an optional runtime limit per activation.

    ``rollout``: how new versions reach the visitors of its routes, a :class:`Rollout`. ``None``:
    everybody gets one within seconds, and it goes back by itself if it breaks in the first ten.

    Each pod reserves ``reserved_cpu`` and ``reserved_memory``. ``max_cpu`` and ``max_memory`` are the
    most it may take, each by itself:

    - ``"reserved"``, the default: what the pod reserves. The attribute is that number:
      ``App("web", image="nginx").max_cpu == 0.25``.
    - Cores or a size: at least what the pod reserves.
    - ``None``: no maximum. The pod may take all that is free on its machine. Without a memory maximum,
      a program that leaks memory takes what its machine has free before it is stopped.

    ``None`` needs nca 1.3.1 on every machine of the cluster. Update every client of this cluster to
    1.3.1 before you use it: an older SDK fails when it reads or lists an app or job without a maximum.
    """

    port: int | None
    health: str | None
    metrics_port: int | None
    routes: tuple[Route, ...]
    volumes: Mapping[str, Volume]
    scale: int | Autoscale
    max_runtime: Duration | None
    rollout: Rollout | None

    def __init__(
        self,
        id: str,
        *,
        image: str | PrivateImage,
        command: Sequence[str] | None = None,
        env: Mapping[str, str | Secret] | None = None,
        reserved_cpu: float = 0.25,
        max_cpu: float | Literal["reserved"] | None = "reserved",
        reserved_memory: Size = "256Mi",
        max_memory: Size | Literal["reserved"] | None = "reserved",
        files: Mapping[str, str | Secret] | None = None,
        stop_timeout: Duration = "30s",
        labels: Mapping[str, str] | None = None,
        requires: Mapping[str, str] | None = None,
        connects_to: Sequence[str] | None = None,
        port: int | None = 8080,
        health: str | None = None,
        metrics_port: int | None = None,
        routes: Sequence[str | Route] | None = None,
        volumes: Mapping[str, Volume] | None = None,
        scale: int | Autoscale = 1,
        max_runtime: Duration | None = None,
        rollout: Rollout | None = None,
    ) -> None:
        super().__init__(
            id, image=image, command=command, env=env, reserved_cpu=reserved_cpu, max_cpu=max_cpu,
            reserved_memory=reserved_memory, max_memory=max_memory, files=files, stop_timeout=stop_timeout,
            labels=labels, requires=requires, connects_to=connects_to,
        )
        if _is_builtin(self.image):
            raise invalid("image", _ONLY_RESPONDERS)
        if port is not None:
            _check_port(port, "port")
        if health is not None:
            if port is None:
                raise invalid("health", "requires a port")
            if (not isinstance(health, str) or not health.startswith("/") or len(health) > 1024
                    or "?" in health or "#" in health or any(c.isspace() or _is_control(c) for c in health)):
                raise invalid("health", "must be an HTTP path of at most 1024 characters")
        if metrics_port is not None and _check_port(metrics_port, "metrics_port") == port:
            raise invalid("metrics_port", "must differ from port")

        ingress = _sequence(routes, "routes", "domains or Routes")
        if ingress and port is None:
            raise invalid("routes", "require a port")
        seen: set[tuple[str, str]] = set()
        for i, item in enumerate(ingress):
            at = _index("routes", i)
            if _route_lead(item) in seen:
                raise invalid(at, "duplicate domain and path")
            route = _read_route(item, at) if isinstance(item, str) else _now(item)
            if not isinstance(route, Route):
                raise invalid(at, "must be a domain or Route")
            if (route.domain, route.path) in seen:
                raise invalid(at, "duplicate domain and path")
            seen.add((route.domain, route.path))
            ingress[i] = route

        mounts = _mapping(volumes, "volumes", "paths to Volumes")
        names: set[str] = set()
        paths: list[str] = []
        for mount in _string_keys(mounts, "volumes", "keys must be container paths"):
            at = _key("volumes", mount)
            _check_volume_path(mount, at)
            if _volume_lead(mounts[mount]) in names:
                raise invalid(_field(at, "name"), "duplicate volume name")
            volume = mounts[mount] = _now(mounts[mount])
            if not isinstance(volume, Volume):
                raise invalid(at, "must be a Volume")
            if volume.name in names:
                raise invalid(_field(at, "name"), "duplicate volume name")
            names.add(volume.name)
            paths.append(mount)

        if paths:
            for file in self.files:
                _check_path(file, _key("files", file), paths)

        scale = _now(scale, metrics_port is not None, bool(ingress))
        if isinstance(scale, Autoscale):
            for i, rule in enumerate(scale.rules):
                if rule.type == "requests" and not ingress:
                    raise invalid(f"scale.rules[{i}].type", _NEEDS_ROUTE)
                if rule.source == "app" and metrics_port is None:
                    raise invalid(f"scale.rules[{i}].source", _NEEDS_METRICS_PORT)
            # Callers can be deployed later, so a primary port is enough to wake the app.
            if scale.min == 0 and port is None and not any(
                rule.source == "external" and rule.aggregation == "total" for rule in scale.rules
            ):
                raise invalid(
                    "scale.min",
                    "min=0 needs a primary port or a custom rule with source=\"external\" and aggregation=\"total\"",
                )
        else:
            _check_int(scale, "scale", minimum=0)
        if max_runtime is not None:
            max_runtime = format_duration(_check_duration(_now(max_runtime), "max_runtime"))
        rollout = _now(rollout)
        if rollout is not None:
            if not isinstance(rollout, Rollout):
                raise invalid("rollout", "must be a Rollout")
            if not ingress:
                raise invalid("rollout", "needs a route: its steps are shares of the visitors")
            for mount in _string_keys(mounts, "volumes", "keys must be container paths"):
                if mounts[mount].type in ("local", "persistent"):
                    raise invalid(
                        "rollout",
                        f"does not work with the {mounts[mount].type} volume at {mount}: "
                        "both versions would need the same disk",
                    )
        self._set(port=port, health=health, metrics_port=metrics_port, routes=tuple(ingress),
                  volumes=MappingProxyType(mounts), scale=scale, max_runtime=max_runtime, rollout=rollout)

    def replace(self, **changes: Unpack[_AppChanges]) -> App:
        """Return a new, validated declaration without contacting the cluster.

        Omitted fields keep their values, including ``id``. Each supplied field
        replaces its entire value. The new declaration has no server version.
        """
        fields = {name: getattr(self, name) for name in _AppChanges.__annotations__}
        fields.update(dict.fromkeys(self._follow, "reserved"))
        fields.update(changes)
        return App(**fields)

    def to_dict(self) -> JSON:
        return {
            **super().to_dict(), "port": self.port, "health": self.health, "metrics_port": self.metrics_port,
            "routes": [route.to_dict() for route in self.routes],
            "volumes": {path: volume.to_dict() for path, volume in self.volumes.items()},
            "scale": self.scale.to_dict() if isinstance(self.scale, Autoscale) else self.scale,
            "max_runtime": None if self.max_runtime is None else parse_duration_ms(self.max_runtime),
            # Left out, so that a cluster that does not know it yet takes the app.
            **({} if self.rollout is None else {"rollout": self.rollout.to_dict()}),
        }

    def _canonical(self) -> JSON:
        data = super()._canonical()
        if isinstance(self.scale, Autoscale):
            data["scale"] = self.scale._canonical()
        if self.rollout is not None:
            data["rollout"] = self.rollout._canonical()
        data["routes"] = [r.to_dict() for r in sorted(self.routes, key=lambda route: route.id)]
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS + (
            "port", "health", "metrics_port", "routes", "volumes", "scale", "max_runtime", "rollout",
        ))
        given = fields.get("scale", 1)
        rollout = fields.get("rollout")
        scale: Any = _Later(partial(Autoscale._read, given, "scale")) if isinstance(given, Mapping) else given
        return fields.build(path, lambda: cls(
            **cls._template(fields), port=fields.get("port", 8080), health=fields.get("health"),
            metrics_port=fields.get("metrics_port"), routes=_read_list(fields.optional("routes"), "routes", _read_route),
            volumes=_read_map(fields.optional("volumes"), "volumes", Volume._read),
            scale=scale,
            max_runtime=_duration_in(fields.get("max_runtime"), "max_runtime"),
            rollout=None if rollout is None else cast(Any, _nested(Rollout._read, rollout, "rollout")),
        ))


def _subscriptions(
    value: object, field: str, infrastructure: bool, *, job: bool = False, overlap: bool = True
) -> tuple[str, ...]:
    """Event types and ``prefix.*`` patterns. ``overlap``: two patterns that match a common event
    are refused (a job, an infrastructure webhook); otherwise only an exact repeat is."""
    items = _sequence(_now(value), field, "event types")
    if not items:
        raise invalid(field, "must name at least one event type or pattern")
    # A controller tick is private to the pool owner. It never appears in the public event stream.
    if "nat.reconcile" in items:
        if not (job and infrastructure and len(items) == 1):
            raise invalid(field, "nat.reconcile must be the only event of an infrastructure job")
        return ("nat.reconcile",)
    covered: set[str] = set()
    listed: set[str] = set()
    for i, item in enumerate(items):
        at = _index(field, i)
        pattern = _check_event(item, at)
        events = {e for e in _EVENT_TYPES if e.startswith(pattern[:-1])} if pattern.endswith(".*") else {pattern}
        if infrastructure and pattern not in _ACTIONABLE and not pattern.startswith("volume."):
            raise invalid(at, "infrastructure responders take capacity.needed, machine.idle, machine.lost and volume.*")
        if overlap and events & covered:
            raise invalid(at, "overlapping event patterns")
        if pattern in listed:
            raise invalid(at, "listed twice")
        covered.update(events)
        listed.add(pattern)
    return tuple(items)


class Job(_Workload):
    """Run a command manually, on a schedule or on matching committed events.

    ``infrastructure=True`` makes it a responder: it runs on a controller and answers what the
    cluster asks for (``capacity.needed``, ``machine.idle``, ``machine.lost``, ``volume.*``) with a
    key for that one request. The NAT pool uses ``nat.reconcile`` as its sole trigger.
    ``aws_role=True`` (only with ``infrastructure=True``)
    also gives each run the AWS rights of its controller, as the environment variables
    ``AWS_REGION``, ``AWS_DEFAULT_REGION``, ``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``,
    ``AWS_SESSION_TOKEN`` and ``NCA_INSTANCE_ID``. The keys are short-lived and appear in no
    declaration, log or event. A variable that ``env`` sets wins. For ready-made responders see
    ``nabedra_container_apps.aws``.

    ``reserved_cpu``, ``max_cpu``, ``reserved_memory`` and ``max_memory`` are those of :class:`App`.

    A job from ``cluster.jobs`` also has ``version``, ``paused``, ``incarnation`` and, when its image
    is one that is built into ``nca``, ``resolved_image``: the image with its digest that runs now.
    """

    paused: bool | None = None
    incarnation: int | None = None
    resolved_image: str | None = None
    schedule: str | None
    timezone: str | None
    on: tuple[str, ...]
    infrastructure: bool
    aws_role: bool
    timeout: Duration
    retries: int | None
    overlap: Literal["skip", "allow"] | None
    _schedule: int | str | None

    def __init__(
        self,
        id: str,
        *,
        image: str | PrivateImage,
        command: Sequence[str] | None = None,
        env: Mapping[str, str | Secret] | None = None,
        reserved_cpu: float = 0.25,
        max_cpu: float | Literal["reserved"] | None = "reserved",
        reserved_memory: Size = "256Mi",
        max_memory: Size | Literal["reserved"] | None = "reserved",
        files: Mapping[str, str | Secret] | None = None,
        stop_timeout: Duration = "30s",
        labels: Mapping[str, str] | None = None,
        requires: Mapping[str, str] | None = None,
        connects_to: Sequence[str] | None = None,
        schedule: str | None = None,
        timezone: str | None = None,
        on: Sequence[str] | None = None,
        infrastructure: bool = False,
        aws_role: bool = False,
        timeout: Duration = "1h",
        retries: int | None = None,
        overlap: Literal["skip", "allow"] | None = None,
    ) -> None:
        super().__init__(
            id, image=image, command=command, env=env, reserved_cpu=reserved_cpu, max_cpu=max_cpu,
            reserved_memory=reserved_memory, max_memory=max_memory, files=files, stop_timeout=stop_timeout,
            labels=labels, requires=requires, connects_to=connects_to,
        )
        if infrastructure is True:
            if self.requires:
                raise invalid("requires", "controller jobs do not support placement requirements")
            if self.connects_to:
                raise invalid("connects_to", "controller jobs cannot grant traffic")
        normalized = None if schedule is None else _check_schedule(schedule, "schedule")
        if schedule is not None and on is not None:
            raise invalid("schedule", "cannot combine events and a schedule")
        if isinstance(normalized, str):
            timezone = "UTC" if timezone is None else timezone
            if not isinstance(timezone, str) or len(timezone) > 255 or not _TIMEZONE.fullmatch(timezone):
                raise invalid("timezone", "must be an IANA time zone name")
            never = _cron_never_occurs(normalized, timezone)
            if never is not None:
                raise invalid("schedule", never)
        elif timezone is not None:
            raise invalid("timezone", "requires a calendar expression")
        events = () if on is None else _subscriptions(on, "on", infrastructure is True, job=True)
        if _check_bool(infrastructure, "infrastructure") and not events:
            raise invalid("infrastructure", "requires event mode")
        if _is_builtin(self.image) and not infrastructure:
            raise invalid("image", _ONLY_RESPONDERS)
        if _check_bool(aws_role, "aws_role") and not infrastructure:
            raise invalid("aws_role", "requires infrastructure=True: the rights are those of the controller it runs on")
        timeout = format_duration(_check_duration(_now(timeout), "timeout"))
        if events:
            if retries is not None:
                raise invalid("retries", "event jobs have their own retry policy")
        else:
            retries = _check_int(0 if retries is None else retries, "retries", minimum=0)
        if schedule is None:
            if overlap is not None:
                raise invalid("overlap", "requires a schedule")
        else:
            overlap = "skip" if overlap is None else overlap
            _check_choice(overlap, "overlap", ("skip", "allow"))
        self._set(schedule=schedule, timezone=timezone, on=events, infrastructure=infrastructure, aws_role=aws_role,
                  timeout=timeout, retries=retries, overlap=overlap, _schedule=normalized)

    def to_dict(self) -> JSON:
        data = super().to_dict()
        data["schedule"] = self.schedule
        if self.timezone is not None:
            data["timezone"] = self.timezone
        if self.on:
            data["on"] = list(self.on)
        data["infrastructure"] = self.infrastructure
        if self.aws_role:
            data["aws_role"] = True
        data["timeout"] = parse_duration_ms(self.timeout)
        if self.retries is not None:
            data["retries"] = self.retries
        if self.overlap is not None:
            data["overlap"] = self.overlap
        return data

    def _canonical(self) -> JSON:
        data = super()._canonical()
        data["schedule"] = self._schedule
        if self.on:
            data["on"] = sorted(self.on)
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS + (
            "schedule", "timezone", "on", "infrastructure", "timeout", "retries", "overlap", "aws_role",
        ))
        return fields.build(path, lambda: cls(
            **cls._template(fields), schedule=fields.get("schedule"), timezone=fields.optional("timezone"),
            on=fields.optional("on"), infrastructure=fields.get("infrastructure", False),
            timeout=_duration_in(fields.get("timeout", "1h"), "timeout"), retries=fields.optional("retries"),
            overlap=fields.optional("overlap"), aws_role=fields.get("aws_role", False),
        ))


class Webhook(_Resource):
    """Send signed events to an HTTPS endpoint."""

    id: str
    url: str
    events: tuple[str, ...]
    secret: Secret
    infrastructure: bool

    def __init__(
        self, id: str, *, url: str, events: Sequence[str], secret: Secret, infrastructure: bool = False,
    ) -> None:
        id = _check_dns_label(_now(id), "id")
        url = _check_https_url(_now(url), "url")
        patterns = _subscriptions(events, "events", infrastructure is True, overlap=infrastructure is True)
        secret = _now(secret)
        if not isinstance(secret, Secret):
            raise invalid("secret", "must be a Secret reference")
        secret._unrestricted("secret")
        self._set(id=id, url=url, events=patterns, secret=secret,
                  infrastructure=_check_bool(infrastructure, "infrastructure"))

    def to_dict(self) -> JSON:
        return {"id": self.id, "url": self.url, "events": list(self.events), "secret": self.secret.to_dict(),
                "infrastructure": self.infrastructure}

    def _canonical(self) -> JSON:
        data = self.to_dict()
        data["events"] = sorted(self.events)
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("id", "url", "events", "secret", "infrastructure"))
        return fields.build(path, lambda: cls(
            fields.need("id"), url=fields.need("url"), events=fields.need("events"),
            secret=fields.spec("secret", Secret._read), infrastructure=fields.get("infrastructure", False),
        ))

    def __repr__(self) -> str:
        return f"Webhook({self.id!r}, events={list(self.events)!r})"


# ── usage webhook ──────────────────────────────────────────────────────────────────────────

_EVERY_MIN_MS = 10_000
_EVERY_MAX_MS = 3_600_000


class UsageWebhook(_Resource):
    """The cluster's one receiver of usage records; deployed in a batch like any declaration and
    read with ``cluster.usage.get()``.

    Every ``every`` (``"10s"`` to ``"1h"``) the cluster posts the usage measured since the last
    report to ``url`` as signed batches of records, retried until the receiver answers ``2xx``
    (``webhook.verify_usage`` checks and reads one). ``url`` follows the rules of a
    :class:`Webhook` URL and ``secret`` names the signing key. ``split_by`` is a label key: no
    request mixes two values of it. Wire form:
    ``{"url": "https://...", "secret": {"secret": "<name>"}, "every": 60000, "split_by": null}``.
    """

    url: str
    secret: Secret
    every: Duration
    split_by: str | None

    def __init__(self, *, url: str, secret: Secret, every: Duration = "60s", split_by: str | None = None) -> None:
        url = _check_https_url(_now(url), "url")
        secret = _now(secret)
        if not isinstance(secret, Secret):
            raise invalid("secret", "must be a Secret reference")
        secret._unrestricted("secret")
        ms = _check_duration(_now(every), "every")
        if not _EVERY_MIN_MS <= ms <= _EVERY_MAX_MS:
            raise invalid("every", "must be from 10s to 1h")
        key = None if split_by is None else _check_label_key(split_by, "split_by")
        self._set(url=url, secret=secret, every=format_duration(ms), split_by=key)

    def to_dict(self) -> JSON:
        return {"url": self.url, "secret": self.secret.to_dict(), "every": parse_duration_ms(self.every),
                "split_by": self.split_by}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("url", "secret", "every", "split_by"))
        return fields.build(path, lambda: cls(
            url=fields.need("url"), secret=fields.spec("secret", Secret._read),
            every=_duration_in(fields.get("every", 60_000), "every"), split_by=fields.get("split_by"),
        ))

    def __repr__(self) -> str:
        return _call(
            "UsageWebhook",
            [],
            [
                ("url", self.url, object()),
                ("secret", self.secret, object()),
                ("every", self.every, "1m"),
                ("split_by", self.split_by, None),
            ],
        )


# ── machine scale ──────────────────────────────────────────────────────────────────────────


class MachineScale(_Resource):
    """The cluster's bounds on its number of workers (controllers are never counted); one per
    cluster, deployed in a batch like any declaration and read with
    ``cluster.machine_scale.get()``.

    ``0 <= min <= max``, ``max >= 1``. Below ``min`` the cluster emits ``capacity.needed`` with
    ``reason: "min"``; at ``max`` it emits none. ``min == max`` is a fixed fleet. A responder for
    ``capacity.needed`` requires one. Wire form: ``{"min": 2, "max": 20}``.

    Set ``zones`` to three or more distinct zone names to spread replicated apps. The
    cluster verifies them against the worker subnets. An omitted or empty sequence
    changes only the bounds, preserving any deployed zone policy.
    """

    min: int
    max: int
    zones: tuple[str, ...]

    def __init__(self, *, min: int = 0, max: int, zones: Sequence[str] | None = None) -> None:
        lowest = _check_int(_now(min), "min", minimum=0)
        highest = _check_int(_now(max), "max", minimum=1)
        if lowest > highest:
            raise invalid("min", "must be at most max")
        names = _sequence(_now(zones), "zones", "zone names")
        seen: set[str] = set()
        for i, name in enumerate(names):
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", name):
                raise invalid(_index("zones", i), 'must be a zone name such as "eu-west-1a"')
            if name in seen:
                raise invalid(_index("zones", i), "listed twice")
            seen.add(name)
        if names and len(names) < 3:
            raise invalid("zones", "must name at least three distinct zones")
        self._set(min=lowest, max=highest, zones=tuple(names))

    def to_dict(self) -> JSON:
        data: JSON = {"min": self.min, "max": self.max}
        if self.zones:
            data["zones"] = list(self.zones)
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("min", "max", "zones"))
        lowest = fields.optional("min")
        highest = fields.need("max")
        zones = fields.optional("zones")
        return fields.build(path, lambda: cls(min=0 if lowest is None else lowest, max=highest, zones=zones))

    def __repr__(self) -> str:
        return _call("MachineScale", [], [("min", self.min, 0), ("max", self.max, object()), ("zones", self.zones, ())])


# ── updates ────────────────────────────────────────────────────────────────────────────────


class Updates(_Resource):
    """Whether the cluster updates ``nca`` by itself, and from where; one per cluster, deployed in
    a batch like any declaration and read with ``cluster.updates.status()``.

    Without one a cluster checks for a newer release once a day and installs it on every machine
    while apps keep running. ``automatic=False`` leaves that to ``cluster.updates.start()``.
    ``source`` is the HTTPS URL of a release directory such as a mirror (no user name, password
    or query); ``None`` is the default source. ``Updates()`` goes back to the defaults. Wire form:
    ``{"automatic": true, "source": null}``.
    """

    automatic: bool
    source: str | None

    def __init__(self, *, automatic: bool = True, source: str | None = None) -> None:
        automatic = _now(automatic)
        if not isinstance(automatic, bool):
            raise invalid("automatic", "must be True or False")
        url = _now(source)
        if url is not None:
            url = _check_https_url(url, "source")
            if "?" in url:
                raise invalid("source", "must not have a query ('?')")
        self._set(automatic=automatic, source=url)

    def to_dict(self) -> JSON:
        return {"automatic": self.automatic, "source": self.source}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("automatic", "source"))
        return fields.build(path, lambda: cls(automatic=fields.get("automatic", True), source=fields.get("source")))

    def __repr__(self) -> str:
        return _call("Updates", [], [("automatic", self.automatic, True), ("source", self.source, None)])


class Sandboxes(_Resource):
    """Optional cluster-wide domain and storage for sandbox disks."""

    domain: str | None
    store: Bucket | None

    def __init__(self, *, domain: str | None = None, store: Bucket | None = None) -> None:
        from .aws import Bucket

        if domain is not None:
            domain = _hostname(domain, "domain")
            if "." not in domain or len(domain) > 206:
                raise invalid("domain", "supply a DNS domain with at least two labels and at most 206 characters")
        store = _now(store)
        if store is not None and not isinstance(store, Bucket):
            raise invalid("store", "supply an aws.Bucket")
        self._set(domain=domain, store=store)

    def to_dict(self) -> JSON:
        return {"domain": self.domain, "store": self.store.to_dict() if self.store else None}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        from .aws import Bucket

        fields = _Fields(data, path, ("domain", "store"))
        store = None if fields.get("store") is None else fields.spec("store", Bucket._read)
        return fields.build(path, lambda: cls(domain=fields.get("domain"), store=store))

    def __repr__(self) -> str:
        return _call("Sandboxes", [], [("domain", self.domain, None), ("store", self.store, None)])
