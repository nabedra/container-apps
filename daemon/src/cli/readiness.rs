//! A private load balancer probe, separate from both app and administration routes.

use crate::{Node, Result, cluster, proxy::Edge};
use hyper::{Method, Request, Response, StatusCode, body::Incoming};
use std::{convert::Infallible, net::SocketAddr, sync::Arc, time::Duration};
use tokio::{net::TcpListener, task::JoinSet, time};

pub(super) fn address(node: &Node) -> Result<Option<SocketAddr>> {
    if node.cluster.is_none() {
        return Ok(None);
    }
    let Some(raw) = node.local.get(cluster::keys::INGRESS_READY)? else {
        return Ok(None);
    };
    let addr = serde_json::from_slice(&raw)?;
    if let Some(addr) = addr {
        cluster::validate_ready_address(addr)?;
    }
    Ok(addr)
}

async fn probe(req: Request<Incoming>, proxy: Arc<Edge>) -> Result<Response<String>, Infallible> {
    let status = if req.method() != Method::GET || req.uri().path() != "/ready" {
        StatusCode::NOT_FOUND
    } else if proxy.proxy_ready().await {
        StatusCode::OK
    } else {
        StatusCode::SERVICE_UNAVAILABLE
    };
    let mut reply = Response::new(String::new());
    *reply.status_mut() = status;
    Ok(reply)
}

/// Dropping this future on leave closes the listener and every outstanding probe.
pub(super) async fn serve(address: Option<SocketAddr>, proxy: Arc<Edge>) -> ! {
    let Some(addr) = address else {
        std::future::pending().await
    };
    let mut probes = JoinSet::new();
    loop {
        let listener = match TcpListener::bind(addr).await {
            Ok(listener) => listener,
            Err(error) => {
                tracing::warn!(%addr, %error, "cannot listen for ingress readiness");
                time::sleep(Duration::from_secs(5)).await;
                continue;
            }
        };
        loop {
            let (stream, _) = match listener.accept().await {
                Ok(pair) => pair,
                Err(error) => {
                    tracing::warn!(%error, "cannot accept ingress readiness probe");
                    time::sleep(Duration::from_secs(1)).await;
                    break;
                }
            };
            while probes.try_join_next().is_some() {}
            let proxy = proxy.clone();
            probes.spawn(async move {
                let service = hyper::service::service_fn(move |req| probe(req, proxy.clone()));
                let request = hyper::server::conn::http1::Builder::new()
                    .keep_alive(false)
                    .serve_connection(hyper_util::rt::TokioIo::new(stream), service);
                let _ = time::timeout(Duration::from_secs(5), request).await;
            });
        }
    }
}
