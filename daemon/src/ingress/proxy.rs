//! (1.2.6) One request: where it goes, what is changed on the way, and what the visitor gets when
//! there is nobody to answer.

use super::Ingress;
use super::body::{Answered, Kind, PodsBody, Sent};
use super::conn::Conn;
use super::control::Woken;
use super::head::{self, Link, Refused};
use super::pool::{self, NoConnection, Pod};
use super::protocol::WhenEmpty;
use super::table::{self, Domain, Open, Way};
use super::{Stage, clock};
use crate::types::WakeResult;
use bytes::Bytes;
use hyper::body::{Body, Incoming};
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use hyper::upgrade::Upgraded;
use hyper::{Method, Request, Response, StatusCode, Uri, Version};
use hyper_util::rt::TokioIo;
use std::io;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncWriteExt, ReadHalf, WriteHalf};
use tokio::time::Instant;

pub type Answer = Response<Answered>;
/// Without the counts, which every answer gets at the end.
type Plain = Response<Kind>;

/// How long a request waits for the pod it woke.
const WAKE: Duration = Duration::from_secs(30);
/// How long one waits for a pod that no request can wake: a pod is announced as ready a moment
/// before every ingress machine knows it.
const READY: Duration = Duration::from_millis(500);
/// After one side of an upgraded connection has ended, for what the other still has to say.
const LAST_WORDS: Duration = Duration::from_secs(60);

static FORWARDED_FOR: HeaderName = HeaderName::from_static("x-forwarded-for");
static FORWARDED_PROTO: HeaderName = HeaderName::from_static("x-forwarded-proto");
static FORWARDED_HOST: HeaderName = HeaderName::from_static("x-forwarded-host");

/// What is the same for every request of a connection.
pub struct Visitor {
    pub ingress: Arc<Ingress>,
    pub conn: Arc<Conn>,
    /// Its address, for `X-Forwarded-For`.
    pub address: HeaderValue,
    pub https: bool,
    /// The strict reader of an HTTP/1 connection.
    pub link: Option<Arc<Link>>,
}

fn plain(status: StatusCode, text: impl Into<Bytes>) -> Plain {
    let text = text.into();
    let says = !text.is_empty();
    let mut answer = Response::new(Kind::Text(says.then_some(text)));
    *answer.status_mut() = status;
    if says {
        let kind = HeaderValue::from_static("text/plain; charset=utf-8");
        answer.headers_mut().insert(header::CONTENT_TYPE, kind);
    }
    answer
}

fn status(status: StatusCode) -> Plain {
    plain(status, Bytes::new())
}

fn refused(Refused(status, text): Refused) -> Plain {
    let status = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_REQUEST);
    plain(status, text)
}

fn unavailable(text: &'static str) -> Plain {
    let mut answer = plain(StatusCode::SERVICE_UNAVAILABLE, text);
    let after = HeaderValue::from_static("5");
    answer.headers_mut().insert(header::RETRY_AFTER, after);
    answer
}

/// Answers one request.
pub async fn answer(visitor: Arc<Visitor>, request: Request<Incoming>) -> Answer {
    let busy = visitor.conn.busy();
    let head = visitor.link.as_ref().map(|l| l.next()).unwrap_or_default();
    let mut open = None;
    let mut answer = match head.refuse {
        Some(why) => {
            let mut answer = refused(why);
            close(answer.headers_mut());
            answer
        }
        None => {
            let answer = routed(&visitor, request, head.upgrade, &mut open).await;
            if head.upgrade
                && answer.status() != StatusCode::SWITCHING_PROTOCOLS
                && let Some(link) = &visitor.link
            {
                link.decide(false, &visitor.conn);
            }
            answer
        }
    };
    if visitor.https && !answer.headers().contains_key(header::ALT_SVC) {
        // The ingress before this one offered HTTP/3, and browsers remember that for 30 days.
        let clear = HeaderValue::from_static("clear");
        answer.headers_mut().insert(header::ALT_SVC, clear);
    }
    if visitor.link.is_some()
        && answer.status() != StatusCode::SWITCHING_PROTOCOLS
        && (visitor.ingress.life.stage() > Stage::Serving || visitor.conn.closing())
    {
        close(answer.headers_mut());
    }
    answer.map(|kind| Answered::new(kind, open, busy))
}

