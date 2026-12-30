//! One request of a link's website: read from its answer, carried out on this daemon's own admin
//! router as the link (`LinkCaller`), and turned into the answer the next call brings back.
//!
//! **At most once.** Every write carries an `Idempotency-Key`: the website's own or, without
//! one, `<link id>-<request id>`. Its receipt is written with the change itself, so whoever
//! leads when the website gives the request again gets the first result. Receipts are kept for 24
//! hours, and a request is refused when it may start later than [`MAX_AHEAD_HOURS`] from now: while it
//! can still start, the receipt of an earlier try is there.
//!
//! **Never late.** `before` is a time of the website's clock, which `clock` knows to within the
//! time its quickest answers took. A request starts only while it is certain that `before` has
//! not passed there, so an answer that was held up on its way brings nothing that is late. It is
//! checked after the read barrier, at the moment the request would start, and again before each
//! further try. One that comes too late but was carried out before (its receipt says so) still
//! gets its first result: "not carried out" would be false.
//!
//! **No guesses.** A leader that can't confirm that it leads answers nothing: another one may be
//! carrying out the same request. It tries again until it leads or its term ends.

use super::clock::{Start, WebsiteClock};
use crate::api::admin::LinkCaller;
use crate::api::http;
use crate::error::Error;
use crate::leader::LeaderContext;
use crate::types::Millis;
use axum::body::{Body, Bytes};
use axum::http::uri::PathAndQuery;
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, Response, StatusCode, Uri, header};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use http_body_util::{BodyExt, LengthLimitError, Limited};
use serde_json::Value;
use serde_json::value::RawValue;
use std::collections::BTreeMap;
use std::time::{Duration, Instant};
use tower::ServiceExt;

/// The largest body of an answer.
const ANSWER_LIMIT: usize = 4 << 20;
/// How far ahead `before` may be: less than the 24 hours a receipt is kept.
const MAX_AHEAD_HOURS: Millis = 23;
const ID_MAX: usize = 128;
/// The longest one try of a request may take.
const TRY_TIMEOUT: Duration = Duration::from_secs(300);
/// How long a write whose outcome is not known is tried again, and the pause between tries.
const SETTLE: Duration = Duration::from_secs(60);
const RETRY: Duration = Duration::from_millis(500);

/// Unix milliseconds out of a website's JSON, which may write them as a float.
pub(super) fn millis(v: &Value) -> Option<Millis> {
    v.as_i64().or_else(|| {
        v.as_f64()
            .filter(|f| f.is_finite() && f.abs() < 9e15)
            .map(|f| f as Millis)
    })
}

/// A request the loop accepted. No `Debug`: its body may hold a secret's value.
pub(super) struct Request {
    pub id: String,
    /// It must not start from then on, by the website's clock.
    before: Millis,
    /// When `before` has passed even if its answer took no time to arrive (`clock::boot_ms`).
    latest: Millis,
    method: Method,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
    /// The `Idempotency-Key` of a write.
    key: Option<String>,
}

