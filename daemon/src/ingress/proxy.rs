//! (1.2.6) One request: where it goes, what is changed on the way, and what the visitor gets when
//! there is nobody to answer.

mod sandbox;
use super::Ingress;
use super::body::{Answered, Kind, PodsBody, Sent};
use super::conn::Conn;
use super::control::Woken;
use super::head::{self, Link, Refused};
use super::pool::{self, NoConnection, Pod};
use super::protocol::WhenEmpty;
use super::steps::{self, Who};
use super::table::{self, Domain, Line, Open, Way};
use super::trial::Broke;
use super::{Stage, clock};
use crate::types::WakeResult;
use bytes::Bytes;
use hyper::body::{Body, Incoming};
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use hyper::upgrade::Upgraded;
use hyper::{Method, Request, Response, StatusCode, Uri, Version};
use hyper_util::rt::TokioIo;
use std::io;
use std::pin::Pin;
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
/// And how long while an update replaces the only pod, because its disk can't take two at once. A
/// good version is ready after a second. A bad one exits three times before the version before
/// starts again, which took up to 11 s.
const SWITCH: Duration = Duration::from_secs(15);
/// After one side of an upgraded connection has ended, for what the other still has to say.
const LAST_WORDS: Duration = Duration::from_secs(60);

/// What is read of a body that nobody wants, so that the connection can go on, and for how long.
const UNWANTED: u64 = 256 << 10;
const UNWANTED_TIME: Duration = Duration::from_secs(5);

static FORWARDED_FOR: HeaderName = HeaderName::from_static("x-forwarded-for");
static FORWARDED_PROTO: HeaderName = HeaderName::from_static("x-forwarded-proto");
static FORWARDED_HOST: HeaderName = HeaderName::from_static("x-forwarded-host");
static OURS: [&HeaderName; 3] = [&FORWARDED_FOR, &FORWARDED_PROTO, &FORWARDED_HOST];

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

/// Whether a pod gave it, and not this process.
fn is_a_pods(answer: &Plain) -> bool {
    matches!(answer.body(), Kind::Pods(_)) || answer.status() == StatusCode::SWITCHING_PROTOCOLS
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
            let expects = request.headers().contains_key(header::EXPECT);
            let (parts, body) = request.into_parts();
            let request = Request::from_parts(parts, ());
            let mut body = Some(body);
            let mut answer = routed(&visitor, request, &mut body, head.upgrade, &mut open).await;
            if visitor.link.is_some()
                && let Some(body) = body
                && !unwanted(body, expects).await
            {
                close(answer.headers_mut());
            }
            if head.upgrade
                && answer.status() != StatusCode::SWITCHING_PROTOCOLS
                && let Some(link) = &visitor.link
            {
                link.decide(false, &visitor.conn);
            }
            answer
        }
    };
    if visitor.link.is_none()
        && let Kind::Text(None) = answer.body()
    {
        // `hyper` says it by itself for HTTP/1 only.
        let none = HeaderValue::from_static("0");
        answer.headers_mut().insert(header::CONTENT_LENGTH, none);
    }
    if visitor.link.is_some()
        && answer.status() != StatusCode::SWITCHING_PROTOCOLS
        && (visitor.ingress.life.stage() > Stage::Serving || visitor.conn.closing())
    {
        close(answer.headers_mut());
    }
    answer.map(|kind| Answered::new(kind, open, busy))
}

/// Reads a body that no pod gets. False if the connection has to end: with the rest of it on the
/// way, the next request can't be found. The visitor has to hear that in the answer, or its next
/// request is lost.
async fn unwanted(mut body: Incoming, expects: bool) -> bool {
    if body.is_end_stream() {
        return true;
    }
    // Who waits for a `100` before the body would have to send all of it.
    if expects || body.size_hint().lower() > UNWANTED {
        return false;
    }
    let read = async {
        let mut read = 0;
        while let Some(frame) = std::future::poll_fn(|cx| Pin::new(&mut body).poll_frame(cx)).await
        {
            read += frame.ok()?.data_ref().map_or(0, Bytes::len) as u64;
            if read > UNWANTED {
                return None;
            }
        }
        Some(())
    };
    matches!(
        tokio::time::timeout(UNWANTED_TIME, read).await,
        Ok(Some(()))
    )
}