fn close(headers: &mut HeaderMap) {
    headers.insert(header::CONNECTION, HeaderValue::from_static("close"));
}

/// What a `Host` or the target names, as the visitor wrote it. The strict reader has looked at the
/// `Host` of HTTP/1 already.
fn host(request: &Request<Incoming>) -> Result<HeaderValue, Plain> {
    let host = match request.uri().authority() {
        Some(authority) => HeaderValue::from_str(authority.as_str()).ok(),
        None => request.headers().get(header::HOST).cloned(),
    };
    match host {
        Some(host) if head::is_host(host.as_bytes()) => Ok(host),
        // Only HTTP/1.0 may leave it out.
        None if request.version() == Version::HTTP_10 => Err(status(StatusCode::NOT_FOUND)),
        _ => Err(refused(head::BAD_HOST)),
    }
}

async fn routed(
    visitor: &Arc<Visitor>,
    request: Request<Incoming>,
    upgrade: bool,
    open: &mut Option<Open>,
) -> Plain {
    if request.method() == Method::CONNECT {
        return status(StatusCode::METHOD_NOT_ALLOWED);
    }
    if request.headers().len() > head::MAX_HEADERS {
        return refused(head::HEADERS);
    }
    if request.method() == Method::OPTIONS && request.uri().path() == "*" {
        return status(StatusCode::OK);
    }
    let sent_host = match host(&request) {
        Ok(host) => host,
        Err(answer) => return answer,
    };
    let Ok(name) = sent_host.to_str() else {
        return status(StatusCode::BAD_REQUEST);
    };
    let Some(domain) = table::domain(name) else {
        return status(StatusCode::NOT_FOUND);
    };
    if !visitor.https
        && domain.automatic
        && let Some(answer) = authority(&request)
    {
        return answer;
    }
    *open = Some(Open::new(&domain.count));
    let way = domain.way(visitor.https, request.uri().path());
    if let Way::Nowhere = way {
        if visitor.https || !domain.only_https() {
            return status(StatusCode::NOT_FOUND);
        }
        let target = request.uri().path_and_query().map_or("/", |t| t.as_str());
        let name = table::without_port(name);
        let to = HeaderValue::from_str(&format!("https://{name}{target}"));
        let mut answer = status(StatusCode::PERMANENT_REDIRECT);
        if let Ok(to) = to {
            answer.headers_mut().insert(header::LOCATION, to);
        }
        return answer;
    }
    let trip = Trip {
        visitor,
        name: name.to_string(),
        path: request.uri().path().to_string(),
        domain,
    };
    let request = prepare(visitor, request, &sent_host, upgrade);
    trip.send(request, way, open).await
}

/// The certificate authority's check on port 80 (RFC 8555, section 8.3).
fn authority(request: &Request<Incoming>) -> Option<Plain> {
    let token = request
        .uri()
        .path()
        .strip_prefix("/.well-known/acme-challenge/")?;
    let good = (1..=128).contains(&token.len())
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'));
    if !good || !matches!(*request.method(), Method::GET | Method::HEAD) {
        return None;
    }
    let fingerprint = table::fingerprint()?;
    Some(plain(StatusCode::OK, format!("{token}.{fingerprint}")))
}

/// Takes away what belongs to one connection only (RFC 9110, section 7.6.1).
fn strip(headers: &mut HeaderMap) {
    if headers.contains_key(header::CONNECTION) {
        let named: Vec<HeaderName> = headers
            .get_all(header::CONNECTION)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .flat_map(|v| v.split(','))
            .filter_map(|name| name.trim().parse().ok())
            .collect();
        for name in named {
            headers.remove(name);
        }
        headers.remove(header::CONNECTION);
    }
    static OTHERS: [HeaderName; 6] = [
        HeaderName::from_static("keep-alive"),
        HeaderName::from_static("proxy-connection"),
        header::PROXY_AUTHENTICATE,
        header::PROXY_AUTHORIZATION,
        header::UPGRADE,
        header::TRANSFER_ENCODING,
    ];
    for name in &OTHERS {
        headers.remove(name);
    }
}

