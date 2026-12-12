"""Declarations: the values you build and deploy (plan: ``cluster/app.md`` and its submodules,
``connections.md``, ``crons.md``, ``webhooks.md``, ``secrets.md``, ``usage.md``; wire:
``docs/api/v2.md`` §7 and §8).

Every class here validates its arguments when it is built and raises
:class:`~nabedra_container_apps.ValidationError` with the field path of v2.md §5 (relative to the
object being built: ``PodSpec(memory="1Ki")`` fails at ``memory``; ``App.from_dict(...)`` reports
``pod_spec.memory``). Only the first defect is reported, in document order (v2.md §5): the fields
in the order of v2.md §7, a field before the fields inside it, list items by index and map
entries (``env``, ``volumes``, ``labels``, ``match``) by key, whether the object is built with
keywords, from nested objects already built, or by ``from_dict``. Only rules that do not depend
on cluster state are checked locally; the daemon checks the rest (secrets and apps that must
exist, volume handlers, controller room).

Conventions shared by every class:

- ``to_dict()`` returns the wire JSON of v2.md §7: every field, defaults filled, ``None`` as
  ``null``, sizes as integer bytes, durations as integer milliseconds. Derived properties
  (``Route.id``, ``Connection.id``) are not emitted. ``Cls.from_dict(data)`` reads that form (and
  what the server returns from ``get``), applies the defaults of omitted fields, also accepts size
  and duration strings, and rejects unknown fields. ``from_dict(x.to_dict()) == x``.
- Objects are read-only. Lists you pass are stored as tuples and mappings as read-only mappings,
  both copied, so changing your list or dict afterwards changes nothing. ``None`` for a list or
  mapping means an empty one.
- Sizes and durations are stored in their canonical spelling: ``memory="0.5Gi"`` reads back as
  ``"512Mi"``, ``timeout="300s"`` as ``"5m"`` (v2.md §1). CPU is stored in whole millicores.
- Equality and hashing follow the daemon's no-op rules (v2.md §8): two declarations are equal when
  the daemon would treat deploying one over the other as a no-op apart from image pinning, so
  ``PodSpec("postgres") == PodSpec("docker.io/library/postgres:latest")`` and the order of routes,
  handlers, env, labels and Autoscale rules does not matter, while ``command`` and price rules keep
  their order.
- A :class:`Secret` is a reference by name. No ``repr``, ``to_dict()`` or error message contains a
  secret value, and ``repr`` hides plain ``env`` values too.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Self, TypeVar
from urllib.parse import urlsplit

from ._units import JSON, Duration, Size, format_duration, format_size, invalid, parse_duration_ms, parse_size
from .errors import ValidationError

__all__ = [
    "Secret",
    "PodSpec",
    "Metric",
    "Autoscale",
    "Route",
    "Volume",
    "Handler",
    "App",
    "Connection",
    "Cron",
    "Webhook",
    "Price",
    "PriceSheet",
]

_T = TypeVar("_T")

_U32_MAX = 2**32 - 1
_MIN_MEMORY = 6 * 2**20  # Docker's minimum (v2.md §7.1)

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LABEL_KEY = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_METRIC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_:]{0,127}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_PRICE = re.compile(r"[0-9]+(?:\.[0-9]{1,18})?")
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

# Committed event types (v2.md §12.2) and the prefixes of "<prefix>.*" patterns. ``webhook.test``
# is never committed, so nothing can subscribe to it.
_EVENT_TYPES = frozenset(
    {
        "app.created", "app.updated", "app.ready", "app.degraded", "app.stopped", "app.deleted",
        "pod.scheduled", "pod.started", "pod.ready", "pod.draining", "pod.stopped", "pod.failed",
        "machine.joined", "machine.ready", "machine.suspected", "machine.lost", "machine.drained",
        "machine.left", "machine.idle",
        "capacity.needed",
        "volume.create", "volume.attach", "volume.detach", "volume.resize", "volume.delete",
        "route.ready", "route.failed",
        "run.started", "run.succeeded", "run.failed", "run.cancelled",
    }
)  # fmt: skip
_EVENT_PREFIXES = ("app", "pod", "machine", "capacity", "volume", "route", "run")

_MONTH_DAYS = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)  # by month number; February 29 apart
# The five fields of a cron expression (v2.md §7.3), as the daemon has them (``jobs::CRONTAB_FIELDS``):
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


# ── paths (v2.md §5) ────────────────────────────────────────────────────────────────────────


def _field(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _index(path: str, index: int) -> str:
    return f"{path}[{index}]"


def _key(path: str, key: str) -> str:
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _moved(prefix: str, error: ValidationError) -> ValidationError:
    """``error`` re-rooted under ``prefix`` (``memory`` under ``pod_spec`` is ``pod_spec.memory``)."""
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
    """Cores as whole millicores: positive and a multiple of 0.001 (v2.md §1)."""
    cores = _check_number(value, path)
    if cores <= 0:
        raise invalid(path, "must be greater than 0")
    if cores > 1e12:
        raise invalid(path, "is too large")
    milli = round(cores * 1000)
    if abs(cores * 1000 - milli) > 1e-6 or milli < 1:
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
    """The keys of a mapping field in document order (v2.md §5: map entries by key), after
    checking that every key is a string (a defect of the field itself, reported at ``path``)."""
    if any(not isinstance(key, str) for key in entries):
        raise invalid(path, reason)
    return sorted(entries)


def _check_labels(value: object, path: str) -> dict[str, str]:
    """Labels (v2.md §1): keys 1-63 of ``[a-z0-9]([a-z0-9._-]*[a-z0-9])?``, values at most 255
    characters without control characters. Checked by key; returned in the caller's order."""
    given = _mapping(value, path, "label keys to values")
    for key in _string_keys(given, path, "label keys must be strings"):
        item = given[key]
        at = _key(path, key)
        if not 1 <= len(key) <= 63 or _LABEL_KEY.fullmatch(key) is None:
            raise invalid(at, "a label key is 1-63 characters of a-z, 0-9 and inner '.', '_' or '-'")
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
    """The image reference as the daemon compares it (v2.md §8.3): ``postgres`` is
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
    """An event type of v2.md §12 or a ``"<prefix>.*"`` pattern."""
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


def _check_price(value: object, path: str) -> str:
    if not isinstance(value, str) or _PRICE.fullmatch(value) is None:
        raise invalid(path, "must be a decimal string such as \"0.040\" (at most 18 decimals)")
    return value


def _canonical_price(value: str) -> str:
    """``"0.040"`` and ``"0.04"`` are the same price (v2.md §8.6)."""
    return format(Decimal(value).normalize(), "f")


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
    ``ValueError`` saying why it is not in the grammar of v2.md §7.3: a comma-separated list of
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
# The daemon's rule ported (``daemon/src/v2/validate/cron.rs`` ``occurs``): it asks its scheduler's
# calendar (``jobs::next_after``: the ``cron`` crate, with ``chrono-tz``) for the next occurrence
# after now, in ``timezone`` (UTC when the zone is unknown), and refuses the expression at
# ``schedule`` when there is none. What decides the verdict, as the daemon has it:
#
# - each field is the set of values it selects (``_cron_values``, the daemon's ``jobs::crontab``,
#   which hands the ``cron`` crate these sets as explicit lists); in the day of week 7 is Sunday,
#   as 0 is (``*/2`` and ``0-7/2`` are 0, 2, 4, 6; ``5-7`` is Friday to Sunday);
# - a day matches when its day of month AND its day of week are both in their sets (v2.md §7.3:
#   not classic cron's "either" rule), in a month of its real length (February has 29 days in a
#   year divisible by 4, except a century not divisible by 400);
# - the calendar ends with the year 2100, and the zone rules (from tzdb) change the clocks only
#   up to 2099: from 2100 on, a zone keeps the offset it had at the end of 2099;
# - a matched local time that the clocks skip counts at the first instant after the gap, except
#   for an expression whose minute or hour field starts with ``*``: there it does not count.
#
# Only an expression that matches no valid date at all (``0 0 30 2 *``, ``0 0 31 4 *``) or, with a
# ``*`` minute or hour, only local times inside daylight-saving gaps (``* 2 31 3 0`` in
# ``Europe/Madrid``: March 31 is a Sunday only in years where it is the last Sunday, and 2:xx is
# skipped then), never occurs. Without the zone's rules on this machine (no tzdb) the expression
# is evaluated in UTC; the daemon evaluates it in the zone, so only the second kind can then
# differ.

_CRON_LAST_YEAR = 2100
_UTC = _dt.timezone.utc
_ZONE_RULES_END = _dt.datetime(_CRON_LAST_YEAR, 1, 1, tzinfo=_UTC)


def _cron_zone(name: object) -> Any:
    """The zone an expression is evaluated in: ``None`` for UTC, also for a name this machine's
    tzdb does not know."""
    if not isinstance(name, str) or name == "UTC" or _TIMEZONE.fullmatch(name) is None:
        return None
    try:
        import zoneinfo

        return zoneinfo.ZoneInfo(name)
    except Exception:  # unknown zone, or no tzdb here
        return None


def _zone_missing(name: str) -> bool:
    """Whether this machine has a tzdb and ``name`` is not in it (the daemon then refuses the
    declaration at ``timezone``, before it asks whether the schedule occurs)."""
    if name == "UTC":
        return False
    try:
        import zoneinfo
    except ImportError:
        return False
    try:
        zoneinfo.ZoneInfo(name)
        return False
    except zoneinfo.ZoneInfoNotFoundError:
        pass
    except Exception:
        return False
    try:
        zoneinfo.ZoneInfo("Etc/UTC")  # a tzdb is there
    except Exception:
        return False
    return True


def _zone_instants(local: _dt.datetime, zone: Any) -> tuple[_dt.datetime, ...]:
    """The instants local wall time ``local`` names in ``zone``: one, two (it occurs twice; the
    earlier first) or none (the clocks skip it)."""
    if local.year >= _CRON_LAST_YEAR:
        offset = (_ZONE_RULES_END - _dt.timedelta(seconds=1)).astimezone(zone).utcoffset()
        assert offset is not None
        return ((local - offset).replace(tzinfo=_UTC),)
    found: list[_dt.datetime] = []
    for fold in (0, 1):
        instant = local.replace(tzinfo=zone, fold=fold).astimezone(_UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == local and instant not in found:
            found.append(instant)
    return tuple(sorted(found))


def _cron_instants(local: _dt.datetime, zone: Any, wild: bool) -> tuple[_dt.datetime, ...]:
    """The instants a matched local time fires at (``jobs::Calendar::instants``)."""
    if zone is None:
        return (local.replace(tzinfo=_UTC),)
    found = _zone_instants(local, zone)
    if found:
        return found if wild else found[:1]
    if wild:
        return ()
    for minutes in range(1, 2 * 24 * 60 + 1):  # the first whole local minute after the gap
        later = _zone_instants(local + _dt.timedelta(minutes=minutes), zone)
        if later:
            return later[:1]
    return ()


def _cron_never_occurs(expression: str, zone_name: object) -> str | None:
    """Why the five-field ``expression`` (each field already checked) never occurs, or ``None``
    when it has an occurrence after now."""
    fields = expression.split(" ")
    minutes, hours, days, months, weekdays7 = (sorted(_cron_values(text, field)) for text, field in zip(fields, _CRON_FIELDS))
    weekdays = {day % 7 for day in weekdays7}  # 0 Sunday; 7 is Sunday too
    minute, hour = fields[0], fields[1]
    wild = minute.startswith("*") or hour.startswith("*")
    # Only an expression with a `*` minute or hour can lose a matched local time to a gap; any
    # other one names an instant for every matched local time in every zone, and since a match
    # recurs within a few years the zone cannot change its verdict: it is evaluated in UTC, and
    # the zone's rules (`zoneinfo`, which loads `sysconfig`) are read only when they can matter.
    zone = _cron_zone(zone_name) if wild else None
    now = _dt.datetime.now(_UTC)
    local_now = now if zone is None else now.astimezone(zone)
    # Three hours before now, as the daemon's search does when the clocks go back soon; a local
    # time before now counts only if it names an instant after now.
    start = local_now.replace(tzinfo=None) - _dt.timedelta(hours=3, seconds=1)
    for year in range(start.year, _CRON_LAST_YEAR + 1):
        leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        for number in months:
            length = 29 if number == 2 and leap else _MONTH_DAYS[number]
            for day_of_month in days:
                if day_of_month > length:
                    break
                date = _dt.date(year, number, day_of_month)
                if date < start.date() or date.isoweekday() % 7 not in weekdays:
                    continue
                for h in hours:
                    for m in minutes:
                        local = _dt.datetime(year, number, day_of_month, h, m)
                        if local > start and any(t > now for t in _cron_instants(local, zone, wild)):
                            return None
    named = isinstance(zone_name, str) and zone_name != "UTC" and _TIMEZONE.fullmatch(zone_name) is not None
    where = f" in time zone {zone_name}" if named else ""
    return f"{json.dumps(expression)} never occurs: no date and time matches it{where}"


# ── reading wire JSON ──────────────────────────────────────────────────────────────────────
#
# ``from_dict`` reports the first defect in document order (v2.md §5, decision 59): the fields of
# a declaration in the order of v2.md §7, a field before the fields inside it, list items by
# index and map entries by key. ``Cls._read`` therefore never reads anything that can fail
# ahead of the constructor: a missing required field, a wire size or duration, and every nested
# declaration (one, or each item of a list or map) become a ``_Later``, which the constructor
# reads with ``_now`` when its checks reach that field. All paths inside ``_read`` are relative
# to the object being read; ``_within`` roots them.


class _Later:
    """A part of a ``from_dict`` input read when the constructor reaches its field. ``data``
    is the wire JSON of a nested declaration, for a parent rule that looks ahead into it
    (a duplicate route, volume name, handler event or autoscaling rule)."""

    __slots__ = ("_read", "data")

    def __init__(self, read: Callable[..., Any], data: object = None) -> None:
        self._read = read
        self.data = data

    def __call__(self, *context: Any) -> Any:
        return self._read(*context)


def _now(value: Any, *context: Any) -> Any:
    """``value``, or what it reads now when it is a :class:`_Later` (``context`` goes to the
    reader: an app's scale is read knowing whether its pod spec has a ``metrics_port``)."""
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
    return format_size(value)


def _ms_to_duration(value: object, path: str) -> Any:
    """A wire duration (integer milliseconds) as its ``Duration`` string."""
    if not _is_int(value):
        raise invalid(path, "must be an integer number of milliseconds")
    assert isinstance(value, int)
    if value <= 0:
        raise invalid(path, "must be positive")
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
    return {str(key): _nested(read, item, _key(name, str(key))) for key, item in value.items()}


def _ahead(item: object, names: Sequence[str]) -> Mapping[Any, Any] | None:
    """The wire JSON behind ``item`` when it is a nested declaration not read yet whose shape
    is valid (a JSON object with known fields only), else ``None``. A parent rule about the
    item's leading fields (a duplicate) uses it to report at that field before the item's later
    fields are read; when the shape or a leading field is wrong, reading the item reports it."""
    data = item.data if isinstance(item, _Later) else None
    if not isinstance(data, Mapping) or any(name not in names for name in data):
        return None
    return data


class _Fields:
    """One JSON object of a ``from_dict`` input: rejects unknown fields; a missing required
    field is reported when the constructor reaches it."""

    def __init__(self, data: object, path: str, names: Sequence[str]) -> None:
        if not isinstance(data, Mapping):
            raise invalid(path, "must be a JSON object")
        for name in data:
            if name not in names:
                raise invalid(_field(path, str(name)), "unknown field")
        self._data: Mapping[Any, Any] = data

    def need(self, name: str) -> Any:
        return self._data[name] if name in self._data else _refused(name, "required")

    def get(self, name: str, default: Any = None) -> Any:
        return self._data[name] if name in self._data else default

    def spec(self, name: str, read: Callable[[object, str], Any]) -> Any:
        """A required nested declaration, read at its turn."""
        return _nested(read, self._data[name], name) if name in self._data else _refused(name, "required")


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
    """Read-only declaration compared by its normalized form (v2.md §8)."""

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only; build a new one instead")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def _set(self, **values: object) -> None:
        for name, value in values.items():
            object.__setattr__(self, name, value)

    def to_dict(self) -> JSON:
        """The wire JSON of v2.md §7: every field, defaults filled, ``None`` as ``null``."""
        raise NotImplementedError

    @classmethod
    def from_dict(cls, data: JSON) -> Self:
        """Reads the wire JSON of v2.md §7 (``to_dict()`` output or a server answer). Omitted
        fields take their defaults; unknown fields and invalid values raise ``ValidationError``."""
        return cls._read(data, "")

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


class Secret(_Spec):
    """Reference to a stored secret by name, never its value (plan: ``secrets.md``). Values are
    set with ``cluster.secrets.set()``. Wire form: ``{"secret": "<name>"}``."""

    name: str

    def __init__(self, name: str) -> None:
        self._set(name=_check_dns_label(name, "name"))

    def to_dict(self) -> JSON:
        return {"secret": self.name}

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("secret",))
        name = fields.need("secret")
        # The wire field is "secret", the constructor's argument "name": check at the wire path.
        return _within(path, lambda: cls(_check_dns_label(_now(name), "secret")))

    def __repr__(self) -> str:
        return f"Secret({self.name!r})"


