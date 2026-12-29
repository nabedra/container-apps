//! Dedicated HTTP/1.1 connections. Each hop reads only when the next
//! consumer can accept data. No pooled retries and no bearer at the worker.
use super::{ApiContext, Lifetime, http};
use crate::api::client;
use crate::machine::sandboxes::Session;
use crate::state::sandboxes::worker::Target;
use crate::types::{MachineRecord, SandboxRecord};
use crate::{Error, NodeCluster, Result};
use axum::body::Body;
use axum::http::{HeaderMap, Method, Request, Response, StatusCode, header};
use futures_util::StreamExt;
use hyper_util::rt::TokioIo;
use std::net::SocketAddr;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite, copy_bidirectional};
use tokio::time::timeout;

pub(in crate::api) async fn to_voter(
    ctx: &ApiContext,
    cluster: &NodeCluster,
    addr: SocketAddr,
    req: Request<Body>,
    operator: bool,
) -> Result<Response<Body>> {
    let path = format!("/peer/v1/admin{}", req.uri().path());
    let lifetime = Lifetime::new(&req);
    let next = Hop::Voter { operator };
    forward(ctx, cluster, addr, next, path, req, lifetime).await
}

pub(super) async fn to_worker(
    ctx: &ApiContext,
    cluster: &NodeCluster,
    host: &MachineRecord,
    record: &SandboxRecord,
    action: &str,
    req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let path = format!(
        "/peer/v1/sandboxes/{}/{}/{action}",
        record.id, record.incarnation
    );
    let next = Hop::Worker { host, record };
    forward(ctx, cluster, host.info.advertise, next, path, req, lifetime).await
}

enum Hop<'a> {
    Voter {
        operator: bool,
    },
    Worker {
        host: &'a MachineRecord,
        record: &'a SandboxRecord,
    },
}

// A detached HTTP driver could otherwise keep polling an upload after
// the handler that owned it was cancelled by revocation or disconnect.
struct Driver(tokio::task::JoinHandle<()>);

impl Drop for Driver {
    fn drop(&mut self) {
        self.0.abort();
    }
}

async fn connect(
    ctx: &ApiContext,
    cluster: &NodeCluster,
    addr: SocketAddr,
    hop: &Hop<'_>,
) -> Result<(hyper::client::conn::http1::SendRequest<Body>, Driver)> {
    let tls = crate::auth::PeerTls::new(&cluster.identity)?;
    let (config, server) = match hop {
        Hop::Voter { .. } => (
            tls.client.clone(),
            rustls::pki_types::ServerName::IpAddress(addr.ip().into()),
        ),
        Hop::Worker { host, .. } => (
            tls.member_client.clone(),
            rustls::pki_types::ServerName::try_from(format!("m{}.nca", host.id))
                .map_err(Error::internal)?,
        ),
    };
    let tcp = client::connect_tcp(client::listen_bind(ctx.cfg.listen), addr)
        .await
        .map_err(|_| Error::unavailable("cannot reach sandbox relay"))?;
    let _ = tcp.set_nodelay(true);
    let io = tokio_rustls::TlsConnector::from(config)
        .connect(server, tcp)
        .await
        .map_err(|_| Error::unavailable("sandbox relay TLS handshake failed"))?;
    let peer = io.get_ref().1;
    crate::auth::check_exchange(peer)?;
    if let Hop::Worker { host, record } = hop {
        // Check the committed recipient key as well as the machine DNS
        // name before sending any command, file data or other client input.
        let der = peer
            .peer_certificates()
            .and_then(|certs| certs.first())
            .ok_or_else(|| Error::unavailable("missing sandbox machine certificate"))?;
        let (id, _, key) = tls.peer_identity(der.as_ref())?;
        let target = Target {
            id: record.id.clone(),
            incarnation: record.incarnation,
            version: record.version,
        };
        let state = cluster
            .group_state()
            .ok_or_else(|| Error::unavailable("not a voter"))?;
        if id != host.id || !state.sandbox_current(id, &key, &target)? {
            return Err(Error::unavailable("sandbox assignment changed"));
        }
    }
    let (sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(io)).await?;
    let driver = tokio::spawn(async move {
        let _ = connection.with_upgrades().await;
    });
    Ok((sender, Driver(driver)))
}

