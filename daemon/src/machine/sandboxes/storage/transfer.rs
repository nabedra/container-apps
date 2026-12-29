//! Workers receive a URL for a single method on a single object. Never
//! follow redirects or include S3 error text, keys or URLs in local errors.
use super::{Object, Result, failed};
use crate::{api::http, auth::DataKey};
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use std::sync::Arc;
use std::time::Duration;
use tokio::time::timeout;

const TIMEOUT: Duration = Duration::from_secs(45);
const OVERHEAD: usize = 12 + 16; // DataKey prepends the nonce and appends the GCM tag.

#[derive(Clone)]
pub(super) struct Client(Arc<rustls::ClientConfig>);

impl Client {
    pub fn new() -> Result<Self> {
        Ok(Self(crate::api::client::native_tls()?))
    }

    pub async fn put(&self, object: Object, bytes: &[u8]) -> Result<()> {
        let sealed = DataKey(object.key).seal(bytes)?;
        self.exchange(object.url, Some(sealed), 4096).await?;
        Ok(())
    }

    pub async fn get(&self, object: Object, max: usize) -> Result<Vec<u8>> {
        let bytes = self.exchange(object.url, None, max + OVERHEAD).await?;
        DataKey(object.key).open(&bytes).map_err(|_| failed())
    }

    async fn exchange(&self, url: String, put: Option<Vec<u8>>, limit: usize) -> Result<Bytes> {
        timeout(TIMEOUT, async {
            let uri = url.parse::<hyper::Uri>().map_err(|_| failed())?;
            let host = uri.host().ok_or_else(failed)?;
            let authority = uri.authority().ok_or_else(failed)?;
            let (port, tls) = match uri.scheme_str() {
                Some("https") => {
                    let name = rustls::pki_types::ServerName::try_from(host.to_owned())
                        .map_err(|_| failed())?;
                    (443, Some((self.0.clone(), name)))
                }
                #[cfg(feature = "integration-faults")]
                Some("http") => (80, None),
                _ => return Err(failed()),
            };
            let addr = tokio::net::lookup_host((host, uri.port_u16().unwrap_or(port)))
                .await
                .map_err(|_| failed())?
                .next()
                .ok_or_else(failed)?;
            let path = uri.path_and_query().ok_or_else(failed)?.as_str();
            let request = if put.is_some() {
                hyper::Request::put(path).header(hyper::header::IF_NONE_MATCH, "*")
            } else {
                hyper::Request::get(path)
            }
            .header(hyper::header::HOST, authority.as_str())
            .body(Full::new(Bytes::from(put.unwrap_or_default())))
            .map_err(|_| failed())?;
            let reply = http::send(addr, tls, request, TIMEOUT)
                .await
                .map_err(|_| failed())?;
            if reply.status() != hyper::StatusCode::OK {
                return Err(failed());
            }
            Ok(Limited::new(reply.into_body(), limit)
                .collect()
                .await
                .map_err(|_| failed())?
                .to_bytes())
        })
        .await
        .map_err(|_| failed())?
    }
}
