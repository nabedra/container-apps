//! Owner: P10. Usage and costs (v2.md §11.12; plan `usage.md`).
//!
//! Both calls read the contacted controller's replicated `usage_days` after a read barrier
//! (`state::usage::query`) and page the grouped result by position; the page token is bound
//! to the exact request (query string, or body for costs). Costs are exact decimals rounded
//! once per returned row, half up, to the currency's minor unit (`v2::decimal`).

use super::deploy::read_barrier;
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::{Error, Result};
use crate::types::now_ms;
use crate::usage::{GroupKey, Grouped, Prices, UsageQuery, day_of, parse_day};
use crate::v2::decimal::minor_digits;
use crate::v2::{normalize, wire};
use serde_json::json;

fn range(start: Option<&str>, end: Option<&str>) -> Result<(String, String)> {
    let day = |name: &str, v: Option<&str>| -> Result<String> {
        let v = v.ok_or_else(|| Error::invalid_at(name, "is required (YYYY-MM-DD)"))?;
        parse_day(v)
            .map(|_| v.to_string())
            .ok_or_else(|| Error::invalid_at(name, format!("{v:?} is not a YYYY-MM-DD date")))
    };
    let (start, end) = (day("start", start)?, day("end", end)?);
    if start > end {
        return Err(Error::invalid_at("end", "must not be before start"));
    }
    Ok((start, end))
}

fn group_keys(keys: &[String]) -> Result<Vec<GroupKey>> {
    if keys.is_empty() {
        return Err(Error::invalid_at(
            "group_by",
            "must name at least one grouping key",
        ));
    }
    let mut out: Vec<GroupKey> = Vec::with_capacity(keys.len());
    for (i, k) in keys.iter().enumerate() {
        let key = GroupKey::parse(k).ok_or_else(|| {
            Error::invalid_at(
                format!("group_by[{i}]"),
                format!(
                    "{k:?} is not a grouping key: kind, app_id, job_id, volume, machine_id, \
                     instance_type, label:<key> or machine_label:<key>"
                ),
            )
        })?;
        // Decision 63 (as the SDK, decision 59): a repeated key is refused, never merged.
        if let Some(first) = out.iter().position(|seen| *seen == key) {
            return Err(Error::invalid_at(
                format!("group_by[{i}]"),
                format!("{k:?} is repeated (already at group_by[{first}])"),
            ));
        }
        out.push(key);
    }
    Ok(out)
}

/// One page of `rows` from the position the token names.
fn page_of<T: Clone>(
    rows: &[T],
    page: &crate::api::pagination::Pagination,
) -> Result<(Vec<T>, Option<String>)> {
    let offset = match page.request.page_token.as_deref() {
        None => 0,
        Some(t) => t
            .strip_prefix('o')
            .and_then(|n| n.parse::<usize>().ok())
            .ok_or_else(|| {
                Error::invalid("invalid page_token for this list; restart the traversal")
            })?,
    };
    let limit = page.request.limit.unwrap_or(100).max(1) as usize;
    let items: Vec<T> = rows.iter().skip(offset).take(limit).cloned().collect();
    let next = (offset + items.len() < rows.len()).then(|| format!("o{}", offset + items.len()));
    Ok((items, page.next_token(next)?))
}

/// `GET /v2/usage`.
pub async fn usage(r: Req) -> ApiResult {
    let (start, end) = range(
        r.query.get("start").map(String::as_str),
        r.query.get("end").map(String::as_str),
    )?;
    let given = r.query_all("group_by");
    let keys: Vec<String> = if given.is_empty() {
        vec!["app_id".into()]
    } else {
        given
            .iter()
            .flat_map(|g| g.split(','))
            .filter(|k| !k.is_empty())
            .map(str::to_string)
            .collect()
    };
    let group_by = group_keys(&keys)?;
    let mut labels = Vec::new();
    for l in r.query_all("label") {
        let (k, v) = l
            .split_once('=')
            .ok_or_else(|| Error::invalid_at("label", format!("{l:?} is not key=value")))?;
        labels.push((k.to_string(), v.to_string()));
    }
    let daily = match r.query.get("daily").map(String::as_str) {
        None | Some("false") | Some("0") => false,
        Some("true") | Some("1") => true,
        Some(v) => {
            return Err(Error::invalid_at("daily", format!("{v:?} is not true or false")).into());
        }
    };
    let q = UsageQuery {
        start,
        end,
        group_by,
        labels,
        daily,
        today: day_of(now_ms()),
    };
    let scope = (
        "usage",
        &q.start,
        &q.end,
        q.group_by.iter().map(GroupKey::name).collect::<Vec<_>>(),
        &q.labels,
        q.daily,
    );
    let page = cluster_pagination(&r, scope)?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.usage_query(&q, None)?;
    let (items, next) = page_of(&rows, &page)?;
    let items: Vec<wire::UsageRow> = items
        .into_iter()
        .map(|g| g.sums.wire(g.day, g.group, g.complete))
        .collect();
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `POST /v2/usage:costs`.
pub async fn costs(r: Req) -> ApiResult {
    let body: wire::CostsRequest = r.json()?;
    let (start, end) = range(Some(&body.start), Some(&body.end))?;
    let group_by = group_keys(&body.group_by)?;
    let inline = match &body.prices {
        Some(sheet) => {
            let n = normalize::prices(sheet).map_err(|e| wire::prefix_path("prices", e))?;
            Some(Prices::from_declared(&n.declared)?)
        }
        None => None,
    };
    let q = UsageQuery {
        start,
        end,
        group_by,
        labels: body.labels.clone().into_iter().collect(),
        daily: body.daily,
        today: day_of(now_ms()),
    };
    let digest = ring::digest::digest(&ring::digest::SHA256, &r.body);
    let page = cluster_pagination(&r, ("costs", hex::encode(digest.as_ref())))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let prices = match inline {
        Some(p) => p,
        None => match state.price_sheet()? {
            Some(declared) => Prices::from_declared(&declared)?,
            None => {
                return Err(Error::not_found(
                    "no price sheet is deployed: deploy one (POST /v3/deploy) or pass \"prices\"",
                )
                .into());
            }
        },
    };
    let rows = state.usage_query(&q, Some(&prices))?;
    let (items, next) = page_of(&rows, &page)?;
    let minor = minor_digits(&prices.currency);
    let items: Vec<wire::CostRow> = items
        .into_iter()
        .map(|g: Grouped| {
            let [cpu, memory, disk] = g.cost;
            wire::CostRow {
                day: g.day,
                group: g.group,
                currency: prices.currency.clone(),
                cpu: cpu.format(minor),
                memory: memory.format(minor),
                disk: disk.format(minor),
                total: cpu.add(memory).add(disk).format(minor),
                complete: g.complete,
            }
        })
        .collect();
    http::ok(&json!({"items": items, "next_page_token": next}))
}
