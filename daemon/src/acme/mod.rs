//! (1.2.6) Automatic certificates: the client for the certificate authority (ACME, RFC 8555), the
//! leader's task that gets and renews them, and the cluster's own root for `https="internal"`
//! (`plans/1.2.6/README.md`, section 2). The state is in `state::automatic`.

pub mod handover;