impl Request {
    /// The ID of a request, if it has one the loop can use: 1 to 128 printable ASCII characters
    /// without spaces.
    pub fn id_of(value: &Value) -> Option<String> {
        let id = value.get("id")?.as_str()?;
        let usable = (1..=ID_MAX).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_graphic());
        usable.then(|| id.to_string())
    }

    /// `website_now` is the time in the answer that brought the request, which arrived at
    /// `arrived` (`clock::boot_ms`).
    pub fn read(
        link: &str,
        id: String,
        value: Value,
        website_now: Option<Millis>,
        arrived: Millis,
    ) -> crate::Result<Request> {
        let website_now =
            website_now.ok_or_else(|| Error::invalid("the website's answer has no \"now\""))?;
        let before = value
            .get("before")
            .and_then(millis)
            .ok_or_else(|| Error::invalid_at("before", "must be a time in Unix milliseconds"))?;
        let left = before.saturating_sub(website_now).max(0);
        if left > MAX_AHEAD_HOURS * 3_600_000 {
            return Err(Error::invalid_at(
                "before",
                format!("must be at most {MAX_AHEAD_HOURS} hours after \"now\""),
            ));
        }
        let method = value
            .get("method")
            .and_then(Value::as_str)
            .and_then(|m| Method::from_bytes(m.as_bytes()).ok())
            .ok_or_else(|| Error::invalid_at("method", "must be an HTTP method"))?;
        let uri = value
            .get("path")
            .and_then(Value::as_str)
            .filter(|p| p.starts_with('/'))
            .and_then(|p| p.parse::<PathAndQuery>().ok())
            .map(Uri::from)
            .ok_or_else(|| {
                Error::invalid_at("path", "must be a path of the API, with its query if any")
            })?;
        if uri.path().starts_with("/v3/sandboxes/") && uri.path().ends_with("/connect") {
            return Err(Error::invalid(
                "a cluster link cannot carry a sandbox tunnel",
            ));
        }
        if http::query_pairs(uri.query()).iter().any(|(name, value)| {
            name == "follow"
                && (value != "false" || !crate::api::sandbox::is_stream_route(uri.path()))
        }) {
            return Err(Error::invalid_at(
                "follow",
                "a cluster link carries no streams; read a log again with tail, and events from \
                 their cursor",
            ));
        }
        let mut headers = read_headers(value.get("headers"))?;
        // A link has a JSON envelope. These operations have a raw body on
        // the HTTP side. A string is literal UTF-8, an object carries bytes.
        let raw = crate::api::sandbox::is_stream_route(uri.path())
            && ((method == Method::PUT && uri.path().ends_with("/files"))
                || (method == Method::POST && uri.path().ends_with("/input")));
        let body = match value.get("body") {
            None | Some(Value::Null) => Bytes::new(),
            Some(Value::String(text)) if raw => Bytes::copy_from_slice(text.as_bytes()),
            Some(value) if raw => {
                let bytes = value
                    .as_object()
                    .filter(|o| o.len() == 1)
                    .and_then(|o| o.get("base64"))
                    .and_then(Value::as_str)
                    .and_then(|s| STANDARD.decode(s).ok())
                    .ok_or_else(|| Error::invalid_at("body", "supply text or a base64 field"))?;
                Bytes::from(bytes)
            }
            Some(body) => {
                headers
                    .entry(header::CONTENT_TYPE)
                    .or_insert(HeaderValue::from_static("application/json"));
                Bytes::from(serde_json::to_vec(body)?)
            }
        };
        let write = method != Method::GET && method != Method::HEAD;
        let key = match headers.get("idempotency-key") {
            _ if !write => None,
            Some(own) => own.to_str().ok().map(|key| key.trim().to_string()),
            None => {
                let key = format!("{link}-{id}");
                let value = HeaderValue::from_str(&key).map_err(Error::internal)?;
                headers.insert("idempotency-key", value);
                Some(key)
            }
        };
        Ok(Request {
            id,
            before,
            latest: arrived.saturating_add(left),
            method,
            uri,
            headers,
            body,
            key,
        })
    }

    pub fn size(&self) -> usize {
        self.body.len()
    }

    fn to_http(&self, link: &str) -> axum::http::Request<Body> {
        let mut request = axum::http::Request::new(Body::from(self.body.clone()));
        *request.method_mut() = self.method.clone();
        *request.uri_mut() = self.uri.clone();
        *request.headers_mut() = self.headers.clone();
        request
            .extensions_mut()
            .insert(LinkCaller(link.to_string()));
        request
    }

    /// Whether an earlier try of this write was carried out.
    fn has_receipt(&self, ctx: &LeaderContext, link: &str) -> crate::Result<bool> {
        let Some(key) = &self.key else {
            return Ok(false);
        };
        Ok(ctx
            .state
            .idempotency(key)?
            .is_some_and(|receipt| receipt.token.0 == link))
    }
}