/// The request as a pod gets it.
fn prepare(
    visitor: &Visitor,
    mut request: Request<Incoming>,
    host: &HeaderValue,
    upgrade: bool,
) -> Request<Incoming> {
    let two = request.version() == Version::HTTP_2;
    let whole = request.body().is_end_stream();
    // Methods that usually have a body.
    let full = matches!(
        *request.method(),
        Method::POST | Method::PUT | Method::PATCH
    );
    let headers = request.headers_mut();
    let protocol = upgrade
        .then(|| headers.get(header::UPGRADE).cloned())
        .flatten();
    let trailers = headers.get_all(header::TE).iter().any(|v| {
        let mut parts = v.as_bytes().split(|b| *b == b',');
        parts.any(|p| p.trim_ascii().eq_ignore_ascii_case(b"trailers"))
    });
    strip(headers);
    headers.remove(header::TE);
    if trailers {
        headers.insert(header::TE, HeaderValue::from_static("trailers"));
    }
    if let Some(protocol) = protocol {
        headers.insert(header::UPGRADE, protocol);
        headers.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
    }
    headers.insert(&FORWARDED_FOR, visitor.address.clone());
    let proto = if visitor.https { "https" } else { "http" };
    headers.insert(&FORWARDED_PROTO, HeaderValue::from_static(proto));
    headers.insert(&FORWARDED_HOST, host.clone());
    headers.insert(header::HOST, host.clone());
    if two {
        one_cookie(headers);
    }
    if whole {
        headers.remove(header::TRAILER);
    }
    if !headers.contains_key(header::CONTENT_LENGTH) {
        if !whole {
            // Said here, because `hyper` drops the body of a `GET` in silence without it.
            let chunked = HeaderValue::from_static("chunked");
            headers.insert(header::TRANSFER_ENCODING, chunked);
        } else if full {
            // Many servers want to hear it (RFC 9110, section 8.6).
            headers.insert(header::CONTENT_LENGTH, HeaderValue::from_static("0"));
        }
    }
    *request.version_mut() = Version::HTTP_11;
    if request.uri().authority().is_some() {
        let target = request.uri().path_and_query().cloned();
        *request.uri_mut() = target.map_or_else(|| Uri::from_static("/"), Uri::from);
    }
    request
}

/// HTTP/2 sends each cookie as a header of its own, which HTTP/1.1 doesn't allow (RFC 9113,
/// section 8.2.3).
fn one_cookie(headers: &mut HeaderMap) {
    let mut cookies = headers.get_all(header::COOKIE).iter();
    if let (Some(_), Some(_)) = (cookies.next(), cookies.next()) {
        let all: Vec<_> = headers
            .get_all(header::COOKIE)
            .iter()
            .map(HeaderValue::as_bytes)
            .collect();
        if let Ok(one) = HeaderValue::from_bytes(&all.join(&b"; "[..])) {
            headers.insert(header::COOKIE, one);
        }
    }
}

/// A request on its way to a pod.
struct Trip<'a> {
    visitor: &'a Arc<Visitor>,
    name: String,
    path: String,
    domain: Arc<Domain>,
}