fn close(headers: &mut HeaderMap) {
    headers.insert(header::CONNECTION, HeaderValue::from_static("close"));
}

/// What a `Host` or the target names, as the visitor wrote it. The strict reader has looked at the
/// `Host` of HTTP/1 already.
fn host(request: &Request<()>) -> Result<HeaderValue, Box<Plain>> {
    let host = match request.uri().authority() {
        Some(authority) => HeaderValue::from_str(authority.as_str()).ok(),
        None => request.headers().get(header::HOST).cloned(),
    };
    match host {
        Some(host) if head::is_host(host.as_bytes()) => Ok(host),
        Some(host) if host.is_empty() => Err(Box::new(status(StatusCode::BAD_REQUEST))),
        // The strict reader lets only HTTP/1.0 leave it out.
        None => Err(Box::new(status(StatusCode::NOT_FOUND))),
        _ => Err(Box::new(refused(head::BAD_HOST))),
    }
}

async fn routed(
    visitor: &Arc<Visitor>,
    mut request: Request<()>,
    body: &mut Option<Incoming>,
    upgrade: bool,
    open: &mut Option<Open>,
) -> Plain {
    if request.method() == Method::CONNECT || request.method().as_str().len() > 32 {
        return status(StatusCode::METHOD_NOT_ALLOWED);
    }
    if request.headers().len() > head::MAX_HEADERS {
        return refused(head::HEADERS);
    }
    if request.method() == Method::OPTIONS && request.uri().path() == "*" {
        return status(StatusCode::OK);
    }
    // The strict reader has seen to it for HTTP/1.
    if (request.headers().get_all(header::HOST).iter().nth(1)).is_some() {
        return refused(head::BAD);
    }
    let sent_host = match host(&request) {
        Ok(host) => host,
        Err(answer) => return *answer,
    };
    let Ok(name) = sent_host.to_str() else {
        return status(StatusCode::BAD_REQUEST);
    };
    let Some(domain) = table::domain(name) else {
        return sandbox::route(visitor, request, body, sent_host, upgrade, open).await;
    };
    if !visitor.https
        && domain.automatic
        && let Some(answer) = authority(&request)
    {
        return answer;
    }
    let whole = body.as_ref().is_none_or(Body::is_end_stream);
    let again = whole && matches!(*request.method(), Method::GET | Method::HEAD);
    let (guard, way, who) = domain.begin(visitor.https, &request, again);
    *open = Some(guard);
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
    if let Way::Link(pass) = way {
        return opened(request.uri(), pass);
    }
    if let Some(Who::Preview(_)) = who {
        steps::hide_token(request.headers_mut());
    }
    let number = who.as_ref().and_then(|who| who.number(visitor.https));
    let trip = Trip {
        visitor,
        name: name.to_string(),
        path: request.uri().path().to_string(),
        domain,
        who,
        again,
    };
    let request = prepare(visitor, request, whole, &sent_host, upgrade);
    let mut answer = trip.send(request, body, way, open).await;
    if let Some(number) = number
        && is_a_pods(&answer)
        && !steps::is_shared(answer.headers())
    {
        // Beside those that the app sets.
        answer.headers_mut().append(header::SET_COOKIE, number);
    }
    answer
}

/// Sends who opens the link of a rollout to the same address without the token. No cache keeps
/// this, and the next page doesn't hear where its visitor comes from.
fn opened(uri: &Uri, pass: Option<HeaderValue>) -> Plain {
    redirect(steps::without_token(uri), pass)
}

fn redirect(location: String, pass: Option<HeaderValue>) -> Plain {
    let mut answer = status(StatusCode::SEE_OTHER);
    let headers = answer.headers_mut();
    if let Ok(to) = HeaderValue::from_str(&location) {
        headers.insert(header::LOCATION, to);
    }
    if let Some(pass) = pass {
        headers.insert(header::SET_COOKIE, pass);
    }
    let no_store = HeaderValue::from_static("no-store");
    headers.insert(header::CACHE_CONTROL, no_store);
    let nowhere = HeaderValue::from_static("no-referrer");
    headers.insert(header::REFERRER_POLICY, nowhere);
    answer
}