# ── PodSpec ────────────────────────────────────────────────────────────────────────────────


class PodSpec(_Spec):
    """What runs in each pod of an app, a handler run or a cron run (plan: ``app/pod_spec.md``).

    ``image``: a plain OCI reference; the daemon pins its digest at deploy. ``port``: where the
    process listens (``$PORT``). ``cpu``/``memory``: reserved, and the hard cap unless
    ``max_cpu``/``max_memory`` allow bursting. ``env``: plain strings or :class:`Secret`
    references. ``command``: argv replacing the image's entrypoint and cmd. ``health``: an HTTP
    path probed with ``?probe=ready|live`` (``None``: TCP check on ``port``). ``metrics_port``:
    scraped at ``/metrics`` for ``Metric.custom(source="app")`` rules.
    """

    image: str
    port: int
    cpu: float
    memory: Size
    max_cpu: float | None
    max_memory: Size | None
    env: Mapping[str, str | Secret]
    command: tuple[str, ...] | None
    health: str | None
    metrics_port: int | None

    def __init__(
        self,
        image: str,
        *,
        port: int = 8080,
        cpu: float = 0.25,
        memory: Size = "256Mi",
        max_cpu: float | None = None,
        max_memory: Size | None = None,
        env: Mapping[str, str | Secret] | None = None,
        command: Sequence[str] | None = None,
        health: str | None = None,
        metrics_port: int | None = None,
    ) -> None:
        image = _check_image(_now(image), "image")
        port = _check_port(port, "port")
        cpu_milli = _check_millicores(cpu, "cpu")
        memory_bytes = _check_size(_now(memory), "memory")
        if memory_bytes < _MIN_MEMORY:
            raise invalid("memory", "must be at least 6Mi")
        max_cpu_milli: int | None = None
        if max_cpu is not None:
            max_cpu_milli = _check_millicores(max_cpu, "max_cpu")
            if max_cpu_milli < cpu_milli:
                raise invalid("max_cpu", "must be at least cpu")
        max_memory = _now(max_memory)
        max_memory_bytes: int | None = None
        if max_memory is not None:
            max_memory_bytes = _check_size(max_memory, "max_memory")
            if max_memory_bytes < memory_bytes:
                raise invalid("max_memory", "must be at least memory")
        given = _mapping(env, "env", "variable names to strings or Secrets")
        for name in _string_keys(given, "env", "variable names must be strings"):
            at = _key("env", name)
            if _ENV_NAME.fullmatch(name) is None:
                raise invalid(at, "a variable name is letters, digits and '_', not starting with a digit")
            if name in ("PORT", "METRICS_PORT") or name.startswith("NCA_"):
                raise invalid(at, "PORT, METRICS_PORT and names starting with NCA_ are set by the daemon")
            value = given[name] = _now(given[name])
            if isinstance(value, str):
                if "\x00" in value:
                    raise invalid(at, "must not contain NUL characters")
            elif not isinstance(value, Secret):
                raise invalid(at, "must be a string or a Secret")
        variables: dict[str, str | Secret] = given  # checked by name, kept in the caller's order
        argv: tuple[str, ...] | None = None
        if command is not None:
            items = _sequence(command, "command", "strings (an argv list, not one string)")
            if not items:
                raise invalid("command", "must not be empty; use None for the image's own command")
            for index, item in enumerate(items):
                if not isinstance(item, str):
                    raise invalid(_index("command", index), "must be a string")
                if "\x00" in item:
                    raise invalid(_index("command", index), "must not contain NUL characters")
            argv = tuple(items)
        if health is not None:
            if not isinstance(health, str) or not health.startswith("/"):
                raise invalid("health", "must be an HTTP path starting with \"/\"")
            if "?" in health or "#" in health:
                raise invalid("health", "must not contain \"?\" or \"#\"")
            if len(health) > 1024:
                raise invalid("health", "must be at most 1024 characters")
        if metrics_port is not None:
            metrics_port = _check_port(metrics_port, "metrics_port")
            if metrics_port == port:
                raise invalid("metrics_port", "must differ from port")
        self._set(
            image=image,
            port=port,
            cpu=cpu_milli / 1000,
            memory=format_size(memory_bytes),
            max_cpu=None if max_cpu_milli is None else max_cpu_milli / 1000,
            max_memory=None if max_memory_bytes is None else format_size(max_memory_bytes),
            env=MappingProxyType(variables),
            command=argv,
            health=health,
            metrics_port=metrics_port,
            _cpu_milli=cpu_milli,
            _max_cpu_milli=max_cpu_milli,
            _memory_bytes=memory_bytes,
            _max_memory_bytes=max_memory_bytes,
        )

    _cpu_milli: int
    _max_cpu_milli: int | None
    _memory_bytes: int
    _max_memory_bytes: int | None

    def to_dict(self) -> JSON:
        return {
            "image": self.image,
            "port": self.port,
            "cpu": self.cpu,
            "memory": self._memory_bytes,
            "max_cpu": self.max_cpu,
            "max_memory": self._max_memory_bytes,
            "env": {name: value.to_dict() if isinstance(value, Secret) else value for name, value in self.env.items()},
            "command": None if self.command is None else list(self.command),
            "health": self.health,
            "metrics_port": self.metrics_port,
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["image"] = _normalize_image(self.image)
        data["cpu"] = self._cpu_milli
        data["max_cpu"] = self._max_cpu_milli
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(
            data,
            path,
            ("image", "port", "cpu", "memory", "max_cpu", "max_memory", "env", "command", "health", "metrics_port"),
        )
        image = fields.need("image")
        port = fields.get("port", 8080)
        cpu = fields.get("cpu", 0.25)
        memory = _size_in(fields.get("memory", 268_435_456), "memory")
        max_cpu = fields.get("max_cpu")
        max_memory = _size_in(fields.get("max_memory"), "max_memory")
        env = _read_map(fields.get("env"), "env", _read_env_value)
        command = fields.get("command")
        health = fields.get("health")
        metrics_port = fields.get("metrics_port")
        return _within(
            path,
            lambda: cls(
                image,
                port=port,
                cpu=cpu,
                memory=memory,
                max_cpu=max_cpu,
                max_memory=max_memory,
                env=env,
                command=command,
                health=health,
                metrics_port=metrics_port,
            ),
        )

    def __repr__(self) -> str:
        env = "{" + ", ".join(f"{name!r}: {value!r}" if isinstance(value, Secret) else f"{name!r}: '***'"
                              for name, value in self.env.items()) + "}"
        text = _call(
            "PodSpec",
            [self.image],
            [
                ("port", self.port, 8080),
                ("cpu", self.cpu, 0.25),
                ("memory", self.memory, "256Mi"),
                ("max_cpu", self.max_cpu, None),
                ("max_memory", self.max_memory, None),
                ("command", self.command, None),
                ("health", self.health, None),
                ("metrics_port", self.metrics_port, None),
            ],
        )
        if self.env:  # plain values may be sensitive: names only
            text = text[:-1] + f", env={env})"
        return text


def _read_env_value(value: object, path: str) -> Any:
    if isinstance(value, Mapping):
        return Secret._read(value, path)
    return value  # strings, and anything else for the constructor to reject (at its turn)


# ── autoscaling ────────────────────────────────────────────────────────────────────────────


class Metric(_Spec):
    """An app autoscaling rule (plan: ``app/scaling.md``). Build it with :meth:`cpu`,
    :meth:`memory` or :meth:`custom`.

    ``cpu``/``memory``: ``target`` is the percentage of the reservation, ``0 < target <= 100``.
    ``custom``: a named metric with a positive per-pod ``target``, ``aggregation`` ``"total"``
    (``ceil(total / target)``) or ``"mean"``, ``source`` ``"app"`` (scraped from
    ``metrics_port``) or ``"external"`` (``apps.metrics_push``), and ``max_age`` after which a
    sample is stale. Only custom rules have ``name``, ``aggregation``, ``source`` and ``max_age``.
    """

    type: Literal["cpu", "memory", "custom"]
    target: float
    name: str | None
    aggregation: Literal["total", "mean"] | None
    source: Literal["app", "external"] | None
    max_age: Duration | None

    def __init__(
        self,
        type: Literal["cpu", "memory", "custom"],
        *,
        target: float,
        name: str | None = None,
        aggregation: Literal["total", "mean"] | None = None,
        source: Literal["app", "external"] | None = None,
        max_age: Duration | None = None,
    ) -> None:
        # Document order (v2.md §7.1): type, then name, target, aggregation, source, max_age.
        kind = _check_choice(_now(type), "type", ("cpu", "memory", "custom"))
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
        value = _check_number(_now(target), "target")
        if not 0 < value <= 100:
            raise invalid("target", "must be a percentage greater than 0 and at most 100")
        for field_name, given in (("name", name), ("aggregation", aggregation), ("source", source), ("max_age", max_age)):
            if given is not None:
                raise invalid(field_name, f"only custom rules take {field_name}")
        self._set(type=kind, target=value, name=None, aggregation=None, source=None, max_age=None)

    @classmethod
    def cpu(cls, *, target: float) -> Self:
        """Scale on CPU use as a percentage of the pods' reserved ``cpu`` (``0 < target <= 100``)."""
        return cls("cpu", target=target)

    @classmethod
    def memory(cls, *, target: float) -> Self:
        """Scale on memory use as a percentage of the pods' reserved ``memory``."""
        return cls("memory", target=target)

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
    def _read(cls, data: object, path: str, scrapes: bool | None = None) -> Self:
        """``scrapes``: whether the app this rule belongs to has a ``pod_spec.metrics_port``
        (``None``: read outside an app). Without one, a custom rule's ``source="app"`` is
        refused at its own ``source`` field, in document order."""
        fields = _Fields(data, path, cls._FIELDS)
        kind = fields.need("type")
        target = fields.need("target")
        name = fields.get("name")
        aggregation = fields.get("aggregation")
        source = fields.get("source")
        max_age = _duration_in(fields.get("max_age"), "max_age")
        if scrapes is False and kind == "custom":
            source = _Later(partial(_unscraped_source, source))
        return _within(
            path,
            lambda: cls(kind, target=target, name=name, aggregation=aggregation, source=source, max_age=max_age),
        )

    def __repr__(self) -> str:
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


_NEEDS_METRICS_PORT = "a rule with source=\"app\" needs pod_spec.metrics_port"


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
    if kind in ("cpu", "memory"):
        return (kind, None)
    name = data.get("name")
    if kind == "custom" and _passes(_check_metric_name, name):
        return ("custom", name)
    return None


class Autoscale(_Spec):
    """App autoscaling policy for ``App(scale=...)`` (plan: ``app/scaling.md``).

    ``0 <= min <= max``, ``max >= 1``. ``rules`` defaults to ``[Metric.cpu(target=70)]`` and is
    stored explicitly. At most one CPU and one memory rule; custom names are unique. ``min=0``
    needs an ``external``, ``total`` custom rule (one that can be observed at zero pods).
    """

    min: int
    max: int
    rules: tuple[Metric, ...]
    scale_up_cooldown: Duration
    scale_down_cooldown: Duration

    def __init__(
        self,
        *,
        min: int = 1,
        max: int,
        rules: Sequence[Metric] | None = None,
        scale_up_cooldown: Duration = "30s",
        scale_down_cooldown: Duration = "5m",
    ) -> None:
        lowest = _check_int(min, "min", minimum=0)
        highest = _check_int(_now(max), "max", minimum=1)
        if lowest > highest:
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
            # At most one cpu and one memory rule; custom names unique (at the later rule).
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
                raise invalid(at, "must be a Metric (Metric.cpu, Metric.memory or Metric.custom)")
            claim(at, rule.type, rule.name)
            if rule.type == "custom":
                assert rule.name is not None
                seen_names.add(rule.name)
            seen_types.add(rule.type)
        # Relates min to the rules: reported at min, once the rules are known (as the daemon).
        if lowest == 0 and not any(rule.source == "external" and rule.aggregation == "total" for rule in policy):
            raise invalid("min", "min=0 needs a custom rule with source=\"external\" and aggregation=\"total\"")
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
            "max": self.max,
            "rules": [rule.to_dict() for rule in self.rules],
            "scale_up_cooldown": parse_duration_ms(self.scale_up_cooldown),
            "scale_down_cooldown": parse_duration_ms(self.scale_down_cooldown),
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["rules"] = sorted((rule._canonical() for rule in self.rules), key=_canonical_json)
        return data

    @classmethod
    def _read(cls, data: object, path: str, scrapes: bool | None = None) -> Self:
        """``scrapes``: see :meth:`Metric._read`."""
        fields = _Fields(data, path, ("min", "max", "rules", "scale_up_cooldown", "scale_down_cooldown"))
        lowest = fields.get("min", 1)
        highest = fields.need("max")
        rules = _read_list(fields.get("rules"), "rules", partial(Metric._read, scrapes=scrapes))
        up = _duration_in(fields.get("scale_up_cooldown", 30_000), "scale_up_cooldown")
        down = _duration_in(fields.get("scale_down_cooldown", 300_000), "scale_down_cooldown")
        return _within(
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
                ("max", self.max, object()),
                ("rules", self.rules, default_rules),
                ("scale_up_cooldown", self.scale_up_cooldown, "30s"),
                ("scale_down_cooldown", self.scale_down_cooldown, "5m"),
            ],
        )