/// The website's headers, less those that say who calls or belong to a connection.
fn read_headers(value: Option<&Value>) -> crate::Result<HeaderMap> {
    let bad = || Error::invalid_at("headers", "must be an object of header names and texts");
    let mut headers = HeaderMap::new();
    let given = match value {
        None | Some(Value::Null) => return Ok(headers),
        Some(value) => value.as_object().ok_or_else(bad)?,
    };
    for (name, value) in given {
        let name = HeaderName::from_bytes(name.as_bytes()).map_err(|_| bad())?;
        let value = value
            .as_str()
            .and_then(|v| HeaderValue::from_str(v).ok())
            .ok_or_else(bad)?;
        let dropped = name.as_str().starts_with("x-nca-")
            || matches!(
                name.as_str(),
                "authorization"
                    | "host"
                    | "x-request-id"
                    | "connection"
                    | "content-length"
                    | "expect"
                    | "keep-alive"
                    | "te"
                    | "trailer"
                    | "transfer-encoding"
                    | "upgrade"
            );
        if !dropped {
            headers.insert(name, value);
        }
    }
    Ok(headers)
}

/// The answer to one request as a call brings it, encoded once.
pub(super) struct Answer {
    pub id: String,
    pub json: Box<RawValue>,
    /// It stands for an answer that was too large.
    pub replaced: bool,
}

impl Answer {
    fn new(id: &str, status: u16, headers: BTreeMap<&str, String>, body: &str) -> Answer {
        #[derive(serde::Serialize)]
        struct Wire<'a> {
            id: &'a str,
            status: u16,
            headers: BTreeMap<&'a str, String>,
            body: &'a str,
        }
        let wire = Wire {
            id,
            status,
            headers,
            body,
        };
        Answer {
            id: id.to_string(),
            // Strings and a number always encode.
            json: serde_json::value::to_raw_value(&wire).unwrap_or_default(),
            replaced: false,
        }
    }

    /// An error the loop itself answers, in the shape of the API's errors.
    pub fn error(id: &str, e: &Error, status: Option<u16>) -> Answer {
        let request_id = format!("req_{}", uuid::Uuid::new_v4().simple());
        let body = serde_json::to_string(&e.body(&request_id)).unwrap_or_default();
        let headers = BTreeMap::from([
            ("content-type", "application/json".to_string()),
            (http::REQUEST_ID_HEADER, request_id),
        ]);
        Answer::new(id, status.unwrap_or(e.code.http_status()), headers, &body)
    }

    pub fn too_large(id: &str, why: &str) -> Answer {
        let e = Error::invalid(format!(
            "{why}: ask for less, for example with `tail` or `limit`"
        ));
        Answer {
            replaced: true,
            ..Answer::error(id, &e, Some(StatusCode::PAYLOAD_TOO_LARGE.as_u16()))
        }
    }

    pub fn size(&self) -> usize {
        self.json.get().len()
    }
}

