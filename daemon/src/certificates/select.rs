//! The one rule that picks the stored certificate serving a domain.

use std::cmp::Ordering;

use crate::types::CertificateMeta;

/// Exact name before wildcard, then greater `not_after`, then smaller `id`.
pub fn select<'a>(domain: &str, stored: &'a [CertificateMeta]) -> Option<&'a CertificateMeta> {
    stored
        .iter()
        .filter_map(|meta| match_kind(domain, meta).map(|exact| (exact, meta)))
        .min_by(|(a_exact, a), (b_exact, b)| better(*a_exact, a, *b_exact, b))
        .map(|(_, meta)| meta)
}

/// Whether one stored name covers `domain`, case-insensitively. `*.rest` covers
/// `label.rest` for exactly one non-empty label, and never `rest` itself.
pub fn covers(name: &str, domain: &str) -> bool {
    match name.strip_prefix("*.") {
        Some(rest) => domain
            .split_once('.')
            .is_some_and(|(label, tail)| !label.is_empty() && tail.eq_ignore_ascii_case(rest)),
        None => name.eq_ignore_ascii_case(domain),
    }
}

/// `Some(true)` when a name equals `domain`, `Some(false)` when only a wildcard covers it.
fn match_kind(domain: &str, meta: &CertificateMeta) -> Option<bool> {
    let mut covered = false;
    for name in &meta.domains {
        if !name.starts_with("*.") && name.eq_ignore_ascii_case(domain) {
            return Some(true);
        }
        covered |= covers(name, domain);
    }
    covered.then_some(false)
}

/// `Less` when `a` should serve rather than `b`.
fn better(a_exact: bool, a: &CertificateMeta, b_exact: bool, b: &CertificateMeta) -> Ordering {
    b_exact
        .cmp(&a_exact)
        .then_with(|| b.not_after.cmp(&a.not_after))
        .then_with(|| a.id.cmp(&b.id))
}