# ── routes, volumes, handlers ──────────────────────────────────────────────────────────────


class Route(_Spec):
    """Public HTTP(S) ingress to an app's ``port`` (plan: ``app/routes.md``).

    ``domain``: a lowercase host name with at least two labels (no scheme, port, wildcard or IP
    address). ``path``: a path prefix starting with ``/``, without ``?``, ``#``, ``//`` or a
    trailing ``/`` (other than ``/`` itself). ``https``: ``True`` (ACME), ``False`` (plain HTTP)
    or ``"internal"`` (the cluster's internal CA).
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
        return _within(path, lambda: cls(domain, path=prefix, https=https))

    def __repr__(self) -> str:
        return _call("Route", [self.domain], [("path", self.path, "/"), ("https", self.https, True)])


class Volume(_Spec):
    """Storage an app mounts, declared in ``App(volumes={container_path: Volume(...)})`` (plan:
    ``app/volumes.md``).

    ``name``: a DNS label, unique within the app. ``type``: ``"ephemeral"`` (one per pod, gone
    with it), ``"persistent"`` (one per replica slot; ``size`` required) or ``"shared"`` (one per
    app, from a volume handler). ``retain``: keep persistent or shared data when the volume is
    removed.
    """

    name: str
    type: Literal["ephemeral", "persistent", "shared"]
    size: Size | None
    retain: bool

    _FIELDS: ClassVar[tuple[str, ...]] = ("name", "type", "size", "retain")

    def __init__(
        self,
        name: str,
        *,
        type: Literal["ephemeral", "persistent", "shared"] = "ephemeral",
        size: Size | None = None,
        retain: bool = True,
    ) -> None:
        name = _check_dns_label(_now(name), "name")
        kind = _check_choice(type, "type", ("ephemeral", "persistent", "shared"))
        size = _now(size)
        size_bytes: int | None = None
        if size is not None:
            size_bytes = _check_size(size, "size")
        elif kind == "persistent":
            raise invalid("size", "is required for a persistent volume")
        retain = _check_bool(retain, "retain")
        self._set(name=name, type=kind, size=None if size_bytes is None else format_size(size_bytes), retain=retain)

    def to_dict(self) -> JSON:
        return {
            "name": self.name,
            "type": self.type,
            "size": None if self.size is None else parse_size(self.size),
            "retain": self.retain,
        }

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS)
        name = fields.need("name")
        kind = fields.get("type", "ephemeral")
        size = _size_in(fields.get("size"), "size")
        retain = fields.get("retain", True)
        return _within(path, lambda: cls(name, type=kind, size=size, retain=retain))

    def __repr__(self) -> str:
        return _call(
            "Volume",
            [self.name],
            [("type", self.type, "ephemeral"), ("size", self.size, None), ("retain", self.retain, True)],
        )


class Handler(_Spec):
    """A pod started for each matching cluster event (plan: ``app/handlers.md``).

    ``event``: an event type (``"capacity.needed"``) or ``"<prefix>.*"`` (``"volume.*"``).
    ``pod_spec``: the pod; its ``port``, ``health`` and ``metrics_port`` are ignored. ``timeout``:
    a run still going after this is killed and counts as failed.
    """

    event: str
    pod_spec: PodSpec
    timeout: Duration

    _FIELDS: ClassVar[tuple[str, ...]] = ("event", "pod_spec", "timeout")

    def __init__(self, event: str, *, pod_spec: PodSpec, timeout: Duration = "5m") -> None:
        event = _check_event(_now(event), "event")
        pod_spec = _now(pod_spec)
        if not isinstance(pod_spec, PodSpec):
            raise invalid("pod_spec", "must be a PodSpec")
        ms = _check_duration(_now(timeout), "timeout")
        self._set(event=event, pod_spec=pod_spec, timeout=format_duration(ms))

    def to_dict(self) -> JSON:
        return {"event": self.event, "pod_spec": self.pod_spec.to_dict(), "timeout": parse_duration_ms(self.timeout)}

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["pod_spec"] = self.pod_spec._canonical()
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, cls._FIELDS)
        event = fields.need("event")
        pod_spec = fields.spec("pod_spec", PodSpec._read)
        timeout = _duration_in(fields.get("timeout", 300_000), "timeout")
        return _within(path, lambda: cls(event, pod_spec=pod_spec, timeout=timeout))

    def __repr__(self) -> str:
        return _call("Handler", [self.event], [("pod_spec", self.pod_spec, None), ("timeout", self.timeout, "5m")])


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


def _handler_lead(item: object) -> str | None:
    """``event`` of a handler not read yet whose event is valid."""
    data = _ahead(item, Handler._FIELDS)
    event = None if data is None else data.get("event")
    return event if _passes(_check_event, event) else None


# ── App ────────────────────────────────────────────────────────────────────────────────────


class App(_Spec):
    """One independently deployable and scalable workload, identified by ``id`` (plan:
    ``app.md``).

    ``pod_spec``: the replica template; required unless the app has only ``handlers``.
    ``scale``: a fixed pod count (``0`` is valid) or an :class:`Autoscale` policy.
    ``routes``: public ingress. ``volumes``: container path -> :class:`Volume`. ``labels``: for
    filtering and cost grouping. ``handlers``: pods started on cluster events.

    An app with only handlers takes no ``pod_spec``, ``routes`` or ``volumes`` and keeps the
    default ``scale``; its ``scale`` attribute is ``None`` and ``to_dict()`` emits ``null``.
    """

    id: str
    pod_spec: PodSpec | None
    scale: int | Autoscale | None
    routes: tuple[Route, ...]
    volumes: Mapping[str, Volume]
    labels: Mapping[str, str]
    handlers: tuple[Handler, ...]

    def __init__(
        self,
        id: str,
        *,
        pod_spec: PodSpec | None = None,
        scale: int | Autoscale = 1,
        routes: Sequence[Route] | None = None,
        volumes: Mapping[str, Volume] | None = None,
        labels: Mapping[str, str] | None = None,
        handlers: Sequence[Handler] | None = None,
    ) -> None:
        # Document order (v2.md §5, §7.1): id, pod_spec, scale, routes, volumes (by path), labels
        # (by key), handlers; each nested object's fields before the next field. A rule that
        # relates a nested item to an earlier one (a duplicate) is reported at the item's own
        # field, before the item's later fields.
        app_id = _check_dns_label(_now(id), "id")

        if pod_spec is None:
            has_handlers = isinstance(handlers, Sequence) and not isinstance(handlers, (str, bytes)) and len(handlers) > 0
            if not has_handlers:
                raise invalid("pod_spec", "is required unless the app has only handlers")
        else:
            pod_spec = _now(pod_spec)
            if not isinstance(pod_spec, PodSpec):
                raise invalid("pod_spec", "must be a PodSpec or None")

        stored_scale: int | Autoscale | None
        if pod_spec is None:
            if not (_is_int(scale) and scale == 1):
                raise invalid("scale", "an app with only handlers (no pod_spec) takes no scale")
            stored_scale = None
        else:
            # A scale read from wire JSON refuses a source="app" rule at the rule's own source.
            scale = _now(scale, pod_spec.metrics_port is not None)
            if isinstance(scale, Autoscale):
                for index, rule in enumerate(scale.rules):
                    if rule.source == "app" and pod_spec.metrics_port is None:
                        raise invalid(_field(_index("scale.rules", index), "source"), _NEEDS_METRICS_PORT)
                stored_scale = scale
            elif _is_int(scale):
                stored_scale = _check_int(scale, "scale", minimum=0)
            else:
                raise invalid("scale", "must be an integer pod count or an Autoscale")

        route_items = _sequence(routes, "routes", "Route")
        if route_items and pod_spec is None:
            raise invalid("routes", "an app with only handlers (no pod_spec) takes no routes")
        seen_routes: set[tuple[str, str]] = set()
        for index, item in enumerate(route_items):
            at = _index("routes", index)
            if _route_lead(item) in seen_routes:
                raise invalid(at, "another route of this app has the same domain and path")
            route = route_items[index] = _now(item)
            if not isinstance(route, Route):
                raise invalid(at, "must be a Route")
            if (route.domain, route.path) in seen_routes:
                raise invalid(at, "another route of this app has the same domain and path")
            seen_routes.add((route.domain, route.path))

        volume_items = _mapping(volumes, "volumes", "container paths to Volumes")
        if volume_items and pod_spec is None:
            raise invalid("volumes", "an app with only handlers (no pod_spec) takes no volumes")
        seen_volumes: set[str] = set()
        for mount in _string_keys(volume_items, "volumes", "keys must be container paths"):
            at = _key("volumes", mount)
            if (
                not mount.startswith("/")
                or mount == "/"
                or mount.endswith("/")
                or ".." in mount.split("/")
                or "\x00" in mount
            ):
                raise invalid(at, "must be an absolute container path other than \"/\", without \"..\" or a trailing \"/\"")
            if _volume_lead(volume_items[mount]) in seen_volumes:
                raise invalid(_field(at, "name"), "another volume of this app has the same name")
            volume = volume_items[mount] = _now(volume_items[mount])
            if not isinstance(volume, Volume):
                raise invalid(at, "must be a Volume")
            if volume.name in seen_volumes:
                raise invalid(_field(at, "name"), "another volume of this app has the same name")
            seen_volumes.add(volume.name)

        label_map = _check_labels(labels, "labels")

        handler_items = _sequence(handlers, "handlers", "Handler")
        seen_events: set[str] = set()
        for index, item in enumerate(handler_items):
            at = _index("handlers", index)
            if _handler_lead(item) in seen_events:
                raise invalid(_field(at, "event"), "another handler of this app has the same event")
            handler = handler_items[index] = _now(item)
            if not isinstance(handler, Handler):
                raise invalid(at, "must be a Handler")
            if handler.event in seen_events:
                raise invalid(_field(at, "event"), "another handler of this app has the same event")
            seen_events.add(handler.event)

        self._set(
            id=app_id,
            pod_spec=pod_spec,
            scale=stored_scale,
            routes=tuple(route_items),
            volumes=MappingProxyType(volume_items),
            labels=MappingProxyType(label_map),
            handlers=tuple(handler_items),
        )

    def to_dict(self) -> JSON:
        scale: Any = self.scale.to_dict() if isinstance(self.scale, Autoscale) else self.scale
        return {
            "id": self.id,
            "pod_spec": None if self.pod_spec is None else self.pod_spec.to_dict(),
            "scale": scale,
            "routes": [route.to_dict() for route in self.routes],
            "volumes": {mount: volume.to_dict() for mount, volume in self.volumes.items()},
            "labels": dict(self.labels),
            "handlers": [handler.to_dict() for handler in self.handlers],
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        if self.pod_spec is not None:
            data["pod_spec"] = self.pod_spec._canonical()
        if isinstance(self.scale, Autoscale):
            data["scale"] = self.scale._canonical()
        data["routes"] = [route.to_dict() for route in sorted(self.routes, key=lambda r: (r.domain, r.path))]
        data["handlers"] = [handler._canonical() for handler in sorted(self.handlers, key=lambda h: h.event)]
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("id", "pod_spec", "scale", "routes", "volumes", "labels", "handlers"))
        app_id = fields.need("id")
        raw_pod_spec = fields.get("pod_spec")
        pod_spec: Any = None if raw_pod_spec is None else _nested(PodSpec._read, raw_pod_spec, "pod_spec")
        raw_scale = fields.get("scale", 1)
        scale: Any
        if isinstance(raw_scale, Mapping):
            # Read by the constructor with whether pod_spec has a metrics_port (Metric._read).
            scale = _Later(lambda scrapes: Autoscale._read(raw_scale, "scale", scrapes), raw_scale)
        elif raw_scale is None and raw_pod_spec is None:
            scale = 1  # a handler-only app: the constructor stores None
        elif _is_int(raw_scale):
            scale = raw_scale
        else:
            scale = _refused("scale", "must be an integer pod count or an Autoscale object")
        routes = _read_list(fields.get("routes"), "routes", Route._read)
        volumes = _read_map(fields.get("volumes"), "volumes", Volume._read)
        labels = fields.get("labels")
        handlers = _read_list(fields.get("handlers"), "handlers", Handler._read)
        return _within(
            path,
            lambda: cls(
                app_id,
                pod_spec=pod_spec,
                scale=scale,
                routes=routes,
                volumes=volumes,
                labels=labels,
                handlers=handlers,
            ),
        )

    def __repr__(self) -> str:
        return _call(
            "App",
            [self.id],
            [
                ("pod_spec", self.pod_spec, None),
                ("scale", self.scale, 1 if self.pod_spec is not None else None),
                ("routes", self.routes, ()),
                ("volumes", self.volumes, {}),
                ("labels", self.labels, {}),
                ("handlers", self.handlers, ()),
            ],
        )


# ── Connection ─────────────────────────────────────────────────────────────────────────────


class Connection(_Spec):
    """Allows app ``source`` to reach app ``target``'s ``port`` (plan: ``connections.md``).

    ``protocol``: ``"tcp"`` or ``"udp"``. ``bidirectional``: both sides may open connections.
    ``id`` is ``name`` when given, else ``"<source>-><target>/<protocol>"``.
    """

    source: str
    target: str
    protocol: Literal["tcp", "udp"]
    bidirectional: bool
    name: str | None

    def __init__(
        self,
        source: str,
        target: str,
        *,
        protocol: Literal["tcp", "udp"] = "tcp",
        bidirectional: bool = False,
        name: str | None = None,
    ) -> None:
        source = _check_dns_label(_now(source), "source")
        target = _check_dns_label(_now(target), "target")
        if source == target:
            raise invalid("target", "must differ from source")
        kind = _check_choice(protocol, "protocol", ("tcp", "udp"))
        bidirectional = _check_bool(bidirectional, "bidirectional")
        if name is not None:
            name = _check_dns_label(name, "name")
        self._set(source=source, target=target, protocol=kind, bidirectional=bidirectional, name=name)

    @property
    def id(self) -> str:
        """``name`` if set, else ``"<source>-><target>/<protocol>"``; read-only."""
        return self.name if self.name is not None else f"{self.source}->{self.target}/{self.protocol}"

    def to_dict(self) -> JSON:
        return {
            "source": self.source,
            "target": self.target,
            "protocol": self.protocol,
            "bidirectional": self.bidirectional,
            "name": self.name,
        }

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("source", "target", "protocol", "bidirectional", "name"))
        source = fields.need("source")
        target = fields.need("target")
        protocol = fields.get("protocol", "tcp")
        bidirectional = fields.get("bidirectional", False)
        name = fields.get("name")
        return _within(
            path, lambda: cls(source, target, protocol=protocol, bidirectional=bidirectional, name=name)
        )

    def __repr__(self) -> str:
        return _call(
            "Connection",
            [self.source, self.target],
            [("protocol", self.protocol, "tcp"), ("bidirectional", self.bidirectional, False), ("name", self.name, None)],
        )


# ── Cron ───────────────────────────────────────────────────────────────────────────────────


class Cron(_Spec):
    """A container that runs on a schedule or on demand (plan: ``crons.md``).

    ``schedule``: an interval (``"5m"``, ``"1h"``, ``"1d"``; at least ``"1m"``; anchored to the
    Unix epoch), a five-field cron expression (``"0 3 * * *"``), or ``None`` for manual runs only.
    ``timezone``: an IANA name for cron expressions; it must stay ``"UTC"`` otherwise.
    ``app_id``: the app whose network and ownership the runs use. ``retries``: retries after the
    first attempt. ``timeout``: per attempt. ``labels``: filtering and cost grouping.
    """

    cron_id: str
    pod_spec: PodSpec
    schedule: str | None
    timezone: str
    app_id: str | None
    retries: int
    timeout: Duration | None
    labels: Mapping[str, str]

    def __init__(
        self,
        cron_id: str,
        *,
        pod_spec: PodSpec,
        schedule: str | None = None,
        timezone: str = "UTC",
        app_id: str | None = None,
        retries: int = 0,
        timeout: Duration | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        cron_id = _check_dns_label(_now(cron_id), "cron_id")
        pod_spec = _now(pod_spec)
        if not isinstance(pod_spec, PodSpec):
            raise invalid("pod_spec", "must be a PodSpec")
        normalized: int | str | None = None
        if schedule is not None:
            normalized = _check_schedule(schedule, "schedule")
        if not isinstance(timezone, str) or len(timezone) > 255 or _TIMEZONE.fullmatch(timezone) is None:
            raise invalid("timezone", "must be an IANA time zone name such as \"Europe/Madrid\"")
        if isinstance(normalized, str):
            # Decision 63: whether the expression occurs depends on `schedule` and `timezone`, so
            # it is checked after the own rules of both and reported at `schedule`. A zone this
            # machine's tzdb lacks is the daemon's to refuse, at `timezone`, first.
            never = _cron_never_occurs(normalized, timezone)
            if never is not None and not _zone_missing(timezone):
                raise invalid("schedule", never)
        if timezone != "UTC" and not isinstance(normalized, str):
            raise invalid("timezone", "only applies to cron expressions; leave it \"UTC\" for intervals and manual crons")
        if app_id is not None:
            app_id = _check_dns_label(app_id, "app_id")
        retries = _check_int(retries, "retries", minimum=0)
        timeout = _now(timeout)
        timeout_ms: int | None = None
        if timeout is not None:
            timeout_ms = _check_duration(timeout, "timeout")
        label_map = _check_labels(labels, "labels")
        self._set(
            cron_id=cron_id,
            pod_spec=pod_spec,
            schedule=schedule,
            timezone=timezone,
            app_id=app_id,
            retries=retries,
            timeout=None if timeout_ms is None else format_duration(timeout_ms),
            labels=MappingProxyType(label_map),
            _schedule=normalized,
        )

    _schedule: int | str | None

    def to_dict(self) -> JSON:
        return {
            "cron_id": self.cron_id,
            "pod_spec": self.pod_spec.to_dict(),
            "schedule": self.schedule,
            "timezone": self.timezone,
            "app_id": self.app_id,
            "retries": self.retries,
            "timeout": None if self.timeout is None else parse_duration_ms(self.timeout),
            "labels": dict(self.labels),
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["pod_spec"] = self.pod_spec._canonical()
        data["schedule"] = self._schedule
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(
            data, path, ("cron_id", "pod_spec", "schedule", "timezone", "app_id", "retries", "timeout", "labels")
        )
        cron_id = fields.need("cron_id")
        pod_spec = fields.spec("pod_spec", PodSpec._read)
        schedule = fields.get("schedule")
        timezone = fields.get("timezone", "UTC")
        app_id = fields.get("app_id")
        retries = fields.get("retries", 0)
        timeout = _duration_in(fields.get("timeout"), "timeout")
        labels = fields.get("labels")
        return _within(
            path,
            lambda: cls(
                cron_id,
                pod_spec=pod_spec,
                schedule=schedule,
                timezone=timezone,
                app_id=app_id,
                retries=retries,
                timeout=timeout,
                labels=labels,
            ),
        )

    def __repr__(self) -> str:
        return _call(
            "Cron",
            [self.cron_id],
            [
                ("pod_spec", self.pod_spec, None),
                ("schedule", self.schedule, None),
                ("timezone", self.timezone, "UTC"),
                ("app_id", self.app_id, None),
                ("retries", self.retries, 0),
                ("timeout", self.timeout, None),
                ("labels", self.labels, {}),
            ],
        )


# ── Webhook ────────────────────────────────────────────────────────────────────────────────


class Webhook(_Spec):
    """Posts committed events to an HTTPS URL outside the cluster (plan: ``webhooks.md``).

    ``events``: event types or ``"<prefix>.*"`` patterns, no duplicates. ``secret``: the
    :class:`Secret` whose value signs each delivery.
    """

    name: str
    url: str
    events: tuple[str, ...]
    secret: Secret

    def __init__(self, name: str, *, url: str, events: Sequence[str], secret: Secret) -> None:
        name = _check_dns_label(_now(name), "name")
        url = _check_https_url(_now(url), "url")
        items = _sequence(_now(events), "events", "event types")
        if not items:
            raise invalid("events", "must name at least one event type or pattern")
        seen: set[str] = set()
        for index, event in enumerate(items):
            _check_event(event, _index("events", index))
            if event in seen:
                raise invalid(_index("events", index), "is listed twice")
            seen.add(event)
        secret = _now(secret)
        if not isinstance(secret, Secret):
            raise invalid("secret", "must be a Secret reference such as Secret(\"ops-webhook-key\")")
        self._set(name=name, url=url, events=tuple(items), secret=secret)

    def to_dict(self) -> JSON:
        return {"name": self.name, "url": self.url, "events": list(self.events), "secret": self.secret.to_dict()}

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["events"] = sorted(self.events)
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("name", "url", "events", "secret"))
        name = fields.need("name")
        url = fields.need("url")
        events = fields.need("events")
        secret = fields.spec("secret", Secret._read)
        return _within(path, lambda: cls(name, url=url, events=events, secret=secret))

    def __repr__(self) -> str:
        # The URL's path and query may carry a token (Slack and similar): show the origin only.
        parts = urlsplit(self.url)
        shown = f"{parts.scheme}://{parts.netloc}" + ("/***" if parts.path not in ("", "/") or parts.query else "")
        return f"Webhook({self.name!r}, url={shown!r}, events={list(self.events)!r}, secret={self.secret!r})"


# ── prices ─────────────────────────────────────────────────────────────────────────────────


class Price(_Spec):
    """One rule of a :class:`PriceSheet` (plan: ``usage.md``). ``match``: machine labels that must
    all be present (empty: the default rule). Prices are decimal strings per core-hour, GiB-hour
    and GiB-month."""

    match: Mapping[str, str]
    cpu_core_hour: str
    memory_gib_hour: str
    disk_gib_month: str

    def __init__(
        self,
        *,
        match: Mapping[str, str] | None = None,
        cpu_core_hour: str = "0",
        memory_gib_hour: str = "0",
        disk_gib_month: str = "0",
    ) -> None:
        labels = _check_labels(match, "match")
        self._set(
            match=MappingProxyType(labels),
            cpu_core_hour=_check_price(cpu_core_hour, "cpu_core_hour"),
            memory_gib_hour=_check_price(memory_gib_hour, "memory_gib_hour"),
            disk_gib_month=_check_price(disk_gib_month, "disk_gib_month"),
        )

    def to_dict(self) -> JSON:
        return {
            "match": dict(self.match),
            "cpu_core_hour": self.cpu_core_hour,
            "memory_gib_hour": self.memory_gib_hour,
            "disk_gib_month": self.disk_gib_month,
        }

    def _canonical(self) -> Any:
        data = self.to_dict()
        for name in ("cpu_core_hour", "memory_gib_hour", "disk_gib_month"):
            data[name] = _canonical_price(data[name])
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("match", "cpu_core_hour", "memory_gib_hour", "disk_gib_month"))
        match = fields.get("match")
        cpu = fields.get("cpu_core_hour", "0")
        memory = fields.get("memory_gib_hour", "0")
        disk = fields.get("disk_gib_month", "0")
        return _within(
            path, lambda: cls(match=match, cpu_core_hour=cpu, memory_gib_hour=memory, disk_gib_month=disk)
        )

    def __repr__(self) -> str:
        return _call(
            "Price",
            [],
            [
                ("match", self.match, {}),
                ("cpu_core_hour", self.cpu_core_hour, "0"),
                ("memory_gib_hour", self.memory_gib_hour, "0"),
                ("disk_gib_month", self.disk_gib_month, "0"),
            ],
        )


class PriceSheet(_Spec):
    """The cluster's prices (plan: ``usage.md``). ``rules`` are tried in order and the first whose
    ``match`` labels are all on the row's machine applies; the last rule must have an empty
    ``match``. ``basis``: ``"reserved"``, ``"used"`` or ``"reserved+burst"``."""

    currency: str
    rules: tuple[Price, ...]
    basis: Literal["reserved", "used", "reserved+burst"]

    def __init__(
        self,
        *,
        currency: str = "USD",
        rules: Sequence[Price],
        basis: Literal["reserved", "used", "reserved+burst"] = "reserved+burst",
    ) -> None:
        # Document order (v2.md §7.5): currency, basis, rules.
        if not isinstance(currency, str) or _CURRENCY.fullmatch(currency) is None:
            raise invalid("currency", "must be an ISO 4217 code of three uppercase letters such as \"USD\"")
        kind = _check_choice(basis, "basis", ("reserved", "used", "reserved+burst"))
        items = _sequence(_now(rules), "rules", "Price rules")
        if not items:
            raise invalid("rules", "must not be empty")
        for index, item in enumerate(items):
            rule = items[index] = _now(item)
            if not isinstance(rule, Price):
                raise invalid(_index("rules", index), "must be a Price")
        if items[-1].match:
            raise invalid(_field(_index("rules", len(items) - 1), "match"), "the last rule must match every machine (empty match)")
        self._set(currency=currency, rules=tuple(items), basis=kind)

    def to_dict(self) -> JSON:
        return {"currency": self.currency, "basis": self.basis, "rules": [rule.to_dict() for rule in self.rules]}

    def _canonical(self) -> Any:
        data = self.to_dict()
        data["rules"] = [rule._canonical() for rule in self.rules]
        return data

    @classmethod
    def _read(cls, data: object, path: str) -> Self:
        fields = _Fields(data, path, ("currency", "basis", "rules"))
        currency = fields.get("currency", "USD")
        basis = fields.get("basis", "reserved+burst")
        rules = _read_list(fields.need("rules"), "rules", Price._read)
        return _within(path, lambda: cls(currency=currency, rules=rules, basis=basis))

    def __repr__(self) -> str:
        return _call(
            "PriceSheet",
            [],
            [("currency", self.currency, "USD"), ("rules", self.rules, None), ("basis", self.basis, "reserved+burst")],
        )
