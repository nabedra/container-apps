//! (1.2.5) Cluster links: the website of a platform controls this cluster through the admin API
//! (v3.md "Cluster links", `plans/1.2.5/README.md`).
//!
//! - [`token`]: the token `nca setup` takes, and the one `check` call it is good for before a
//!   link exists.
//! - The link itself is replicated state (`state::links`), its routes are `api::v2::links`, and
//!   what it may call is decided in `api::v2` (`LinkCaller`).

pub mod token;
