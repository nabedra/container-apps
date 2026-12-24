//! (1.2.3) `nca quota set|get|remove KEY=VALUE` and `nca quotas` (CONTRACT.md "CLI"):
//! `/v3/quotas` and `/v3/quotas/{key}/{value}`.

use super::args::QuotaCmd;
use super::{
    Global, admin_client, done, fmt_bytes, fmt_cpu, get, list, parse_size, show, show_list, write,
};
use crate::api::client::encode;
use crate::{Error, Result};
use serde_json::{Map, Value, json};

/// `KEY=VALUE` to the quota's path.
fn quota_path(selector: &str) -> Result<String> {
    let (key, value) = selector
        .split_once('=')
        .filter(|(k, _)| !k.trim().is_empty())
        .ok_or_else(|| {
            Error::invalid(format!(
                "expected KEY=VALUE (one label pair; VALUE * for every value without its own \
                 quota), got {selector:?}"
            ))
        })?;
    Ok(format!("/v3/quotas/{}/{}", encode(key), encode(value)))
}

/// `--cpu` cores as whole millicores, rounded to the nearest (a half millicore up), as the
/// Python SDK's `quotas.set` rounds them: from the shortest decimal form of the number (what
/// `str` of a Python float gives), so `0.5005` is 501 although `0.5005 * 1000.0` is
/// 500.49999999999994 in binary.
fn millicores(c: f64) -> Result<u64> {
    let bad = || Error::invalid(format!("bad --cpu {c}: cores, e.g. 8 or 0.5"));
    if !c.is_finite() || c < 0.0 {
        return Err(bad());
    }
    // `abs` turns -0 into 0; `Display` of an f64 never uses an exponent.
    let text = c.abs().to_string();
    let (whole, frac) = text.split_once('.').unwrap_or((text.as_str(), ""));
    let digit = |i: usize| frac.as_bytes().get(i).map_or(0, |b| u64::from(b - b'0'));
    let whole: u64 = whole
        .parse()
        .map_err(|_| Error::invalid(format!("--cpu {c} is too large")))?;
    whole
        .checked_mul(1000)
        .and_then(|m| {
            m.checked_add(digit(0) * 100 + digit(1) * 10 + digit(2) + u64::from(digit(3) >= 5))
        })
        .ok_or_else(|| Error::invalid(format!("--cpu {c} is too large")))
}

/// A limit for a person: the value, or `unlimited`.
fn limit(v: Option<&Value>, f: fn(Option<&Value>) -> String) -> String {
    match v {
        Some(x) if !x.is_null() => f(Some(x)),
        _ => "unlimited".into(),
    }
}

fn cpu_of_milli(v: Option<&Value>) -> String {
    fmt_cpu(
        v.and_then(Value::as_f64)
            .map(|m| json!(m / 1000.0))
            .as_ref(),
    )
}

fn count(v: Option<&Value>) -> String {
    v.map(|x| x.to_string()).unwrap_or_else(|| "-".into())
}

/// One quota as a table row: limits and what the group holds (at `max_cpu` and `max_memory`).
fn row(q: &Value) -> Value {
    let held = q.get("held");
    let h = |k: &str| held.and_then(|h| h.get(k));
    json!({
        "selector": format!(
            "{}={}",
            q.get("key").and_then(Value::as_str).unwrap_or(""),
            q.get("value").and_then(Value::as_str).unwrap_or("")
        ),
        "cpu": format!("{} / {}", fmt_cpu(h("max_cpu")), limit(q.get("cpu_milli"), cpu_of_milli)),
        "memory": format!(
            "{} / {}",
            fmt_bytes(h("max_memory")),
            limit(q.get("memory_bytes"), fmt_bytes)
        ),
        "pods": format!("{} / {}", count(h("pods")), limit(q.get("pods"), count)),
        "explicit": q.get("explicit").cloned().unwrap_or(Value::Null),
    })
}

const COLS: &[(&str, &str)] = &[
    ("SELECTOR", "/selector"),
    ("CPU HELD / QUOTA", "/cpu"),
    ("MEMORY HELD / QUOTA", "/memory"),
    ("PODS HELD / QUOTA", "/pods"),
];

/// Key: value lines of one quota: where its limits come from, held / quota per limit, then what
/// is held without a limit.
fn print_quota(q: &Value) {
    let r = row(q);
    let s = |k: &str| r.get(k).and_then(Value::as_str).unwrap_or("-").to_string();
    let h = |k: &str| q.get("held").and_then(|h| h.get(k));
    let limited = ["cpu_milli", "memory_bytes", "pods"]
        .iter()
        .any(|k| q.get(*k).is_some_and(|v| !v.is_null()));
    let source = if q.get("explicit") == Some(&json!(true)) {
        "its own"
    } else if limited {
        "the * quota of its key"
    } else {
        "none (unlimited)"
    };
    for (k, v) in [
        ("selector", s("selector")),
        ("quota", source.to_string()),
        ("cpu (held / quota)", s("cpu")),
        ("memory (held / quota)", s("memory")),
        ("pods (held / quota)", s("pods")),
        ("cpu reserved", fmt_cpu(h("reserved_cpu"))),
        ("memory reserved", fmt_bytes(h("reserved_memory"))),
        ("disk held", fmt_bytes(h("disk"))),
    ] {
        println!("{k:<23}{v}");
    }
}

pub async fn quota(g: &Global, c: QuotaCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        QuotaCmd::Set {
            selector,
            cpu,
            memory,
            pods,
        } => {
            let path = quota_path(&selector)?;
            let mut body = Map::new();
            if let Some(c) = cpu {
                body.insert("cpu_milli".into(), json!(millicores(c)?));
            }
            if let Some(m) = &memory {
                body.insert("memory_bytes".into(), json!(parse_size(m)?));
            }
            if let Some(p) = pods {
                body.insert("pods".into(), json!(p));
            }
            let v = write(&cl, "PUT", &path, Some(&Value::Object(body)), &[]).await?;
            done(g, format!("quota {selector} set"), &v);
            if !g.json {
                print_quota(&v);
            }
        }
        QuotaCmd::Get { selector } => {
            let v = get(&cl, &quota_path(&selector)?).await?;
            show(g, &v, print_quota);
        }
        QuotaCmd::Remove { selector } => {
            let v = write(&cl, "DELETE", &quota_path(&selector)?, None, &[]).await?;
            let msg = if v.get("removed") == Some(&json!(true)) {
                format!("quota {selector} removed")
            } else {
                format!("{selector} had no quota of its own")
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

pub async fn quotas(g: &Global) -> Result<()> {
    let cl = admin_client(g).await?;
    let rows = list(&cl, "/v3/quotas").await?;
    show_list(g, rows, COLS, Some(row));
    Ok(())
}