async fn forward(
    ctx: &ApiContext,
    cluster: &NodeCluster,
    addr: SocketAddr,
    hop: Hop<'_>,
    mut path: String,
    mut req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let tunnel = req.uri().path().ends_with("/connect");
    let upgrade = if tunnel {
        Some(upgrade(&mut req)?)
    } else {
        None
    };
    if let Some(q) = req.uri().query() {
        path.push('?');
        path.push_str(q);
    }
    let write = req.method() != Method::GET;
    let mut request = Request::builder()
        .method(req.method())
        .uri(path)
        .header(header::HOST, addr.to_string())
        .header(crate::contract::DAEMON_VERSION_HEADER, crate::VERSION);
    if let Some(id) = req.extensions().get::<http::RequestId>() {
        request = request.header(http::REQUEST_ID_HEADER, &id.0);
    }
    if let Hop::Voter { operator } = hop {
        if let Some(value) = req.headers().get(header::AUTHORIZATION) {
            request = request.header(header::AUTHORIZATION, value);
        }
        if operator {
            request = request.header(crate::api::relay::LOCAL_OPERATOR_HEADER, "1");
        }
    }
    if tunnel {
        request = request
            .header(header::CONNECTION, "Upgrade")
            .header(header::UPGRADE, "tcp");
    }
    let request = request
        .body(req.into_body())
        .map_err(|_| Error::invalid("invalid sandbox request"))?;
    let (mut sender, driver) = timeout(http::CONNECT_TIMEOUT, connect(ctx, cluster, addr, &hop))
        .await
        .map_err(|_| Error::unavailable("sandbox relay connection timed out"))??;
    let mut response = sender.send_request(request).await.map_err(|_| {
        if write {
            Error::unknown_outcome("sandbox relay closed before confirming the write")
        } else {
            Error::unavailable("sandbox relay disconnected")
        }
    })?;
    if response.status() == StatusCode::SWITCHING_PROTOCOLS {
        let upstream = upgrade
            .filter(|_| tcp_upgrade(response.headers()))
            .ok_or_else(|| Error::unavailable("unexpected sandbox upgrade"))?;
        let socket = hyper::upgrade::on(&mut response)
            .await
            .map_err(|_| Error::unavailable("sandbox tunnel disconnected"))?;
        return bridge(upstream, TokioIo::new(socket), None, lifetime);
    }
    if tunnel && response.status().is_success() {
        return Err(Error::unavailable("sandbox relay did not upgrade"));
    }
    // Keep the connection alive exactly as long as its consumer, including
    // while the consumer isn't ready to read the next chunk.
    Ok(http::relay(response).map(|body| {
        Body::from_stream(body.into_data_stream().map(move |chunk| {
            let _guard = &driver;
            chunk
        }))
    }))
}

fn tcp_upgrade(headers: &HeaderMap) -> bool {
    headers
        .get(header::UPGRADE)
        .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"tcp"))
        && headers.get_all(header::CONNECTION).iter().any(|v| {
            v.as_bytes()
                .split(|b| *b == b',')
                .any(|part| part.trim_ascii().eq_ignore_ascii_case(b"upgrade"))
        })
}

pub(super) fn upgrade(req: &mut Request<Body>) -> Result<hyper::upgrade::OnUpgrade> {
    if req.method() != Method::GET
        || !tcp_upgrade(req.headers())
        || req.headers().contains_key(header::TRANSFER_ENCODING)
        || req
            .headers()
            .get(header::CONTENT_LENGTH)
            .is_some_and(|v| v != "0")
    {
        return Err(Error::invalid(
            "send GET with Connection: Upgrade and Upgrade: tcp and no body",
        ));
    }
    Ok(hyper::upgrade::on(req))
}

pub(super) fn bridge(
    upstream: hyper::upgrade::OnUpgrade,
    mut downstream: impl AsyncRead + AsyncWrite + Unpin + Send + 'static,
    session: Option<Session>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let response = Response::builder()
        .status(StatusCode::SWITCHING_PROTOCOLS)
        .header(header::CONNECTION, "Upgrade")
        .header(header::UPGRADE, "tcp")
        .body(Body::empty())
        .map_err(Error::internal)?;
    tokio::spawn(async move {
        let _session = session;
        let copy = async move {
            if let Ok(Ok(socket)) = timeout(Duration::from_secs(10), upstream).await {
                let mut client = TokioIo::new(socket);
                let _ = copy_bidirectional(&mut client, &mut downstream).await;
            }
        };
        tokio::select! { _ = lifetime.ended() => {}, _ = copy => {} }
    });
    Ok(response)
}
