use super::{Binding, denied, matches_host};
use crate::Result;
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, STANDARD_NO_PAD},
};
use bytes::{Bytes, BytesMut};
use hyper::{
    HeaderMap,
    header::{self, HeaderValue},
};
use std::collections::BTreeMap;

/// No hop-by-hop fields, transfer framing, or routing overrides survive a
/// proxy hop. Hyper supplies framing for the new connection.
pub(super) fn clean(headers: &mut HeaderMap) -> Result<()> {
    if headers.contains_key(header::TRANSFER_ENCODING)
        && headers.contains_key(header::CONTENT_LENGTH)
    {
        return Err(denied());
    }
    let mut drop = Vec::new();
    for field in headers.get_all(header::CONNECTION) {
        for name in field.to_str().map_err(|_| denied())?.split(',') {
            let name = name
                .trim()
                .parse::<header::HeaderName>()
                .map_err(|_| denied())?;
            if name == header::HOST || name == header::CONTENT_LENGTH {
                return Err(denied());
            }
            drop.push(name);
        }
    }
    for name in drop {
        headers.remove(name);
    }
    for name in [
        "connection",
        "proxy-connection",
        "keep-alive",
        "transfer-encoding",
        "upgrade",
        "proxy-authorization",
        "proxy-authenticate",
        "te",
        "trailer",
        "forwarded",
        "x-forwarded-host",
        "x-original-host",
        "alt-svc",
    ] {
        headers.remove(name);
    }
    Ok(())
}

#[derive(Default)]
pub(super) struct Filter {
    needles: Vec<Vec<u8>>,
    pending: BytesMut,
}

impl Filter {
    pub(super) fn substitute(
        &mut self,
        headers: &mut HeaderMap,
        host: &str,
        bindings: &BTreeMap<String, Binding>,
    ) -> Result<()> {
        let granted: BTreeMap<_, _> = bindings
            .iter()
            .filter(|(_, b)| b.hosts.iter().any(|pattern| matches_host(pattern, host)))
            .map(|(token, b)| (token.as_str(), b.value.as_str()))
            .collect();
        if granted.is_empty() {
            return Ok(());
        }
        // Request identity representations only. Ranges and content
        // encodings could split or conceal a reflected credential.
        headers.remove(header::RANGE);
        headers.remove(header::IF_RANGE);
        headers.insert(
            header::ACCEPT_ENCODING,
            HeaderValue::from_static("identity"),
        );
        for value in granted.values() {
            self.remember(value.as_bytes());
            let quoted = serde_json::to_string(value)?;
            self.remember(&quoted.as_bytes()[1..quoted.len() - 1]);
        }
        let mut budget = 1 << 20;
        for (name, value) in headers.iter_mut() {
            if name == header::HOST || name == header::CONTENT_LENGTH {
                continue;
            }
            let Ok(text) = value.to_str() else { continue };
            let basic = name == header::AUTHORIZATION
                && text
                    .split_once(' ')
                    .is_some_and(|(scheme, _)| scheme.eq_ignore_ascii_case("basic"));
            let decoded;
            let source = if basic {
                let encoded = text[6..].trim();
                let Ok(bytes) = STANDARD
                    .decode(encoded)
                    .or_else(|_| STANDARD_NO_PAD.decode(encoded))
                else {
                    continue;
                };
                decoded = bytes;
                &decoded[..]
            } else {
                text.as_bytes()
            };
            let Some(replaced) = substitute(source, &granted, &mut budget)? else {
                continue;
            };
            let mut field = if basic {
                let encoded = STANDARD.encode(replaced);
                self.remember(encoded.trim_end_matches('=').as_bytes());
                HeaderValue::from_str(&format!("Basic {encoded}"))
            } else {
                HeaderValue::from_bytes(&replaced)
            }
            .map_err(|_| denied())?;
            field.set_sensitive(true);
            *value = field;
        }
        Ok(())
    }

    fn remember(&mut self, pattern: &[u8]) {
        if !pattern.is_empty() && !self.needles.iter().any(|s| s == pattern) {
            self.needles.push(pattern.to_vec());
        }
    }

    pub(super) fn response(&self, headers: &mut HeaderMap) -> Result<()> {
        if self.needles.is_empty() {
            return Ok(());
        }
        if headers.contains_key(header::CONTENT_RANGE)
            || headers
                .get_all(header::CONTENT_ENCODING)
                .iter()
                .any(|v| !v.as_bytes().eq_ignore_ascii_case(b"identity"))
        {
            return Err(denied());
        }
        for (name, value) in headers.iter_mut() {
            let mut raw = value.as_bytes().to_vec();
            if self.mask(&mut raw) {
                if name == header::CONTENT_LENGTH {
                    return Err(denied());
                }
                *value = HeaderValue::from_bytes(&raw).map_err(|_| denied())?;
            }
        }
        Ok(())
    }

    fn mask(&self, bytes: &mut [u8]) -> bool {
        let mut found = false;
        for pattern in &self.needles {
            let mut rest = &mut bytes[..];
            while let Some(at) = rest.iter().position(|&b| b == pattern[0]) {
                rest = &mut rest[at..];
                if rest.starts_with(pattern) {
                    rest[..pattern.len()].fill(b'*');
                    found = true;
                    rest = &mut rest[pattern.len()..];
                } else {
                    rest = &mut rest[1..];
                }
            }
        }
        found
    }

    // Withhold only a possible prefix at a chunk boundary. In particular
    // a short event stream need not wait for a whole credential's length.
    pub(super) fn push(&mut self, bytes: Bytes) -> Option<Bytes> {
        if self.needles.is_empty() {
            return Some(bytes);
        }
        let mut all = std::mem::take(&mut self.pending);
        all.extend_from_slice(&bytes);
        self.mask(&mut all);
        let mut keep = 0;
        for pattern in &self.needles {
            let n = all.len().min(pattern.len() - 1);
            let tail = &all[all.len() - n..];
            if let Some(at) = tail
                .iter()
                .enumerate()
                .position(|(i, &b)| b == pattern[0] && pattern.starts_with(&tail[i..]))
            {
                keep = keep.max(n - at);
            }
        }
        self.pending = all.split_off(all.len() - keep);
        Some(all.freeze())
    }

    pub(super) fn finish(&mut self) -> Option<Bytes> {
        (!self.pending.is_empty()).then(|| self.pending.split().freeze())
    }
}

// One pass over attacker-controlled bytes. Inserted values are never
// interpreted again, even if a credential itself looks like a stand-in.
fn substitute(
    input: &[u8],
    granted: &BTreeMap<&str, &str>,
    budget: &mut usize,
) -> Result<Option<Vec<u8>>> {
    const PREFIX: &[u8] = b"nca-secret-";
    const TOKEN: usize = PREFIX.len() + 64;
    let mut output = Vec::new();
    let mut from = 0;
    for (i, window) in input.windows(TOKEN).enumerate() {
        if i >= from
            && window.starts_with(PREFIX)
            && let Ok(token) = std::str::from_utf8(window)
            && let Some(value) = granted.get(token)
        {
            *budget = budget.checked_sub(value.len()).ok_or_else(denied)?;
            output.extend_from_slice(&input[from..i]);
            output.extend_from_slice(value.as_bytes());
            from = i + TOKEN;
        }
    }
    if from == 0 {
        return Ok(None);
    }
    output.extend_from_slice(&input[from..]);
    Ok(Some(output))
}
