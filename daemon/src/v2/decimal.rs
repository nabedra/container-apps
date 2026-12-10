//! Owner: P10 (usage and costs). Exact decimals for prices and costs (change-map 2.7): no
//! binary floating point anywhere in a money path.
//!
//! A price is a decimal string with at most 18 integer digits and 18 fractional digits
//! (`validate::prices::decimal`), held as an integer count of 10^-18 ([`Price`], fits `u128`).
//! A cost is `quantity x price / divisor`, where the quantity is integer core-ms or MiB-ms and
//! the divisor turns it into core-hours, GiB-hours or GiB-months (730 h). Products of a 64-bit
//! quantity and a 120-bit price do not fit 128 bits, so costs are kept as exact numerators
//! over one common denominator [`DENOMINATOR`] in 256-bit integers ([`Money`]) and rounded
//! once, half up, to the currency's minor unit when a row is returned ([`Money::format`]).

use crate::error::{Error, Result};
use std::cmp::Ordering;

/// Fractional digits of a [`Price`].
pub const PRICE_SCALE_DIGITS: u32 = 18;
const PRICE_SCALE: u128 = 1_000_000_000_000_000_000;
const MS_PER_HOUR: u128 = 3_600_000;
const MIB_PER_GIB: u128 = 1024;
/// Hours in a month of disk pricing (plan `usage.md`).
pub const HOURS_PER_MONTH: u128 = 730;
/// Every cost numerator is over this: 10^18 x ms/h x MiB/GiB x h/month (about 2.7e30).
pub const DENOMINATOR: u128 = PRICE_SCALE * MS_PER_HOUR * MIB_PER_GIB * HOURS_PER_MONTH;

/// A non-negative price in units of 10^-18.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Price(pub u128);

impl Price {
    /// Parses a normalized or unnormalized price string (`^[0-9]+(\.[0-9]{1,18})?$`, at most
    /// 18 integer digits once leading zeros are dropped).
    pub fn parse(s: &str) -> Result<Price> {
        let bad = || Error::invalid(format!("{s:?} is not a price decimal"));
        let (int, frac) = s.split_once('.').unwrap_or((s, ""));
        if int.is_empty() || !int.bytes().all(|b| b.is_ascii_digit()) {
            return Err(bad());
        }
        if frac.len() > PRICE_SCALE_DIGITS as usize || !frac.bytes().all(|b| b.is_ascii_digit()) {
            return Err(bad());
        }
        if s.contains('.') && frac.is_empty() {
            return Err(bad());
        }
        let int = int.trim_start_matches('0');
        if int.len() > 18 {
            return Err(bad());
        }
        let whole: u128 = if int.is_empty() {
            0
        } else {
            int.parse().map_err(|_| bad())?
        };
        let mut f: u128 = if frac.is_empty() {
            0
        } else {
            frac.parse().map_err(|_| bad())?
        };
        for _ in frac.len()..PRICE_SCALE_DIGITS as usize {
            f *= 10;
        }
        Ok(Price(whole * PRICE_SCALE + f))
    }
}

/// What a quantity is priced in.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unit {
    /// core-ms priced per core-hour.
    CoreHour,
    /// MiB-ms priced per GiB-hour.
    GibHour,
    /// MiB-ms priced per GiB-month (730 hours).
    GibMonth,
}

impl Unit {
    /// The factor that puts `quantity x price` over [`DENOMINATOR`].
    fn factor(self) -> u128 {
        match self {
            Unit::CoreHour => MIB_PER_GIB * HOURS_PER_MONTH,
            Unit::GibHour => HOURS_PER_MONTH,
            Unit::GibMonth => 1,
        }
    }
}

/// An exact non-negative amount of money: `numerator / DENOMINATOR` currency units.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Money(U256);

impl Money {
    pub const ZERO: Money = Money(U256::ZERO);

    /// `quantity` (core-ms or MiB-ms) at `price` per `unit`, exactly.
    pub fn cost(quantity: u64, price: Price, unit: Unit) -> Money {
        // quantity < 2^64 and factor < 2^20: the product fits 128 bits.
        let scaled = u128::from(quantity) * unit.factor();
        Money(U256::mul(scaled, price.0))
    }

    /// The exact sum. Saturates at 2^256 - 1, far beyond any cost a cluster can accrue.
    pub fn add(self, other: Money) -> Money {
        Money(self.0.saturating_add(other.0))
    }