impl Trip<'_> {
    async fn send(
        mut self,
        mut request: Request<Incoming>,
        mut way: Way,
        open: &mut Option<Open>,
    ) -> Plain {
        let https = self.visitor.https;
        let upgrades = request
            .headers()
            .contains_key(header::UPGRADE)
            .then(|| hyper::upgrade::on(&mut request));
        // Even if a pod has seen it, a `GET` can be sent again.
        let again = request.method() == Method::GET && request.body().is_end_stream();
        let (parts, body) = request.into_parts();
        let (parts, mut request) = if again {
            (Some(parts), None)
        } else {
            let request = Request::from_parts(parts, Sent::Visitors(body));
            (None, Some(request))
        };
        let copy = || {
            let parts = parts.as_ref()?.clone();
            Some(Request::from_parts(parts, Sent::Nothing))
        };
        let mut tried = 0;
        loop {
            let (pod, tries) = match way {
                Way::Pod { pod, tries } => (pod, tries),
                Way::Empty(when, app) => match self.wait(when, app).await {
                    Ok(next) => {
                        way = next;
                        continue;
                    }
                    Err(answer) => return answer,
                },
                Way::Nowhere => return status(StatusCode::NOT_FOUND),
            };
            let connection = if upgrades.is_some() {
                pod.connect(true).await
            } else {
                pod.connection().await
            };
            match connection {
                Ok(mut connection) => {
                    let kept = connection.kept;
                    let Some(this) = request.take().or_else(copy) else {
                        return status(StatusCode::BAD_GATEWAY);
                    };
                    let why = match connection.send.try_send_request(this).await {
                        Ok(answer) => {
                            return self.answered(answer, connection, pod, upgrades, open);
                        }
                        Err(mut e) => {
                            let unseen = e.take_message();
                            let e = e.into_error();
                            if e.is_user() && !again {
                                return self.visitors_fault();
                            }
                            let seen = unseen.is_none();
                            request = unseen;
                            // It had closed this one before the request came. That is no failure.
                            if kept && !seen {
                                way = self.way();
                                continue;
                            }
                            if seen && !again {
                                if !kept {
                                    pod.has_failed(&e.to_string());
                                }
                                return status(StatusCode::BAD_GATEWAY);
                            }
                            (!kept).then_some(e)
                        }
                    };
                    if let Some(why) = why {
                        pod.has_failed(&why.to_string());
                    }
                }
                Err(NoConnection::Pod(why)) => pod.has_failed(&why),
                Err(NoConnection::Machine(e)) => {
                    self.visitor.ingress.short_of(&e);
                    return unavailable("no ready upstream");
                }
            }
            tried += 1;
            if tried >= tries {
                return status(StatusCode::BAD_GATEWAY);
            }
            // The table may know by now that the pod is gone.
            if let Some(domain) = table::domain(&self.name) {
                self.domain = domain;
            }
            way = self.domain.way(https, &self.path);
        }
    }

    fn way(&self) -> Way {
        self.domain.way(self.visitor.https, &self.path)
    }

    /// The visitor broke off, or broke the rules in the middle of the body.
    fn visitors_fault(&self) -> Plain {
        let mut answer = status(StatusCode::BAD_REQUEST);
        if self.visitor.link.is_some() {
            close(answer.headers_mut());
        }
        answer
    }

    /// Waits for a pod.
    async fn wait(&mut self, when: WhenEmpty, app: Arc<str>) -> Result<Way, Plain> {
        let began = Instant::now();
        let ingress = &self.visitor.ingress;
        let (mut end, mut late) = match when {
            WhenEmpty::Stopped => return Err(unavailable("app is stopped")),
            WhenEmpty::Wait => (began + READY, "no ready upstream"),
            WhenEmpty::Ask => (began + WAKE, "app is starting"),
        };
        let mut tables = ingress.tables.number();
        let mut asks = std::pin::pin!(ingress.daemons.wake(&app));
        let mut asking = when == WhenEmpty::Ask;
        loop {
            tables.borrow_and_update();
            if let Some(domain) = table::domain(&self.name) {
                self.domain = domain;
            }
            match self.way() {
                Way::Empty(WhenEmpty::Stopped, _) => return Err(unavailable("app is stopped")),
                Way::Empty(..) => {}
                way => return Ok(way),
            }
            tokio::select! {
                _ = tables.changed() => {}
                _ = tokio::time::sleep_until(end) => return Err(unavailable(late)),
                woken = &mut asks, if asking => {
                    asking = false;
                    match woken {
                        Woken::Asked(Some(WakeResult::Stopped | WakeResult::Expired)) => {
                            return Err(unavailable("app is stopped"));
                        }
                        Woken::Asked(Some(WakeResult::OverQuota)) => {
                            return Err(unavailable("app is at its quota"));
                        }
                        Woken::Asked(Some(WakeResult::NotWakeable)) => {
                            (end, late) = (began + READY, "no ready upstream");
                        }
                        Woken::NoDaemon => return Err(unavailable("no ready upstream")),
                        Woken::Asked(Some(WakeResult::Started | WakeResult::Running) | None) => {}
                    }
                }
            }
        }
    }

    fn answered(
        &self,
        mut answer: Response<Incoming>,
        mut connection: pool::Connection,
        pod: Arc<Pod>,
        upgrades: Option<hyper::upgrade::OnUpgrade>,
        open: &mut Option<Open>,
    ) -> Plain {
        if answer.status() == StatusCode::SWITCHING_PROTOCOLS {
            return match upgrades {
                Some(visitors) => self.upgraded(answer, visitors, open.take()),
                // Nobody asked for it.
                None => status(StatusCode::BAD_GATEWAY),
            };
        }
        connection.patience = pool::patience(answer.headers().get("keep-alive"));
        if answer.headers().contains_key(header::TRANSFER_ENCODING) {
            // The chunks say how long it is, whatever else the pod says.
            answer.headers_mut().remove(header::CONTENT_LENGTH);
        }
        strip(answer.headers_mut());
        *answer.version_mut() = Version::HTTP_11;
        answer.map(|body| Kind::Pods(PodsBody::new(body, connection, pod)))
    }

    /// Both sides speak another protocol from here on, a WebSocket for example.
    fn upgraded(
        &self,
        mut answer: Response<Incoming>,
        visitors: hyper::upgrade::OnUpgrade,
        open: Option<Open>,
    ) -> Plain {
        let protocol = answer.headers().get(header::UPGRADE).cloned();
        let pods = hyper::upgrade::on(&mut answer);
        strip(answer.headers_mut());
        *answer.version_mut() = Version::HTTP_11;
        let headers = answer.headers_mut();
        headers.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
        if let Some(protocol) = protocol {
            headers.insert(header::UPGRADE, protocol);
        }
        if let Some(link) = &self.visitor.link {
            link.decide(true, &self.visitor.conn);
        }
        let visitor = self.visitor.clone();
        let busy = visitor.conn.busy();
        tokio::spawn(async move {
            // Both count until the end: the app is in use, and so is the connection.
            let _held = (open, busy);
            let (Ok(visitors), Ok(pods)) = tokio::join!(visitors, pods) else {
                return;
            };
            tokio::select! {
                _ = both_ways(TokioIo::new(visitors), TokioIo::new(pods)) => {}
                _ = visitor.ingress.life.reached(Stage::Ending) => {}
            }
        });
        answer.map(|_| Kind::Text(None))
    }
}

