//! (1.2.1) User-supplied TLS certificates: parsing and validating uploaded files, and
//! choosing the stored certificate that serves a domain (plans/1.2.1/implementation.md).

pub mod parse;
pub mod select;
