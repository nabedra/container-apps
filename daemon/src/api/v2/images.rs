//! Owner: P2. Image resolution (v2.md §11.3).

use super::Req;
use super::deploy::Pinner;
use crate::api::http::{self, ApiResult};
use crate::v2::{validate, wire};

/// `POST /v2/images:resolve`: the pinned reference and platforms of one image, resolved as a
/// deploy would for an image declared without credentials (§8: `invalid` at `image` for an
/// unknown image or refused access, `unavailable` for an unreachable registry). Writes nothing.
pub async fn resolve(r: Req) -> ApiResult {
    let req: wire::ImageResolveRequest = r.json()?;
    let image = normalized_image(&req.image)?;
    let pin = Pinner::new(&r)?.pin(&image, "image", None).await?;
    http::ok(&wire::ImageResolved {
        image: pin.reference,
        architectures: pin.platforms.unwrap_or_default(),
    })
}

/// The image string as a deploy writes it into a declaration (§8.3), refused by exactly the
/// rule a deploy applies to `pod_spec.image` (`validate::normalize_image`), at `image`.
fn normalized_image(image: &str) -> crate::Result<String> {
    validate::normalize_image(image).map_err(|why| crate::Error::invalid_at("image", why))
}
