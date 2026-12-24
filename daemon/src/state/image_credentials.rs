//! (1.2.2) The credentials a controller pre-pulls a responder image with.

use super::StateReader;
use super::db;
use crate::Result;
use crate::contract::wire::ImageCredentials;
use crate::types::*;

impl StateReader {
    /// The credentials declared on the first responder job (handler or infrastructure cron)
    /// that runs `image`; `None` pulls it anonymously.
    pub(crate) fn handler_image_credentials(
        &self,
        image: &ImageRef,
    ) -> Result<Option<ImageCredentials>> {
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT app, job FROM handler
                 UNION SELECT '_crons', id FROM decl WHERE kind='cron'
                     AND json_extract(declared,'$.infrastructure')=1 ORDER BY 1, 2",
            )?;
            let rows: Vec<(String, String)> = st
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<rusqlite::Result<_>>()?;
            for (app, job) in rows {
                if let Some((j, _)) = db::get_typed::<Job>(c, Kind::Job, &app, &job)?
                    && j.image == image.0
                {
                    return Ok(j.image_credentials);
                }
            }
            Ok(None)
        })
    }
}
