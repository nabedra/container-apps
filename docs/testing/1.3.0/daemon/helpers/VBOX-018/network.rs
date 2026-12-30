//! Docker's socket belongs to the outer host. Keep this single machine's
//! bridge inside the private netns and delegate policy to the real adapter.
use async_trait::async_trait;
use nabedra_container_apps::{HostNet, NodeConfig, Result, net, types::*};
use std::sync::Arc;

pub struct Bridge(net::LinuxNet);

pub fn new(cfg: &NodeConfig) -> Arc<Bridge> {
    Arc::new(Bridge(net::LinuxNet::new(Arc::new(cfg.clone()))))
}

#[async_trait]
impl HostNet for Bridge {
    async fn ensure(&self, block: Ipv4Net, _: &[PeerRoute]) -> Result<()> {
        let dev = self.0.cfg.bridge_device.as_str();
        if !std::path::Path::new("/sys/class/net").join(dev).exists() {
            let gw = net::gateway(block);
            let cidr = format!("{gw}/{}", block.prefix_len());
            let ip = |args: &[&str]| {
                assert!(
                    std::process::Command::new("ip")
                        .args(args)
                        .status()
                        .unwrap()
                        .success()
                );
            };
            ip(&[
                "link",
                "add",
                dev,
                "address",
                "02:42:64:40:00:01",
                "mtu",
                "1420",
                "type",
                "bridge",
            ]);
            ip(&["address", "add", &cidr, "dev", dev]);
            ip(&["link", "set", dev, "up"]);
            std::fs::write("gateway", gw.to_string())?;
        }
        Ok(())
    }

    async fn apply_policy(&self, rules: &PolicySet) -> Result<()> {
        self.0.apply_policy(rules).await
    }

    async fn apply_service_policy(
        &self,
        rules: &PolicySet,
        services: &net::service::Policy,
    ) -> Result<()> {
        self.0.apply_service_policy(rules, services).await
    }
    async fn read_meter(
        &self,
    ) -> Result<
        std::collections::HashMap<
            std::net::Ipv4Addr,
            nabedra_container_apps::machine::netmeter::NetCounters,
        >,
    > {
        self.0.read_meter().await
    }

    async fn forget_meter(&self, addr: std::net::Ipv4Addr) -> Result<()> {
        self.0.forget_meter(addr).await
    }
}
