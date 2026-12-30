//! A machine says it is ready only after it started one empty virtual machine,
//! confined and connected as a sandbox. A host that refuses a unit, a device or
//! a TAP is found here and not by the first sandbox placed on it.
use super::{BootOptions, Network, Spec, Vm, disk, invalid};
use crate::{NodeConfig, net::sandboxes, update::sandbox::Runtime};
use std::fs;
use std::io::{self, Result};
use std::net::Ipv4Addr;
use std::time::Duration;

/// No sandbox has the sequence number zero.
pub(crate) const ID: &str = "sb_000000000000";

pub(crate) async fn trial(cfg: &NodeConfig, runtime: &Runtime) -> Result<()> {
    let root = disk::root(&cfg.data_dir);
    let _guard = disk::lock(&root, ID).await?;
    let vm = Vm::new(&root, ID, 1);
    // A daemon that stopped during a trial leaves its unit and files.
    clean(&vm).await?;
    let result = tokio::time::timeout(Duration::from_secs(60), start(&vm, runtime))
        .await
        .unwrap_or_else(|_| Err(io::ErrorKind::TimedOut.into()));
    let result = match result {
        Ok(()) => Ok(()),
        Err(e) => Err(vm.explain(e).await),
    };
    clean(&vm).await?;
    result
}

async fn start(vm: &Vm, runtime: &Runtime) -> Result<()> {
    disk::private(vm.disk.parent().unwrap())?;
    // The kernel finds no guest to configure and nothing on this disk.
    let bytes = 1 << 20;
    disk::create(&vm.disk)?.set_len(bytes)?;
    let spec = Spec {
        id: ID.into(),
        incarnation: 1,
        hostname: "trial".into(),
        cpu: 1,
        memory_bytes: 256 << 20,
        disk_bytes: bytes,
        image: None,
    };
    sandboxes::isolated(&spec.id, spec.incarnation)
        .await
        .map_err(|e| invalid(&e.message))?;
    let options = BootOptions {
        network: Some(Network {
            ip: Ipv4Addr::UNSPECIFIED,
            prefix: 32,
            gateway: Ipv4Addr::UNSPECIFIED,
            dns: Vec::new(),
            mtu: 0,
            mac: [0x02, 0x53, 0, 0, 0, 0],
        }),
        ..Default::default()
    };
    vm.power_on(&spec, runtime, &options).await
}

async fn clean(vm: &Vm) -> Result<()> {
    vm.halt().await?;
    sandboxes::remove(ID, 1)
        .await
        .map_err(|e| invalid(&e.message))?;
    let dir = vm.disk.parent().unwrap();
    if dir.try_exists()? {
        fs::remove_dir_all(dir)?;
    }
    Ok(())
}
