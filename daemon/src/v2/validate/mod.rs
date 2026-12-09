//! Shared validation of v2 specs (v2.md §7): one file per owning package. Each returns the
//! first error in document order as `Error::invalid_at(path, reason)`.

pub mod app; // P2
pub mod connection; // P5
pub mod cron; // P4
pub mod prices; // P10
pub mod webhook; // P5
