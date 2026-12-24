//! Authenticated public continuations. State readers keep their own internal key format.

use crate::auth::DataKey;
use crate::types::PageRequest;
use crate::{Error, Result};
use aws_lc_rs::hmac;
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};

const PREFIX: &str = "pc1.";
const MAX_TOKEN_BYTES: usize = 1_024;
const TAG_BYTES: usize = 32;
const KEY_DOMAIN: &[u8] = b"nca/admin-pagination/key/v1";
const MESSAGE_DOMAIN: &[u8] = b"nca/admin-pagination/scope/v1";

pub(super) struct Pagination {
    key: hmac::Key,
    context: Vec<u8>,
    pub request: PageRequest,
}

impl Pagination {
    pub fn new(
        seed: &DataKey,
        namespace: &str,
        identity: uuid::Uuid,
        epoch: i64,
        scope: impl serde::Serialize,
        mut request: PageRequest,
    ) -> Result<Self> {
        let master = hmac::Key::new(hmac::HMAC_SHA256, &seed.0);
        let derived = hmac::sign(&master, KEY_DOMAIN);
        let key = hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref());
        let scope = serde_json::to_vec(&(namespace, identity, epoch, scope))?;
        let mut context = MESSAGE_DOMAIN.to_vec();
        let scope_len = u32::try_from(scope.len()).map_err(|_| invalid_token())?;
        context.extend(scope_len.to_be_bytes());
        context.extend(scope);
        let mut page = Self {
            key,
            context,
            request: PageRequest::default(),
        };
        request.page_token = request
            .page_token
            .as_deref()
            .map(|token| page.open(token))
            .transpose()?;
        page.request = request;
        Ok(page)
    }

    fn message(&self, cursor: &[u8]) -> Vec<u8> {
        let mut message = self.context.clone();
        message.extend(cursor);
        message
    }

    fn open(&self, token: &str) -> Result<String> {
        if token.len() > MAX_TOKEN_BYTES {
            return Err(invalid_token());
        }
        let encoded = token.strip_prefix(PREFIX).ok_or_else(invalid_token)?;
        let payload = URL_SAFE_NO_PAD
            .decode(encoded)
            .map_err(|_| invalid_token())?;
        if payload.len() <= TAG_BYTES + 1 {
            return Err(invalid_token());
        }
        let (tag, cursor) = payload.split_at(TAG_BYTES);
        hmac::verify(&self.key, &self.message(cursor), tag).map_err(|_| invalid_token())?;
        match cursor[0] {
            0 => String::from_utf8(cursor[1..].to_vec()).map_err(|_| invalid_token()),
            1 => Ok(hex::encode(&cursor[1..])),
            _ => Err(invalid_token()),
        }
    }

    pub fn next_token(&self, cursor: Option<String>) -> Result<Option<String>> {
        cursor.map(|cursor| self.seal(&cursor)).transpose()
    }

    fn seal(&self, cursor: &str) -> Result<String> {
        let mut payload = Vec::with_capacity(cursor.len() + 1);
        // Most internal cursors are hexadecimal database keys. Keep the public
        // token within its bound even for a long legacy resource key.
        if cursor.len() > 2
            && cursor
                .bytes()
                .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
            && let Ok(decoded) = hex::decode(cursor)
        {
            payload.push(1);
            payload.extend(decoded);
        } else {
            payload.push(0);
            payload.extend(cursor.as_bytes());
        }
        let tag = hmac::sign(&self.key, &self.message(&payload));
        let mut bytes = tag.as_ref().to_vec();
        bytes.extend(payload);
        let token = format!("{PREFIX}{}", URL_SAFE_NO_PAD.encode(bytes));
        if token.len() > MAX_TOKEN_BYTES {
            return Err(Error::invalid("page cursor too long"));
        }
        Ok(token)
    }
}

fn invalid_token() -> Error {
    Error::invalid("invalid page_token for this list; restart the traversal")
}
