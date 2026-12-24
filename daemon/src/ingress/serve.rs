//! (1.2.6) Accepts visitors and speaks HTTP/1.1 or HTTP/2 with each.

use super::conn::Conn;
use super::head::{IDLE_TIME, Reader};
use super::protocol::Port;
use super::proxy::{self, Visitor};
use super::{Ingress, Stage, clock, head, tls};
use hyper::header::HeaderValue;
use hyper::service::service_fn;
use hyper_util::rt::{TokioExecutor, TokioIo, TokioTimer};
use std::convert::Infallible;
use std::io;
use std::net::IpAddr;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::{TcpListener, TcpStream, UnixListener, UnixStream};
use tokio_rustls::LazyConfigAcceptor;
use tokio_rustls::server::TlsStream;

/// For a TLS handshake.
const HANDSHAKE: Duration = Duration::from_secs(60);
/// Asks a silent HTTP/2 visitor whether it is still there.
const PING: Duration = Duration::from_secs(60);
const PONG: Duration = Duration::from_secs(20);
/// Requests at once on one HTTP/2 connection, as the ingress before this one.
const STREAMS: u32 = 250;
const HEADERS: u32 = 1 << 20;
/// For who speaks HTTP in clear to the port for HTTPS.
const NO_TLS: &[u8] = b"HTTP/1.0 400 Bad Request\r\n\r\n\
    Client sent an HTTP request to an HTTPS server.\n";

/// Where visitors come in.
pub enum Door {
    Port(Port, TcpListener),
    /// As port 443, for a check before the process has the port.
    Check(UnixListener),
}

/// Lets visitors in once there is a table, until the process finishes. A connection that comes
/// before waits in the socket: a `404` for a domain that exists would be wrong.
pub fn open(ingress: &Arc<Ingress>, configs: Arc<tls::Configs>, door: Door) {
    ingress.life.accepting.send_modify(|loops| *loops += 1);
    let ingress = ingress.clone();
    tokio::spawn(async move {
        let mut tables = ingress.tables.number();
        tokio::select! {
            _ = async {
                let _ = tables.wait_for(Option::is_some).await;
                loop {
                    ingress.conns.room().await;
                    // Nothing is awaited between here and the start of its task: whoever was
                    // accepted is answered.
                    let (stream, address) = match door.accept().await {
                        Ok(accepted) => accepted,
                        Err(e) => {
                            // The visitor went away again, or there is no descriptor left.
                            tracing::debug!(error = %e, "cannot accept");
                            tokio::time::sleep(Duration::from_millis(50)).await;
                            continue;
                        }
                    };
                    let conn = ingress.conns.enter();
                    let https = !matches!(door, Door::Port(Port::Http, _));
                    let configs = configs.clone();
                    tokio::spawn(visit(ingress.clone(), configs, stream, address, https, conn));
                }
            } => {}
            _ = ingress.life.reached(Stage::Finishing) => {}
        }
        drop(door);
        ingress.life.accepting.send_modify(|loops| *loops -= 1);
    });
}

impl Door {
    async fn accept(&self) -> io::Result<(Socket, IpAddr)> {
        match self {
            Door::Port(_, listener) => {
                let (stream, address) = listener.accept().await?;
                Ok((Socket::Tcp(stream), address.ip().to_canonical()))
            }
            Door::Check(listener) => {
                let (stream, _) = listener.accept().await?;
                Ok((Socket::Unix(stream), [127, 0, 0, 1].into()))
            }
        }
    }
}

async fn visit(
    ingress: Arc<Ingress>,
    configs: Arc<tls::Configs>,
    socket: Socket,
    address: IpAddr,
    https: bool,
    conn: Arc<Conn>,
) {
    let address = match HeaderValue::from_str(&address.to_string()) {
        Ok(address) => address,
        Err(_) => return,
    };
    let mut visitor = Visitor {
        ingress,
        conn,
        address,
        https,
        link: None,
    };
    if !https {
        return http1(Stream::Clear(socket), visitor).await;
    }
    let Ok(Some(stream)) = tokio::time::timeout(HANDSHAKE, handshake(configs, socket)).await else {
        return;
    };
    let two = stream.get_ref().1.alpn_protocol() == Some(tls::HTTP2);
    let stream = Stream::Sealed(Box::new(stream));
    if two {
        visitor.link = None;
        http2(stream, visitor).await;
    } else {
        http1(stream, visitor).await;
    }
}

