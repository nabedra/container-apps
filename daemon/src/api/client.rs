//! Owner: F. Plan: CLI reference ("The first group ... talk to the local daemon over the
//! Unix socket; everything else uses the admin API, locally or through a context").
//!
//! The one HTTP client of the admin API (CLI, tests) and of the peer API (view sync, status,
//! Raft RPC and forwarding, join). `hyper` HTTP/1.1 over a Unix socket or over
//! `tokio-rustls`; errors decode [`crate::error::ErrorBody`] back into [`crate::Error`].

use crate::Result;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

#[derive(Clone, Debug)]
pub enum Endpoint {
    Unix(PathBuf),
    /// TLS; `ca_pem` pins the cluster CA (contexts) or `None` for the native roots.
    Tls {
        addr: SocketAddr,
        server_name: String,
    },
}

#[derive(Clone)]
pub struct Client {
    pub endpoint: Endpoint,
    /// `Authorization: Bearer ...` for the admin API.
    pub token: Option<String>,
    /// Client config with the machine certificate for the peer API, or CA-pinned for contexts.
    pub tls: Option<Arc<rustls::ClientConfig>>,
}

impl Client {
    /// The local daemon over `/run/nca/nca.sock`.
    pub fn local(socket: PathBuf) -> Client {
        Client {
            endpoint: Endpoint::Unix(socket),
            token: None,
            tls: None,
        }
    }

    /// JSON request; `body` `None` sends no body. Extra headers: `If-Match`, `Idempotency-Key`.
    pub async fn request<T: serde::de::DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<T> {
        todo!("F")
    }

    /// Streaming response (logs, `events?follow=1`), one chunk at a time.
    pub async fn stream(&self, path: &str) -> Result<crate::types::LogStream> {
        todo!("F")
    }
}

/// `~/.config/nca/contexts.json`.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct Contexts {
    pub current: Option<String>,
    pub contexts: std::collections::BTreeMap<String, Context>,
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Context {
    pub endpoint: String,
    pub token: Option<String>,
    pub ca_pem: Option<String>,
}
