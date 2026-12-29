// The portable client uses the same parser, wire client and TLS policy as Linux.
pub mod api {
    pub mod client;
}
#[path = "auth/tls.rs"]
pub mod auth;
pub mod cli;
pub mod contract;
pub mod error;

pub use error::{Error, ErrorCode, Result};
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

pub mod types {
    pub type LogStream =
        std::pin::Pin<Box<dyn futures_util::Stream<Item = crate::Result<bytes::Bytes>> + Send>>;
}

fn main() {
    cli::main::main()
}