/// Until one side ends, and then for as long as the other still has something to say.
async fn both_ways(a: TokioIo<Upgraded>, b: TokioIo<Upgraded>) {
    async fn one(
        mut from: ReadHalf<TokioIo<Upgraded>>,
        mut to: WriteHalf<TokioIo<Upgraded>>,
    ) -> io::Result<()> {
        tokio::io::copy(&mut from, &mut to).await?;
        to.shutdown().await
    }
    let (from_a, to_a) = tokio::io::split(a);
    let (from_b, to_b) = tokio::io::split(b);
    let mut there = std::pin::pin!(one(from_a, to_b));
    let mut back = std::pin::pin!(one(from_b, to_a));
    let (ended, other) = tokio::select! {
        ended = &mut there => (ended, back),
        ended = &mut back => (ended, there),
    };
    if ended.is_ok() {
        let _ = tokio::time::timeout(LAST_WORDS, other).await;
    }
}

impl Ingress {
    /// This machine has no descriptor, port or memory for one more connection.
    fn short_of(&self, e: &io::Error) {
        let now = clock::now();
        let before = self.short.swap(now, std::sync::atomic::Ordering::Relaxed);
        if now.saturating_sub(before) > 10_000 {
            tracing::error!(error = %e, "no connection to a pod: this machine is short of something");
        }
        self.conns.close_idle(16);
        self.tidy.notify_one();
    }
}