/// Carries out `request` as the link `link` and returns its answer. Returns only what is certain:
/// see the head of this file.
pub(super) async fn carry_out(
    ctx: LeaderContext,
    api: axum::Router,
    clock: WebsiteClock,
    link: String,
    request: Request,
) -> Answer {
    let id = &request.id;
    let mut settle_until = None;
    // The answer of a try that may have taken effect, or may still do so.
    let mut unknown: Option<Answer> = None;
    loop {
        if ctx.raft.read_barrier().await.is_err() {
            tokio::time::sleep(RETRY).await;
            continue;
        }
        let start = clock.start(request.before, request.latest);
        if !matches!(start, Start::InTime) {
            match (request.has_receipt(&ctx, &link), unknown.take()) {
                (Ok(true), _) => {}
                // It started in time; another try would not, so only its receipt can still tell.
                (Ok(false), Some(answer)) => {
                    if settle_until.is_some_and(|until| Instant::now() >= until) {
                        return answer;
                    }
                    unknown = Some(answer);
                    tokio::time::sleep(RETRY).await;
                    continue;
                }
                (Ok(false), None) => {
                    let e = late(&start);
                    tracing::info!(link = %link, request = %id, "{}", e.message);
                    return Answer::error(id, &e, None);
                }
                (Err(_), Some(answer)) => return answer,
                (Err(e), None) => return Answer::error(id, &e, None),
            }
        }
        let settle_until = *settle_until.get_or_insert_with(|| Instant::now() + SETTLE);
        let answer = tokio::time::timeout(TRY_TIMEOUT, serve(&api, &link, &request)).await;
        let (status, answer) = answer.unwrap_or_else(|_| {
            let took = format!("the request did not end within {} s", TRY_TIMEOUT.as_secs());
            let e = match request.key {
                Some(_) => Error::unknown_outcome(format!("{took}; it may have taken effect")),
                None => Error::unavailable(took),
            };
            (e.code.http_status(), Answer::error(id, &e, None))
        });
        // Guest writes have a durable dispatch claim, but only the guest
        // knows the outcome. A repeat cannot settle it.
        if request.key.is_none()
            || crate::api::sandbox::is_stream_route(request.uri.path())
            || Instant::now() >= settle_until
        {
            return answer;
        }
        match status {
            // The key makes it safe to ask again: the receipt tells how it ended.
            504 => {
                unknown = Some(answer);
                tokio::time::sleep(RETRY).await;
            }
            // Nothing was done. If that is because this node leads no more, the next leader does
            // it, and this answer would be wrong by the time it arrives.
            503 if ctx.raft.read_barrier().await.is_err() => {}
            _ => return answer,
        }
    }
}

/// Why a request was not started.
fn late(start: &Start) -> Error {
    Error::unavailable(match start {
        Start::Unsure(within) => format!(
            "the time in which this request could start (`before`) may have passed: it was not \
             carried out. The website's clock is only known to within {} s here, because its \
             answers take long; give a request more time than that",
            within.saturating_add(999) / 1_000
        ),
        _ => "the time in which this request could start (`before`) had passed: it was not \
              carried out"
            .into(),
    })
}

/// One try: the router's answer, its body read to the end.
async fn serve(api: &axum::Router, link: &str, request: &Request) -> (u16, Answer) {
    let response: Response<Body> = match api.clone().oneshot(request.to_http(link)).await {
        Ok(response) => response,
        Err(never) => match never {},
    };
    let id = &request.id;
    let (parts, body) = response.into_parts();
    let body = match Limited::new(body, ANSWER_LIMIT).collect().await {
        Ok(body) => body.to_bytes(),
        Err(e) if e.is::<LengthLimitError>() => {
            let why = format!("the answer is larger than {} MiB", ANSWER_LIMIT >> 20);
            return (413, Answer::too_large(id, &why));
        }
        Err(e) => {
            let e = Error::unavailable(format!("the answer broke off: {e}"));
            // Only a read answers with a body that can break off.
            return (e.code.http_status(), Answer::error(id, &e, None));
        }
    };
    let mut headers: BTreeMap<&str, String> = BTreeMap::new();
    for (name, value) in &parts.headers {
        let value = String::from_utf8_lossy(value.as_bytes());
        headers
            .entry(name.as_str())
            .and_modify(|all| {
                all.push_str(", ");
                all.push_str(&value);
            })
            .or_insert_with(|| value.to_string());
    }
    let status = parts.status.as_u16();
    if crate::api::sandbox::is_stream_route(request.uri.path())
        && std::str::from_utf8(&body).is_err()
    {
        headers.insert("content-transfer-encoding", "base64".to_string());
        return (
            status,
            Answer::new(id, status, headers, &STANDARD.encode(body)),
        );
    }
    let answer = Answer::new(id, status, headers, &String::from_utf8_lossy(&body));
    (status, answer)
}
