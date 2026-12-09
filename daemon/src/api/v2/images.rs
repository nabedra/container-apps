//! Owner: P2. Image resolution (v2.md §11.3).

use super::Req;
use super::deploy::Pinner;
use crate::api::http::{self, ApiResult};
use crate::v2::{normalize, wire};

/// `POST /v2/images:resolve`: the pinned reference and platforms of one image, resolved as a
/// deploy would (§8: registry logins, `invalid` at `image` for an unknown image or refused
/// login, `unavailable` for an unreachable registry). Writes nothing.
pub async fn resolve(r: Req) -> ApiResult {
    let req: wire::ImageResolveRequest = r.json()?;
    let image = normalized_image(&req.image)?;
    let pin = Pinner::new(&r)?.pin(&image, "image").await?;
    http::ok(&wire::ImageResolved {
        image: pin.reference,
        architectures: pin.platforms,
    })
}

/// The image string as the normalizer writes it into a declaration (§8), with errors at
/// `image` instead of `pod_spec.image`.
fn normalized_image(image: &str) -> crate::Result<String> {
    let probe: wire::App = wire::from_value(&serde_json::json!({
        "id": "image-resolve",
        "pod_spec": {"image": image},
    }))?;
    let n = normalize::app(&probe).map_err(|e| match e.path.as_deref() {
        Some("pod_spec.image") => {
            let reason = e
                .message
                .strip_prefix("pod_spec.image: ")
                .unwrap_or(&e.message)
                .to_string();
            crate::Error::invalid_at("image", reason)
        }
        _ => e,
    })?;
    n.declared
        .pointer("/pod_spec/image")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| crate::Error::invalid_at("image", "not an image reference"))
}
