//! Owner: P2a. Validation and normalization of `PriceSheet` (v2.md §7.5; plan `usage.md`).
//!
//! Order in which failures are reported: `currency`, `rules` (empty), then each `rules[i]`:
//! `match` (by key), `cpu_core_hour`, `memory_gib_hour`, `disk_gib_month`; then the last
//! rule's `match` not being the default.

use super::{bad, field, index, labels};
use crate::error::Result;
use crate::v2::wire;
use serde_json::{Map, Value};

/// At most this many digits before the decimal point: prices feed `i128` fixed-point
/// arithmetic with 18 fractional digits (change-map 2.7), which must not overflow (decision).
pub const MAX_INTEGER_DIGITS: usize = 18;

/// Checks every state-independent rule of `spec`.
pub fn validate(spec: &wire::PriceSheet) -> Result<()> {
    normalized(spec).map(|_| ())
}

/// A price `^[0-9]+(\.[0-9]{1,18})?$`, normalized: leading integer zeros and trailing
/// fractional zeros dropped (`"0.040"` -> `"0.04"`, `"1.0"` -> `"1"`, `"00"` -> `"0"`).
pub fn decimal(path: &str, s: &str) -> Result<String> {
    let form = || {
        bad(
            path,
            format!(
                "{s:?} is not a decimal string: digits with an optional '.' and 1-18 fractional digits, e.g. \"0.040\""
            ),
        )
    };
    let (int, frac) = match s.split_once('.') {
        Some((i, f)) => (i, Some(f)),
        None => (s, None),
    };
    if int.is_empty() || !int.bytes().all(|b| b.is_ascii_digit()) {
        return Err(form());
    }
    if let Some(f) = frac
        && (f.is_empty() || f.len() > 18 || !f.bytes().all(|b| b.is_ascii_digit()))
    {
        return Err(form());
    }
    let int = int.trim_start_matches('0');
    let int = if int.is_empty() { "0" } else { int };
    if int.len() > MAX_INTEGER_DIGITS {
        return Err(bad(
            path,
            format!("{s:?} is too large (at most {MAX_INTEGER_DIGITS} integer digits)"),
        ));
    }
    let frac = frac.unwrap_or("").trim_end_matches('0');
    Ok(if frac.is_empty() {
        int.to_string()
    } else {
        format!("{int}.{frac}")
    })
}

/// The canonical declaration: defaults filled, prices normalized, `match: null` written
/// `{}`, rules in their given order (first match wins).
pub fn normalized(spec: &wire::PriceSheet) -> Result<Value> {
    let c = spec.currency.as_bytes();
    if c.len() != 3 || !c.iter().all(u8::is_ascii_uppercase) {
        return Err(bad(
            "currency",
            format!(
                "{:?} is not an ISO 4217 code: three uppercase letters such as \"USD\" or \"EUR\"",
                spec.currency
            ),
        ));
    }
    if spec.rules.is_empty() {
        return Err(bad(
            "rules",
            "must not be empty: end the sheet with a default rule (match {})",
        ));
    }
    let mut rules = Vec::with_capacity(spec.rules.len());
    for (i, r) in spec.rules.iter().enumerate() {
        let at = index("rules", i);
        let empty = wire::Labels::new();
        let matched = labels(
            &field(&at, "match"),
            r.match_labels.as_ref().unwrap_or(&empty),
        )?;
        let mut m = Map::new();
        m.insert("match".into(), matched);
        for (name, v) in [
            ("cpu_core_hour", &r.cpu_core_hour),
            ("memory_gib_hour", &r.memory_gib_hour),
            ("disk_gib_month", &r.disk_gib_month),
        ] {
            m.insert(name.into(), Value::String(decimal(&field(&at, name), v)?));
        }
        rules.push(Value::Object(m));
    }
    let last = spec.rules.len() - 1;
    if spec.rules[last]
        .match_labels
        .as_ref()
        .is_some_and(|m| !m.is_empty())
    {
        return Err(bad(
            field(&index("rules", last), "match"),
            "the last rule must be the default (match {} or null) so every machine has a price",
        ));
    }
    let mut m = Map::new();
    m.insert("currency".into(), Value::String(spec.currency.clone()));
    m.insert(
        "basis".into(),
        Value::String(
            match spec.basis {
                wire::PriceBasis::Reserved => "reserved",
                wire::PriceBasis::Used => "used",
                wire::PriceBasis::ReservedBurst => "reserved+burst",
            }
            .into(),
        ),
    );
    m.insert("rules".into(), Value::Array(rules));
    Ok(Value::Object(m))
}