    /// Rounded once, half up, to `minor_digits` fractional digits, as a decimal string
    /// (`"12.40"`, `"0.00"`, `"1234"` for 0 digits).
    pub fn format(self, minor_digits: u32) -> String {
        let scaled = self.0.saturating_mul_small(10u64.pow(minor_digits));
        let (q, r) = scaled.div_rem(DENOMINATOR);
        // Half up: a remainder of at least half the denominator rounds away from zero.
        let q = if r >= DENOMINATOR - DENOMINATOR / 2 {
            q.saturating_add(U256::from(1))
        } else {
            q
        };
        let digits = q.to_decimal();
        if minor_digits == 0 {
            return digits;
        }
        let m = minor_digits as usize;
        let padded = if digits.len() <= m {
            format!("{}{digits}", "0".repeat(m + 1 - digits.len()))
        } else {
            digits
        };
        let (int, frac) = padded.split_at(padded.len() - m);
        format!("{int}.{frac}")
    }
}

/// Digits of the currency's minor unit (ISO 4217); 2 for every code not listed.
pub fn minor_digits(currency: &str) -> u32 {
    match currency {
        "BIF" | "CLP" | "DJF" | "GNF" | "ISK" | "JPY" | "KMF" | "KRW" | "PYG" | "RWF" | "UGX"
        | "UYI" | "VND" | "VUV" | "XAF" | "XOF" | "XPF" => 0,
        "BHD" | "IQD" | "JOD" | "KWD" | "LYD" | "OMR" | "TND" => 3,
        "CLF" | "UYW" => 4,
        _ => 2,
    }
}

/// An unsigned 256-bit integer, little-endian 64-bit limbs. Only what costs need.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct U256([u64; 4]);

impl U256 {
    const ZERO: U256 = U256([0; 4]);
    const MAX: U256 = U256([u64::MAX; 4]);

    fn from(v: u128) -> U256 {
        U256([v as u64, (v >> 64) as u64, 0, 0])
    }

    /// The full product of two 128-bit numbers.
    fn mul(a: u128, b: u128) -> U256 {
        let a = [a as u64, (a >> 64) as u64];
        let b = [b as u64, (b >> 64) as u64];
        let mut out = [0u64; 4];
        for (i, &x) in a.iter().enumerate() {
            let mut carry: u128 = 0;
            for (j, &y) in b.iter().enumerate() {
                let t = u128::from(x) * u128::from(y) + u128::from(out[i + j]) + carry;
                out[i + j] = t as u64;
                carry = t >> 64;
            }
            let mut k = i + 2;
            while carry != 0 && k < 4 {
                let t = u128::from(out[k]) + carry;
                out[k] = t as u64;
                carry = t >> 64;
                k += 1;
            }
        }
        U256(out)
    }

    fn saturating_add(self, o: U256) -> U256 {
        let mut out = [0u64; 4];
        let mut carry = 0u128;
        for (i, slot) in out.iter_mut().enumerate() {
            let t = u128::from(self.0[i]) + u128::from(o.0[i]) + carry;
            *slot = t as u64;
            carry = t >> 64;
        }
        if carry != 0 { U256::MAX } else { U256(out) }
    }

    fn saturating_mul_small(self, m: u64) -> U256 {
        let mut out = [0u64; 4];
        let mut carry = 0u128;
        for (i, slot) in out.iter_mut().enumerate() {
            let t = u128::from(self.0[i]) * u128::from(m) + carry;
            *slot = t as u64;
            carry = t >> 64;
        }
        if carry != 0 { U256::MAX } else { U256(out) }
    }

    fn bit(&self, i: usize) -> bool {
        (self.0[i / 64] >> (i % 64)) & 1 == 1
    }

    fn set_bit(&mut self, i: usize) {
        self.0[i / 64] |= 1 << (i % 64);
    }

    /// Quotient and remainder by `d` (`d < 2^127`, so the shifted remainder fits 128 bits).
    fn div_rem(self, d: u128) -> (U256, u128) {
        debug_assert!(d != 0 && d < 1 << 127);
        let mut q = U256::ZERO;
        let mut r: u128 = 0;
        for i in (0..256).rev() {
            r = (r << 1) | u128::from(self.bit(i));
            if r >= d {
                r -= d;
                q.set_bit(i);
            }
        }
        (q, r)
    }

    fn is_zero(&self) -> bool {
        self.0 == [0; 4]
    }

    fn to_decimal(self) -> String {
        if self.is_zero() {
            return "0".into();
        }
        let mut digits = Vec::new();
        let mut v = self;
        while !v.is_zero() {
            let (q, r) = v.div_rem(10);
            digits.push(b'0' + r as u8);
            v = q;
        }
        digits.reverse();
        String::from_utf8(digits).unwrap_or_default()
    }
}

impl PartialOrd for U256 {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for U256 {
    fn cmp(&self, other: &Self) -> Ordering {
        self.0.iter().rev().cmp(other.0.iter().rev())
    }
}