/// `None` when it failed, or when it was the authority's check, which ends with it.
async fn handshake(configs: Arc<tls::Configs>, mut socket: Socket) -> Option<TlsStream<Socket>> {
    // A handshake begins with 22, and a method with a letter.
    let mut first = [0];
    if let Socket::Tcp(stream) = &socket
        && stream.peek(&mut first).await.ok()? == 1
        && first[0].is_ascii_uppercase()
    {
        // What is unread at the end would make the kernel reset the connection.
        let _ = socket.read(&mut [0; 4096]).await;
        let _ = socket.write_all(NO_TLS).await;
        let _ = socket.shutdown().await;
        return None;
    }
    let start = LazyConfigAcceptor::new(rustls::server::Acceptor::default(), socket)
        .await
        .ok()?;
    let check = start
        .client_hello()
        .alpn()
        .is_some_and(|mut offers| offers.any(|p| p == tls::ACME_TLS));
    if !check {
        return start.into_stream(configs.http.clone()).await.ok();
    }
    if let Ok(mut stream) = start.into_stream(configs.check.clone()).await {
        let _ = stream.shutdown().await;
    }
    None
}

async fn http1(stream: Stream, mut visitor: Visitor) {
    let (reader, link) = Reader::new(stream, visitor.conn.clone());
    visitor.link = Some(link);
    let visitor = Arc::new(visitor);
    let service = service_fn(move |request| {
        let visitor = visitor.clone();
        async move { Ok::<_, Infallible>(proxy::answer(visitor, request).await) }
    });
    // An error is the visitor's, and there is nobody left to tell.
    let _ = hyper::server::conn::http1::Builder::new()
        .title_case_headers(true)
        .max_headers(head::MAX_HEADERS)
        .max_buf_size(1100 << 10)
        .serve_connection(TokioIo::new(reader), service)
        .with_upgrades()
        .await;
}

async fn http2(stream: Stream, visitor: Visitor) {
    let visitor = Arc::new(visitor);
    let service = {
        let visitor = visitor.clone();
        service_fn(move |request| {
            let visitor = visitor.clone();
            async move { Ok::<_, Infallible>(proxy::answer(visitor, request).await) }
        })
    };
    let mut http = hyper::server::conn::http2::Builder::new(TokioExecutor::new());
    http.timer(TokioTimer::new())
        .max_concurrent_streams(STREAMS)
        .max_header_list_size(HEADERS)
        .keep_alive_interval(PING)
        .keep_alive_timeout(PONG);
    let mut http = std::pin::pin!(http.serve_connection(TokioIo::new(stream), service));
    let conn = &visitor.conn;
    let idle = async {
        loop {
            let left = match conn.idle() {
                None => IDLE_TIME,
                Some(since) => {
                    let idle = Duration::from_millis(clock::now().saturating_sub(since));
                    match IDLE_TIME.checked_sub(idle) {
                        Some(left) if !left.is_zero() => left,
                        _ => return,
                    }
                }
            };
            tokio::time::sleep(left).await;
        }
    };
    tokio::select! {
        _ = http.as_mut() => return,
        _ = visitor.ingress.life.reached(Stage::Finishing) => {}
        _ = conn.closed() => {}
        _ = idle => {}
    }
    // Two `GOAWAY`s with a `PING` between them: what the visitor has sent by then is answered.
    http.as_mut().graceful_shutdown();
    let _ = http.await;
}

// ───────────────────────────── streams ─────────────────────────────

pub enum Socket {
    Tcp(TcpStream),
    Unix(UnixStream),
}

/// One type for all, so that HTTP is compiled once.
enum Stream {
    Clear(Socket),
    Sealed(Box<TlsStream<Socket>>),
}

macro_rules! both {
    ($self:ident, $a:path, $b:path, $stream:ident => $call:expr) => {
        match $self.get_mut() {
            $a($stream) => {
                let $stream = Pin::new($stream);
                $call
            }
            $b($stream) => {
                let $stream = Pin::new($stream);
                $call
            }
        }
    };
}

macro_rules! stream {
    ($name:ident, $a:path, $b:path) => {
        impl AsyncRead for $name {
            fn poll_read(
                self: Pin<&mut Self>,
                cx: &mut Context<'_>,
                out: &mut ReadBuf<'_>,
            ) -> Poll<io::Result<()>> {
                both!(self, $a, $b, s => s.poll_read(cx, out))
            }
        }

        impl AsyncWrite for $name {
            fn poll_write(
                self: Pin<&mut Self>,
                cx: &mut Context<'_>,
                bytes: &[u8],
            ) -> Poll<io::Result<usize>> {
                both!(self, $a, $b, s => s.poll_write(cx, bytes))
            }

            fn poll_write_vectored(
                self: Pin<&mut Self>,
                cx: &mut Context<'_>,
                bytes: &[io::IoSlice<'_>],
            ) -> Poll<io::Result<usize>> {
                both!(self, $a, $b, s => s.poll_write_vectored(cx, bytes))
            }

            fn is_write_vectored(&self) -> bool {
                match self {
                    $a(s) => s.is_write_vectored(),
                    $b(s) => s.is_write_vectored(),
                }
            }

            fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
                both!(self, $a, $b, s => s.poll_flush(cx))
            }

            fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
                both!(self, $a, $b, s => s.poll_shutdown(cx))
            }
        }
    };
}

stream!(Socket, Socket::Tcp, Socket::Unix);
stream!(Stream, Stream::Clear, Stream::Sealed);
