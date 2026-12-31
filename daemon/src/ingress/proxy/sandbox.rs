//! A wildcard has no pod routes. Each successful request gets a fresh
//! connection to the exact guest that the controller checked, never a pooled
//! connection from an earlier use of the name.
use super::*;
use crate::ingress::protocol::{WebRequest, sandbox_socket};
use tokio::io::AsyncReadExt;
use tokio::net::{UnixListener, UnixStream};
use tokio::time::timeout;

const COOKIE: &str = "__Host-nca-sandbox";
const QUERY: &str = "nca";

pub(super) async fn route(
    visitor: &Arc<Visitor>,
    mut request: Request<()>,
    body: &mut Option<Incoming>,
    sent_host: HeaderValue,
    upgrade: bool,
    open: &mut Option<Open>,
) -> Plain {
    let host = table::without_port(sent_host.to_str().unwrap_or_default()).to_ascii_lowercase();
    let Some((_, _, domain)) = crate::types::sandbox_address(&host) else {
        return status(StatusCode::NOT_FOUND);
    };
    let Some(domain) = table::domain(&format!("*.{domain}")) else {
        return status(StatusCode::NOT_FOUND);
    };
    if !visitor.https {
        let target = request.uri().path_and_query().map_or("/", |t| t.as_str());
        let mut answer = status(StatusCode::PERMANENT_REDIRECT);
        if let Ok(to) = HeaderValue::from_str(&format!("https://{host}{target}")) {
            answer.headers_mut().insert(header::LOCATION, to);
        }
        return answer;
    }

    *open = Some(domain.begin(true, &request, false).0);
    let query = request
        .uri()
        .query()
        .unwrap_or_default()
        .split('&')
        .find_map(|part| part.strip_prefix("nca="));
    let proof = query
        .map(str::as_bytes)
        .or_else(|| steps::cookies(request.headers(), COOKIE).next())
        .unwrap_or_default();
    let proof = if proof.len() == 64 && proof.iter().all(u8::is_ascii_hexdigit) {
        String::from_utf8_lossy(proof).into_owned()
    } else {
        String::new()
    };
    let check = WebRequest {
        host: host.clone(),
        exchange: query.is_some(),
        proof,
    };
    let pipe = match timeout(Duration::from_secs(60), connect(visitor, &check)).await {
        Ok(Ok((101, pipe))) if !check.exchange => pipe,
        Ok(Ok((204, mut pipe))) if check.exchange => {
            let mut raw = [0; 64];
            if timeout(Duration::from_secs(5), pipe.read_exact(&mut raw))
                .await
                .is_ok_and(|r| r.is_ok())
                && raw.iter().all(u8::is_ascii_hexdigit)
            {
                let proof = String::from_utf8_lossy(&raw);
                let cookie = format!("{COOKIE}={proof}; Secure; HttpOnly; Path=/; SameSite=Lax");
                if let Ok(mut value) = HeaderValue::from_str(&cookie) {
                    value.set_sensitive(true);
                    return redirect(steps::without_parameter(request.uri(), QUERY), Some(value));
                }
            }
            return status(StatusCode::BAD_GATEWAY);
        }
        Ok(Ok((404, _))) => return status(StatusCode::NOT_FOUND),
        Ok(Ok((502, _))) => return status(StatusCode::BAD_GATEWAY),
        _ => return unavailable("sandbox unavailable"),
    };
    steps::hide_cookie(request.headers_mut(), COOKIE);
    if request
        .headers()
        .get(header::REFERER)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.contains("nca="))
    {
        request.headers_mut().remove(header::REFERER);
    }

    let trip = Trip {
        visitor,
        name: host,
        path: request.uri().path().into(),
        domain,
        who: None,
        again: false,
    };
    let whole = body.as_ref().is_none_or(Body::is_end_stream);
    let mut request = prepare(visitor, request, whole, &sent_host, upgrade);
    let upgrades = request
        .headers()
        .contains_key(header::UPGRADE)
        .then(|| hyper::upgrade::on(&mut request));
    let Ok((mut sender, conn)) = hyper::client::conn::http1::handshake(TokioIo::new(pipe)).await
    else {
        return status(StatusCode::BAD_GATEWAY);
    };
    tokio::spawn(async move {
        let _ = conn.with_upgrades().await;
    });
    let sent = match body.take() {
        Some(body) => Sent::Visitors(body, Arc::default()),
        None => Sent::Nothing,
    };
    let Ok(mut response) = sender.send_request(request.map(|_| sent)).await else {
        return status(StatusCode::BAD_GATEWAY);
    };
    // A guest may set its own cookies, never a sibling's or the access cookie.
    let headers = response.headers_mut();
    let cookies: Vec<_> = headers
        .get_all(header::SET_COOKIE)
        .iter()
        .cloned()
        .collect();
    headers.remove(header::SET_COOKIE);
    for cookie in cookies {
        let mut parts = cookie.as_bytes().split(|b| *b == b';');
        let name = |pair: &[u8], key: &[u8]| {
            pair.split(|b| *b == b'=')
                .next()
                .unwrap_or_default()
                .trim_ascii()
                .eq_ignore_ascii_case(key)
        };
        if !name(parts.next().unwrap_or_default(), COOKIE.as_bytes())
            && !parts.any(|part| name(part, b"domain"))
        {
            headers.append(header::SET_COOKIE, cookie);
        }
    }
    let mut answer = trip.answered(response, None, upgrades, open);
    // A public service may become private at the very next request.
    answer
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    answer
}

async fn connect(visitor: &Visitor, request: &WebRequest) -> io::Result<(u16, UnixStream)> {
    let id = uuid::Uuid::new_v4();
    let listener = UnixListener::bind(sandbox_socket(id))?;
    let mut pipe = timeout(Duration::from_secs(5), async {
        visitor.ingress.daemons.sandbox(id).await;
        loop {
            let (socket, _) = listener.accept().await?;
            if socket.peer_cred()?.uid() == 0 {
                return io::Result::Ok(socket);
            }
        }
    })
    .await??;
    drop(listener);
    let encoded = serde_json::to_vec(request)?;
    pipe.write_u16(encoded.len() as u16).await?;
    pipe.write_all(&encoded).await?;
    Ok((pipe.read_u16().await?, pipe))
}
