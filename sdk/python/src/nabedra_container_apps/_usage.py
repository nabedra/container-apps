"""``cluster.usage`` (plan: ``cluster/usage.md``; wire: ``docs/api/v3.md`` §11.12)."""

from __future__ import annotations

import builtins
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from ._common import check_flag, items_of, label_query, malformed, masked, object_of
from ._transport import QueryValue, Transport
from ._units import invalid
from .specs import PriceSheet, _check_labels
from .status import CostRow, UsageRow

__all__ = ["UsageCollection"]

_GROUP_KEYS = ("kind", "app_id", "job_id", "volume", "machine_id", "instance_type")
_LABEL_GROUP = re.compile(r"(?:label|machine_label):[a-z0-9](?:[a-z0-9._-]{0,61}[a-z0-9])?")


def _day(value: object, path: str) -> str:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise invalid(path, "must be a datetime.date")
    return value.isoformat()


def _range(start: object, end: object) -> tuple[str, str]:
    first, last = _day(start, "start"), _day(end, "end")
    if first > last:
        raise invalid("end", "must not be before start")
    return first, last


def _group_by(value: object) -> builtins.list[str]:
    """The grouping keys of ``usage.query`` and ``usage.costs``: a non-empty sequence of known
    keys, each at most once (PYCOR-040, decision 59). Refused before any request."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise invalid("group_by", "must be a sequence of grouping keys such as (\"app_id\",)")
    keys = builtins.list(value)
    if not keys:
        raise invalid("group_by", "must name at least one grouping key")
    first: dict[str, int] = {}
    for index, key in enumerate(keys):
        if not isinstance(key, str) or (key not in _GROUP_KEYS and _LABEL_GROUP.fullmatch(key) is None):
            raise invalid(
                f"group_by[{index}]",
                "must be one of " + ", ".join(_GROUP_KEYS) + ", \"label:<key>\" or \"machine_label:<key>\"",
            )
        if key in first:
            raise invalid(f"group_by[{index}]", f"{key!r} is repeated (already at group_by[{first[key]}])")
        first[key] = index
    return keys


@masked
class UsageCollection:
    """``cluster.usage``: metered usage and costs computed from it. Obtained from ``Cluster``.
    Results are read from the contacted controller and are at most 5 minutes behind."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"UsageCollection({self._transport.endpoint!r})"

    def query(
        self,
        start: date,
        end: date,
        *,
        group_by: Sequence[str] = ("app_id",),
        labels: Mapping[str, str] | None = None,
        daily: bool = False,
    ) -> builtins.list[UsageRow]:
        """Usage from ``start`` to ``end`` (both inclusive, UTC days), one row per group (and
        per day with ``daily=True``). ``labels`` filters on workload labels."""
        first, last = _range(start, end)
        query: builtins.list[tuple[str, QueryValue]] = [
            ("start", first),
            ("end", last),
            ("group_by", ",".join(_group_by(group_by))),
        ]
        query += label_query(labels)
        if check_flag(daily, "daily"):
            query.append(("daily", True))
        items = self._transport.paginate("/v3/usage", query=query)
        return items_of(items, lambda item, path: UsageRow._from_wire(item, path=path))

    def costs(
        self,
        start: date,
        end: date,
        *,
        group_by: Sequence[str] = ("app_id",),
        labels: Mapping[str, str] | None = None,
        daily: bool = False,
        prices: PriceSheet | None = None,
    ) -> builtins.list[CostRow]:
        """Costs of the usage from ``start`` to ``end``, priced with the deployed price sheet or
        with ``prices`` (tried without being stored). Raises ``NotFoundError`` when no sheet is
        deployed and ``prices`` is ``None``."""
        first, last = _range(start, end)
        if prices is not None and not isinstance(prices, PriceSheet):
            raise invalid("prices", "must be a PriceSheet or None")
        body: dict[str, Any] = {
            "start": first,
            "end": last,
            "group_by": _group_by(group_by),
            "labels": _check_labels(labels, "labels"),
            "daily": check_flag(daily, "daily"),
            "prices": None if prices is None else prices.to_dict(),
        }
        rows: builtins.list[CostRow] = []
        seen: set[str] = set()
        token: str | None = None
        while True:
            query: builtins.list[tuple[str, QueryValue]] = [] if token is None else [("page_token", token)]
            page = object_of(self._transport.request("POST", "/v3/usage:costs", body, query=query), "cost list")
            items = page.get("items")
            if not isinstance(items, builtins.list):
                raise malformed("cost list", "items is missing or not a list", "items")
            rows += items_of(items, lambda item, path: CostRow._from_wire(item, path=path))
            next_token = page.get("next_page_token")
            if next_token is None:
                return rows
            if not isinstance(next_token, str) or not next_token or next_token in seen:
                raise malformed("cost list", "invalid or repeated page token", "next_page_token")
            seen.add(next_token)
            token = next_token
