//! (1.2.1) The `certificate` table: `PutCertificate`, `DeleteCertificate` and
//! `CertificateExpiry` (plans/1.2.1/implementation.md, "State").

use super::apply::Ctx;
use crate::error::Error;
use crate::types::*;

/// `PutCertificate`: answers [`Outcome::Certificate`].
pub(crate) fn put(_ctx: &Ctx<'_>, _row: &CertificateRow) -> Response {
    Err(Error::invalid("not implemented"))
}

/// `DeleteCertificate`.
pub(crate) fn delete(_ctx: &Ctx<'_>, _id: &str, _force: bool) -> Response {
    Err(Error::invalid("not implemented"))
}

/// `CertificateExpiry`.
pub(crate) fn expiry(_ctx: &Ctx<'_>, _id: &str, _days: u32) -> Response {
    Err(Error::invalid("not implemented"))
}
