//! Owner: P0 (foundation). Units of admin API: sizes in bytes and their
//! canonical strings, durations in milliseconds, CPU in cores on the wire and millicores
//! inside the daemon.

use crate::contract::wire::{Max, UNLIMITED};
use crate::error::{Error, Result};
use serde::Deserializer;
use serde::de;
use serde_json::Value;
use std::fmt;

const BINARY: [(&str, u64); 5] = [
    ("Pi", 1 << 50),
    ("Ti", 1 << 40),
    ("Gi", 1 << 30),
    ("Mi", 1 << 20),
    ("Ki", 1 << 10),
];
const DECIMAL: [(&str, u64); 6] = [
    ("P", 1_000_000_000_000_000),
    ("T", 1_000_000_000_000),
    ("G", 1_000_000_000),
    ("M", 1_000_000),
    ("K", 1_000),
    ("k", 1_000),
];

/// The largest of `Pi Ti Gi Mi Ki` that divides `bytes` exactly, else plain digits:
/// `3221225472` -> `"3Gi"`, `1610612736` -> `"1536Mi"`, `1000` -> `"1000"`, `0` -> `"0"`.
pub fn canonical_size(bytes: u64) -> String {
    if bytes != 0 {
        for (unit, factor) in BINARY {
            if bytes % factor == 0 {
                return format!("{}{unit}", bytes / factor);
            }
        }
    }
    bytes.to_string()
}

/// `<number><unit>` with units `Ki Mi Gi Ti Pi`, `K M G T P` or `k`, or plain digits. The
/// number may have a fraction as long as the result is a whole number of bytes.
pub fn parse_size(s: &str) -> Result<u64> {
    let bad = || Error::invalid(format!("bad size {s:?}"));
    let (number, factor) = BINARY
        .iter()
        .chain(DECIMAL.iter())
        .find_map(|(unit, f)| s.strip_suffix(unit).map(|n| (n, *f)))
        .unwrap_or((s, 1));
    let (whole, frac) = match number.split_once('.') {
        Some((w, f)) => (w, f),
        None => (number, ""),
    };
    if whole.is_empty() || !whole.bytes().all(|b| b.is_ascii_digit()) {
        return Err(bad());
    }
    if !frac.bytes().all(|b| b.is_ascii_digit()) || (number.contains('.') && frac.is_empty()) {
        return Err(bad());
    }
    let digits = format!("{whole}{frac}");
    let scale = 10u128
        .checked_pow(u32::try_from(frac.len()).map_err(|_| bad())?)
        .ok_or_else(bad)?;
    let n: u128 = digits.parse().map_err(|_| bad())?;
    let total = n.checked_mul(u128::from(factor)).ok_or_else(bad)?;
    if total % scale != 0 {
        return Err(Error::invalid(format!(
            "size {s:?} is not a whole number of bytes"
        )));
    }
    u64::try_from(total / scale).map_err(|_| bad())
}

/// Renders milliseconds in the largest exact unit of `d h m s ms`: `300000` -> `"5m"`.
pub fn format_duration_ms(ms: u64) -> String {
    for (unit, factor) in [
        ("d", 86_400_000),
        ("h", 3_600_000),
        ("m", 60_000),
        ("s", 1_000),
    ] {
        if ms != 0 && ms % factor == 0 {
            return format!("{}{unit}", ms / factor);
        }
    }
    format!("{ms}ms")
}

/// `<int><unit>` with units `ms s m h d` -> milliseconds.
pub fn parse_duration_ms(s: &str) -> Result<u64> {
    let bad = || Error::invalid(format!("bad duration {s:?}"));
    let (number, factor) = [
        ("ms", 1),
        ("s", 1_000),
        ("m", 60_000),
        ("h", 3_600_000),
        ("d", 86_400_000),
    ]
    .into_iter()
    .find_map(|(unit, f)| s.strip_suffix(unit).map(|n| (n, f)))
    .ok_or_else(bad)?;
    if number.is_empty() || !number.bytes().all(|b| b.is_ascii_digit()) {
        return Err(bad());
    }
    let n: u64 = number.parse().map_err(|_| bad())?;
    n.checked_mul(factor).ok_or_else(bad)
}

/// Cores on the wire -> millicores: a positive, finite multiple of 0.001.
pub fn cpu_to_milli(cores: f64) -> Result<u64> {
    if !cores.is_finite() || cores <= 0.0 {
        return Err(Error::invalid("must be greater than 0"));
    }
    if cores > 1e12 {
        return Err(Error::invalid("CPU exceeds 10^12 cores"));
    }
    let milli = (cores * 1000.0).round();
    if milli < 1.0 || milli / 1000.0 != cores {
        return Err(Error::invalid("must be a multiple of 0.001"));
    }
    Ok(milli as u64)
}

/// Millicores -> cores on the wire.
pub fn milli_to_cpu(milli: u64) -> f64 {
    milli as f64 / 1000.0
}

