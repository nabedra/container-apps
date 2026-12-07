use super::Access;
use crate::{Error, Result};
use std::collections::HashSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) enum Collection {
    Apps,
    Autoscaling,
    Cells,
    Cluster,
    Connections,
    Crons,
    Events,
    Jobs,
    Machines,
    Pods,
    Registries,
    Routes,
    Secrets,
    Volumes,
    Webhooks,
}

impl Collection {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        Some(match value {
            "apps" => Self::Apps,
            "autoscaling" => Self::Autoscaling,
            "cells" => Self::Cells,
            "cluster" => Self::Cluster,
            "connections" => Self::Connections,
            "crons" => Self::Crons,
            "events" => Self::Events,
            "jobs" => Self::Jobs,
            "machines" => Self::Machines,
            "pods" => Self::Pods,
            "registries" => Self::Registries,
            "routes" => Self::Routes,
            "secrets" => Self::Secrets,
            "volumes" => Self::Volumes,
            "webhooks" => Self::Webhooks,
            _ => return None,
        })
    }

    fn supports(self, access: Access) -> bool {
        match access {
            Access::Read => true,
            Access::Write => !matches!(
                self,
                Self::Cluster | Self::Events | Self::Registries | Self::Webhooks
            ),
            Access::Join => false,
        }
    }
}

#[derive(Clone)]
pub(crate) struct Grants(HashSet<(Collection, Access)>);

impl Grants {
    pub(crate) fn parse(permissions: &[String]) -> Result<Self> {
        if permissions.len() > 30 {
            return Err(Error::invalid("too many custom role permissions"));
        }
        permissions
            .iter()
            .map(|permission| {
                let invalid = || Error::invalid("unknown or unsupported custom role permission");
                let (collection, access) = permission.split_once('.').ok_or_else(invalid)?;
                let collection = Collection::parse(collection).ok_or_else(invalid)?;
                let access = match access {
                    "read" => Access::Read,
                    "write" => Access::Write,
                    _ => return Err(invalid()),
                };
                if !collection.supports(access) {
                    return Err(invalid());
                }
                Ok((collection, access))
            })
            .collect::<Result<_>>()
            .map(Self)
    }

    pub(crate) fn require(&self, collection: Collection, access: Access) -> Result<()> {
        if self.0.contains(&(collection, access)) {
            Ok(())
        } else {
            Err(Error::forbidden("the custom role does not grant this operation"))
        }
    }
}
