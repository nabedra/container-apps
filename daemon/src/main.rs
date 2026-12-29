//! The `nca` program. All of it is in the library: see `cli/main.rs`.

#[cfg(not(feature = "daemon"))]
include!("laptop.rs");

#[cfg(feature = "daemon")]
fn main() {
    nabedra_container_apps::cli::main::main()
}
