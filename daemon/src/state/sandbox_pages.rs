//! Filter and seek by name in SQLite. Avoid loading every guest spec into
//! controller memory to answer a page of metadata.
use super::{StateReader, db};
use crate::Result;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde::de::DeserializeOwned;

fn page<T: DeserializeOwned, U>(
    c: &Connection,
    request: &PageRequest,
    labels: &Labels,
    snapshots: bool,
    view: impl Fn(&T) -> U,
) -> Result<Page<U>> {
    let (table, path) = if snapshots {
        ("sandbox_snapshot", "$.labels")
    } else {
        ("sandbox", "$.spec.labels")
    };
    let limit = db::limit(request);
    let mut statement = c.prepare_cached(&format!(
        r#"SELECT name,record FROM {table}
            WHERE name > ?1 AND NOT EXISTS (
              SELECT 1 FROM json_each(?2) AS wanted
              WHERE json_extract(record, '{path}."' || wanted.key || '"') IS NOT wanted.value
            ) ORDER BY name LIMIT ?3"#,
    ))?;
    let mut rows = statement.query(params![
        db::after(request)?,
        serde_json::to_string(labels)?,
        limit + 1
    ])?;
    let mut items = Vec::new();
    while let Some(row) = rows.next()? {
        let name: String = row.get(0)?;
        let item: T = serde_json::from_str(&row.get::<_, String>(1)?)?;
        items.push((name, view(&item)));
    }
    let result = db::page(items, limit, |(name, _)| name.clone());
    Ok(Page {
        items: result.items.into_iter().map(|(_, item)| item).collect(),
        next_page_token: result.next_page_token,
    })
}

impl StateReader {
    pub(crate) fn sandbox_page<T>(
        &self,
        request: &PageRequest,
        labels: &Labels,
        view: impl Fn(&SandboxRecord) -> T,
    ) -> Result<Page<T>> {
        self.read(|c| page(c, request, labels, false, view))
    }

    pub(crate) fn sandbox_snapshot_page<T>(
        &self,
        request: &PageRequest,
        labels: &Labels,
        view: impl Fn(&SandboxSnapshot) -> T,
    ) -> Result<Page<T>> {
        self.read(|c| page(c, request, labels, true, view))
    }

    pub(crate) fn sandbox_snapshot(
        &self,
        name: &str,
        labels: &Labels,
    ) -> Result<Option<SandboxSnapshot>> {
        self.read(|c| {
            let raw: Option<String> = c
                .prepare_cached("SELECT record FROM sandbox_snapshot WHERE name=?1")?
                .query_row([name], |r| r.get(0))
                .optional()?;
            Ok(raw
                .map(|s| serde_json::from_str::<SandboxSnapshot>(&s))
                .transpose()?
                .filter(|s| labels.iter().all(|(k, v)| s.labels.get(k) == Some(v))))
        })
    }
}