/// The certificate authority's check on port 80 (RFC 8555, section 8.3).
fn authority(request: &Request<()>) -> Option<Plain> {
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
            // It belongs to the message, whoever says otherwise.
            if name != header::CONTENT_LENGTH {
                headers.remove(name);
            }
        }
        headers.remove(header::CONNECTION);
    }
    static OTHERS: [HeaderName; 7] = [
        HeaderName::from_static("keep-alive"),
        HeaderName::from_static("proxy-connection"),
        header::PROXY_AUTHENTICATE,
        header::PROXY_AUTHORIZATION,
        header::TE,
        header::UPGRADE,
        header::TRANSFER_ENCODING,
    ];
    for name in &OTHERS {
        headers.remove(name);
    }
}

/// Takes away what a visitor says in our name. Many servers read `_` and `-` as the same.
fn forget(headers: &mut HeaderMap, names: &[&HeaderName]) {
    let same = |ours: &str, theirs: &str| {
        ours.len() == theirs.len()
            && (ours.bytes().zip(theirs.bytes())).all(|(a, b)| a == b || (a == b'-' && b == b'_'))
    };
    let forged: Vec<HeaderName> = headers
        .keys()
        .filter(|name| names.iter().any(|ours| same(ours.as_str(), name.as_str())))
        .cloned()
        .collect();
    for name in forged {
        headers.remove(name);
    }
}

/// Trailers a pod may get: a server that adds them to the headers would believe these.
pub fn honest(trailers: &mut HeaderMap) {
    forget(trailers, &OURS);
    let ends = [
        &header::HOST,
        &header::CONTENT_LENGTH,
        &header::TRANSFER_ENCODING,
    ];
    forget(trailers, &ends);
}