// ───────────────────────────── serde helpers for spec fields ─────────────────────────────
//
// Spec sizes and durations are integers on the wire. A hand-written `-f` file may
// also use the SDK's strings (`"512Mi"`, `"5m"`, plan "Signature conventions"); both decode to
// the same integer, so normalization sees one form. Booleans and fractions are
// refused.

#[derive(Clone, Copy)]
struct SizeVisitor;

impl<'de> de::Visitor<'de> for SizeVisitor {
    type Value = u64;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a size: integer bytes or a string such as \"512Mi\"")
    }
    fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<u64, E> {
        Ok(v)
    }
    fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<u64, E> {
        u64::try_from(v).map_err(|_| E::custom("a size cannot be negative"))
    }
    fn visit_str<E: de::Error>(self, v: &str) -> std::result::Result<u64, E> {
        parse_size(v).map_err(|e| E::custom(e.message))
    }
}

#[derive(Clone, Copy)]
struct DurationVisitor;

impl<'de> de::Visitor<'de> for DurationVisitor {
    type Value = u64;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a duration: integer milliseconds or a string such as \"30s\" or \"5m\"")
    }
    fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<u64, E> {
        Ok(v)
    }
    fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<u64, E> {
        u64::try_from(v).map_err(|_| E::custom("a duration cannot be negative"))
    }
    fn visit_str<E: de::Error>(self, v: &str) -> std::result::Result<u64, E> {
        parse_duration_ms(v).map_err(|e| E::custom(e.message))
    }
}

struct OptionOf<V>(V);

impl<'de, V: de::Visitor<'de, Value = u64> + Copy> de::Visitor<'de> for OptionOf<V> {
    type Value = Option<u64>;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.expecting(f)?;
        f.write_str(", or null")
    }
    fn visit_none<E: de::Error>(self) -> std::result::Result<Option<u64>, E> {
        Ok(None)
    }
    fn visit_unit<E: de::Error>(self) -> std::result::Result<Option<u64>, E> {
        Ok(None)
    }
    fn visit_some<D: Deserializer<'de>>(self, d: D) -> std::result::Result<Option<u64>, D::Error> {
        d.deserialize_any(self.0).map(Some)
    }
}

/// One step of a rollout, a percentage of the visitors. Validation checks its range.
struct Step(u32);

impl<'de> de::Deserialize<'de> for Step {
    fn deserialize<D: Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        struct V;
        impl de::Visitor<'_> for V {
            type Value = Step;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a whole number of percent")
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<Step, E> {
                u32::try_from(v)
                    .map(Step)
                    .map_err(|_| E::custom("must be from 0 to 99"))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<Step, E> {
                u64::try_from(v)
                    .map_err(|_| E::custom("must be from 0 to 99"))
                    .and_then(|v| self.visit_u64(v))
            }
        }
        d.deserialize_any(V)
    }
}

/// `#[serde(deserialize_with)]` for the steps of a rollout: whole numbers of percent.
pub fn de_steps<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<Vec<u32>, D::Error> {
    let steps: Vec<Step> = de::Deserialize::deserialize(d)?;
    Ok(steps.into_iter().map(|Step(s)| s).collect())
}

/// `#[serde(deserialize_with)]` for a size in bytes: an integer or a size string.
pub fn de_size<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<u64, D::Error> {
    d.deserialize_any(SizeVisitor)
}

/// As [`de_size`], nullable.
pub fn de_opt_size<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<Option<u64>, D::Error> {
    d.deserialize_option(OptionOf(SizeVisitor))
}

/// `#[serde(deserialize_with)]` for a declared `max_cpu`: cores, [`UNLIMITED`] or `null`.
pub fn de_max_cpu<'de, D: Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<Max<f64>>, D::Error> {
    de_max(d, |v| {
        let cores = v.as_f64();
        cores.ok_or_else(|| format!("expected a number of cores or {UNLIMITED:?}, got {v}"))
    })
}

/// As [`de_max_cpu`], for `max_memory`: a size.
pub fn de_max_memory<'de, D: Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<Max<u64>>, D::Error> {
    de_max(d, |v| de_size(v).map_err(|e| e.to_string()))
}

fn de_max<'de, D: Deserializer<'de>, T>(
    d: D,
    number: fn(Value) -> std::result::Result<T, String>,
) -> std::result::Result<Option<Max<T>>, D::Error> {
    match de::Deserialize::deserialize(d)? {
        Value::Null => Ok(None),
        Value::String(word) if word == UNLIMITED => Ok(Some(Max::Unlimited)),
        v => (number(v).map(|n| Some(Max::At(n)))).map_err(de::Error::custom),
    }
}

/// `#[serde(serialize_with)]` of [`Max::Unlimited`].
pub fn unlimited<S: serde::Serializer>(s: S) -> std::result::Result<S::Ok, S::Error> {
    s.serialize_str(UNLIMITED)
}

/// `#[serde(deserialize_with)]` for a duration in ms: an integer or a duration string.
pub fn de_duration<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<u64, D::Error> {
    d.deserialize_any(DurationVisitor)
}

/// As [`de_duration`], nullable.
pub fn de_opt_duration<'de, D: Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<u64>, D::Error> {
    d.deserialize_option(OptionOf(DurationVisitor))
}
