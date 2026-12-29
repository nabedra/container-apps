//! Parse and re-encode both sides. The worker never follows a redirect,
//! forwards a CONNECT tunnel, or lets a later request inherit a grant.
use super::{CONNECT, Proxy, denied, headers, host_name, unavailable};
use crate::Result;
use axum::body::Body;
use http_body_util::BodyExt;
use hyper::{
    Method, Request, Response, StatusCode, Version, body::Incoming, header, service::service_fn,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use rustls::pki_types::ServerName;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::task::JoinSet;
use tokio::time::timeout;
use tokio_rustls::TlsConnector;

impl Proxy {
    pub(super) async fn http<T>(&self, stream: T, sni: Option<String>) -> Result<()>
    where
        T: AsyncRead + AsyncWrite + Unpin + Send,
    {
        let service = service_fn(|request| self.forward(request, sni.as_deref()));
        hyper::server::conn::http1::Builder::new()
            .timer(TokioTimer::new())
            .header_read_timeout(Duration::from_secs(30))
            .serve_connection(TokioIo::new(stream), service)
            .await
            .map_err(|_| denied())
    }

    async fn forward(
        &self,
        request: Request<Incoming>,
        sni: Option<&str>,
    ) -> Result<Response<Body>> {
        let (mut parts, body) = request.into_parts();
        let port = if sni.is_some() { 443 } else { 80 };
        if parts.method == Method::CONNECT
            || parts.uri.authority().is_some()
            || !parts.uri.path().starts_with('/')
            || parts.headers.contains_key(header::UPGRADE)
            || parts.headers.get_all(header::HOST).iter().count() != 1
        {
            return Err(denied());
        }
        let authority = parts.headers[header::HOST].to_str().map_err(|_| denied())?;
        let raw = match authority.rsplit_once(':') {
            Some((name, p)) if p.parse::<u16>() == Ok(port) => name,
            Some(_) => return Err(denied()),
            None => authority,
        };
        let host = host_name(raw)?;
        if sni.is_some_and(|s| s != host) || !self.web(&host, port) {
            return Err(denied());
        }
        headers::clean(&mut parts.headers)?;
        parts
            .headers
            .insert(header::HOST, host.parse().map_err(|_| denied())?);
        parts.version = Version::HTTP_11;
        parts.extensions.clear();
        let mut filter = headers::Filter::default();
        if sni.is_some() {
            filter.substitute(&mut parts.headers, &host, &self.bindings)?;
        }
        // Keep the body streaming and byte-for-byte unchanged. No request
        // trailers or response trailers bypass the header policy.
        let request = Request::from_parts(parts, Body::from_stream(body.into_data_stream()));
        let tcp = self.resolve(&host, port).await?;
        if sni.is_some() {
            let config = self.upstream.clone().ok_or_else(denied)?;
            let name = ServerName::try_from(host).map_err(|_| denied())?;
            let tls = timeout(CONNECT, TlsConnector::from(config).connect(name, tcp))
                .await
                .map_err(|_| unavailable())?
                .map_err(|_| unavailable())?;
            exchange(tls, request, filter).await
        } else {
            exchange(tcp, request, filter).await
        }
    }
}

async fn exchange<T>(
    stream: T,
    request: Request<Body>,
    filter: headers::Filter,
) -> Result<Response<Body>>
where
    T: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
        .await
        .map_err(|_| unavailable())?;
    // The response body owns the upstream task. Aborting a sandbox's
    // relays must also stop an in-flight upload to the destination.
    let mut tasks = JoinSet::new();
    tasks.spawn(connection);
    let response = sender
        .send_request(request)
        .await
        .map_err(|_| unavailable())?;
    let (mut parts, body) = response.into_parts();
    if parts.status == StatusCode::SWITCHING_PROTOCOLS {
        return Err(denied());
    }
    parts.extensions.clear();
    headers::clean(&mut parts.headers)?;
    filter.response(&mut parts.headers)?;
    let stream = futures_util::stream::try_unfold(
        (tasks, body, filter),
        |(tasks, mut body, mut filter)| async move {
            loop {
                let data = match body.frame().await {
                    Some(Ok(frame)) => match frame.into_data() {
                        Ok(bytes) => filter.push(bytes),
                        Err(_) => continue,
                    },
                    Some(Err(_)) => return Err(unavailable()),
                    None => filter.finish(),
                };
                match data {
                    Some(bytes) if bytes.is_empty() => continue,
                    Some(bytes) => return Ok(Some((bytes, (tasks, body, filter)))),
                    None => return Ok(None),
                }
            }
        },
    );
    Ok(Response::from_parts(parts, Body::from_stream(stream)))
}