/// The request as a pod gets it.
fn prepare(
    visitor: &Visitor,
    mut request: Request<()>,
    whole: bool,
    host: &HeaderValue,
    upgrade: bool,
) -> Request<()> {
    let two = request.version() == Version::HTTP_2;
    // Methods that usually have a body.
    let full = matches!(
        *request.method(),
        Method::POST | Method::PUT | Method::PATCH
    );
    let headers = request.headers_mut();
    // HTTP/2 inside would be a way to the pod past all that is looked at here.
    let hidden = |v: &HeaderValue| {
        let mut parts = v.as_bytes().split(|b| *b == b',');
        parts.any(|p| p.trim_ascii().eq_ignore_ascii_case(b"h2c"))
    };
    let protocol = upgrade
        .then(|| headers.get(header::UPGRADE).cloned())
        .flatten();
    let protocol = protocol.filter(|v| !hidden(v));
    headers.remove("http2-settings");
    let trailers = headers.get_all(header::TE).iter().any(|v| {
        let mut parts = v.as_bytes().split(|b| *b == b',');
        parts.any(|p| p.trim_ascii().eq_ignore_ascii_case(b"trailers"))
    });
    strip(headers);
    if trailers {
        headers.insert(header::TE, HeaderValue::from_static("trailers"));
    }
    if let Some(protocol) = protocol {
        headers.insert(header::UPGRADE, protocol);
        headers.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
    }
    forget(headers, &OURS);
    headers.insert(&FORWARDED_FOR, visitor.address.clone());
    let proto = if visitor.https { "https" } else { "http" };
    headers.insert(&FORWARDED_PROTO, HeaderValue::from_static(proto));
    headers.insert(&FORWARDED_HOST, host.clone());
    headers.insert(header::HOST, host.clone());
    if two {
        one_cookie(headers);
        // Nobody waits: the body is on its way.
        headers.remove(header::EXPECT);
    }
    if whole {
        headers.remove(header::TRAILER);
    }
    if let Some(length) = headers.get_mut(header::CONTENT_LENGTH) {
        // Not every pod reads `0003` as three.
        if length.as_bytes().starts_with(b"0")
            && let Some(number) = length.to_str().ok().and_then(|n| n.parse::<u64>().ok())
        {
            *length = number.into();
        }
    } else {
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
    /// (1.2.12) In a rollout with steps.
    who: Option<Who>,
    /// It can be sent again if the pod went away without a word, or if it is a new version that
    /// gives no good answer.
    again: bool,
}

impl Trip<'_> {
    /// `body` stays where it is when no pod got it.
    async fn send(
        mut self,
        mut request: Request<()>,
        body: &mut Option<Incoming>,
        mut way: Way,
        open: &mut Option<Open>,
    ) -> Plain {
        let upgrades = request
            .headers()
            .contains_key(header::UPGRADE)
            .then(|| hyper::upgrade::on(&mut request));
        let again = self.again;
        let mut parts = Some(request.into_parts().0);
        let mut tried = 0;
        // It broke at a new version once: from then on only the version before gets it.
        // Its vote is known before that retry. The reserve may itself
        // take arbitrarily long to reply without extending the trial.
        let mut fallback = false;
        'send: loop {
            let (pod, tries, mut asked) = match way {
                Way::Pod { pod, tries, asked } => (pod, tries, asked),
                Way::Empty(when, app) => match self.wait(when, app).await {
                    Ok(next) => {
                        way = next;
                        continue;
                    }
                    Err(answer) => return answer,
                },
                Way::NoPreview => return unavailable("no ready pod of the new version"),
                Way::Nowhere | Way::Link(_) => return status(StatusCode::NOT_FOUND),
            };
            let connection = if upgrades.is_some() {
                pod.connect(true).await
            } else {
                pod.connection().await
            };
            match connection {
                Ok(mut connection) => {
                    let kept = connection.kept;
                    let these = if again { parts.clone() } else { parts.take() };
                    let Some(these) = these else {
                        return status(StatusCode::BAD_GATEWAY);
                    };
                    let body_of_this = match body.take() {
                        Some(body) if !again => Sent::Visitors(body, connection.gate.clone()),
                        _ => Sent::Nothing,
                    };
                    let whole = body_of_this.is_end_stream().then(clock::now);
                    let this = Request::from_parts(these, body_of_this);
                    let mut sent = std::pin::pin!(connection.send.try_send_request(this));
                    let gate = connection.gate.clone();
                    let sent = loop {
                        tokio::select! {
                            biased;
                            sent = &mut sent => break sent,
                            goes_on = asked.silence(again, || whole.or_else(|| gate.sent())) => {
                                if !goes_on {
                                    asked.broke(Broke::Silent);
                                }
                                if again && let Some(next) = self.retry(true) {
                                    way = next;
                                    fallback = true;
                                    continue 'send;
                                }
                                if !goes_on {
                                    return status(StatusCode::GATEWAY_TIMEOUT);
                                }
                            }
                        }
                    };
                    let why = match sent {
                        Ok(answer) => {
                            if asked.answered(answer.status())
                                && again
                                && let Some(next) = self.retry(true)
                            {
                                way = next;
                                fallback = true;
                                continue;
                            }
                            return self.answered(answer, Some((connection, pod)), upgrades, open);
                        }
                        Err(mut e) => {
                            let unseen = e.take_message().map(Request::into_parts);
                            let e = e.into_error();
                            if e.is_user() && !again {
                                return self.visitors_fault();
                            }
                            let seen = unseen.is_none();
                            if let Some((these, this)) = unseen {
                                parts = Some(these);
                                if let Sent::Visitors(this, _) = this {
                                    *body = Some(this);
                                }
                            }
                            // It had closed this one before the request came. That is no failure.
                            if kept && !seen {
                                let Some(next) = self.retry(fallback) else {
                                    return status(StatusCode::BAD_GATEWAY);
                                };
                                way = next;
                                continue;
                            }
                            asked.broke(Broke::Closed);
                            if asked.is_new()
                                && (again || !seen)
                                && let Some(next) = self.retry(true)
                            {
                                way = next;
                                fallback = true;
                                continue;
                            }
                            if connection.gate.heard() {
                                pod.was_unreadable(&e.to_string());
                                return status(StatusCode::BAD_GATEWAY);
                            }
                            if seen && (!again || fallback) || asked.is_new() {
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
                Err(NoConnection::Pod(why)) => {
                    pod.has_failed(&why);
                    asked.broke(Broke::NoConnection);
                    if asked.is_new() {
                        let Some(next) = self.retry(true) else {
                            return status(StatusCode::BAD_GATEWAY);
                        };
                        way = next;
                        fallback = true;
                        continue;
                    }
                }
                Err(NoConnection::Machine(e)) => {
                    self.visitor.ingress.short_of(&e);
                    self.visitor.ingress.conns.close_idle(16);
                    return unavailable("no ready upstream");
                }
                Err(NoConnection::Ports(e)) => {
                    self.visitor.ingress.short_of(&e);
                    if tried + 1 >= tries {
                        return unavailable("no ready upstream");
                    }
                }
            }
            tried += 1;
            if tried >= tries {
                return status(StatusCode::BAD_GATEWAY);
            }
            let Some(next) = self.retry(fallback) else {
                return status(StatusCode::BAD_GATEWAY);
            };
            way = next;
        }
    }

    fn retry(&mut self, reserve: bool) -> Option<Way> {
        let domain = table::domain(&self.name)?;
        if !self
            .domain
            .permits(&domain, self.visitor.https, &self.path, reserve)
        {
            return None;
        }
        self.domain = domain;
        let who = self.who.as_ref();
        let https = self.visitor.https;
        Some((self.domain).way(https, &self.path, who, reserve, self.again))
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
        // (1.3.1) Its place in the line, and then its turn.
        let (mut line, mut turn): (Option<Line>, _) = (None, None);
        loop {
            tables.borrow_and_update();
            if line.is_none() {
                match self
                    .retry(false)
                    .ok_or_else(|| status(StatusCode::NOT_FOUND))?
                {
                    Way::Empty(WhenEmpty::Stopped, _) => return Err(unavailable("app is stopped")),
                    Way::Empty(..) => {}
                    // The version before comes back. Until then the line stands still.
                    Way::Pod { asked, .. } if turn.is_some() && asked.has_failed() => {}
                    way => return Ok(way.in_turn(turn)),
                }
            }
            let next = async {
                match &mut line {
                    Some(place) => place.await,
                    None => std::future::pending().await,
                }
            };
            tokio::select! {
                _ = tables.changed() => {}
                _ = tokio::time::sleep_until(end) => return Err(unavailable(late)),
                next = next => (line, turn) = (None, next),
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
                        Woken::Asked(Some(WakeResult::Switching)) => {
                            (end, late) = (began + SWITCH, "no ready upstream");
                            line = self.domain.line(self.visitor.https, &self.path);
                        }
                        Woken::Asked(Some(WakeResult::Updating)) => {
                            line = self.domain.line(self.visitor.https, &self.path);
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
        mut pool: Option<(pool::Connection, Arc<Pod>)>,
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
        if let Some((connection, _)) = &mut pool {
            connection.patience = pool::patience(answer.headers().get("keep-alive"));
        }
        if answer.headers().contains_key(header::TRANSFER_ENCODING) {
            // The chunks say how long it is, whatever else the pod says.
            answer.headers_mut().remove(header::CONTENT_LENGTH);
        }
        strip(answer.headers_mut());
        // What a pod offers beside itself isn't reachable through this machine.
        answer.headers_mut().remove(header::ALT_SVC);
        if answer.status() == StatusCode::NOT_MODIFIED && self.visitor.link.is_some() {
            answer.headers_mut().remove(header::CONTENT_LENGTH);
        }
        *answer.version_mut() = Version::HTTP_11;
        answer.map(|body| Kind::Pods(PodsBody::new(body, pool)))
    }

    /// Both sides speak another protocol from here on, a WebSocket for example.
    fn upgraded(
        &self,
        mut answer: Response<Incoming>,
        visitors: hyper::upgrade::OnUpgrade,
        open: Option<Open>,
    ) -> Plain {
        let pods = hyper::upgrade::on(&mut answer);
        *answer.version_mut() = Version::HTTP_11;
        // All else goes on as the pod says it: from here on the two talk to each other.
        let headers = answer.headers_mut();
        headers.remove(header::TRANSFER_ENCODING);
        headers.remove(header::CONTENT_LENGTH);
        let upgrade = HeaderValue::from_static("Upgrade");
        headers.entry(header::CONNECTION).or_insert(upgrade);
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
        self.tidy.notify_one();
    }
}
