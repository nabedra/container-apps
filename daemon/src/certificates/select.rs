//! The one rule that picks the stored certificate serving a domain.

use crate::types::CertificateMeta;

/// Exact name before wildcard, then greater `not_after`, then smaller `id`.
pub fn select<'a>(_domain: &str, _stored: &'a [CertificateMeta]) -> Option<&'a CertificateMeta> {
    None
}
