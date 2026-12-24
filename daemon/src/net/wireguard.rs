//! The WireGuard settings the kernel holds, over its generic netlink family `wireguard`: what
//! the program `wg` does. The tunnel and its encryption stay in the kernel.
//!
//! A read returns the private key and the preshared keys too. The first is dropped here, the
//! others leave only as a [`Secret`]; what carried them is wiped.
//!
//! Every call blocks for as long as the kernel works on it: run it with
//! [`netlink::blocking`](super::netlink::blocking).

use super::netlink::{Message, Socket, attributes, u16_at};
use crate::{Error, Result};
use aws_lc_rs::agreement::{PrivateKey, X25519};
use ipnet::IpNet;
use pkcs8::der::zeroize::{Zeroize, Zeroizing};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};

pub(crate) type Key = [u8; 32];

/// A private or preshared key: wiped when dropped, and never shown.
#[derive(Clone, PartialEq, Eq)]
pub(crate) struct Secret(Zeroizing<Key>);

impl std::fmt::Debug for Secret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Secret(..)")
    }
}

impl std::hash::Hash for Secret {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.bytes().hash(state);
    }
}

/// For a field that carries the key to the one machine it is for.
pub(crate) mod secret_base64 {
    use super::Secret;
    use pkcs8::der::zeroize::Zeroizing;
    use serde::{Deserialize, Deserializer, Serializer};

    pub fn serialize<S: Serializer>(key: &Secret, out: S) -> Result<S::Ok, S::Error> {
        out.serialize_str(&Zeroizing::new(crate::auth::b64(key.bytes())))
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(input: D) -> Result<Secret, D::Error> {
        let text = Zeroizing::new(String::deserialize(input)?);
        crate::auth::key32_from_b64(&text)
            .map(Secret::new)
            .map_err(serde::de::Error::custom)
    }
}

impl Secret {
    pub fn new(key: Key) -> Self {
        Self(Zeroizing::new(key))
    }

    /// A new private key, with the bits set that X25519 fixes.
    pub fn generate() -> Self {
        let mut key = crate::auth::random_bytes::<32>();
        key[0] &= 248;
        key[31] = key[31] & 127 | 64;
        Self::new(key)
    }

    pub fn bytes(&self) -> &Key {
        &self.0
    }

    /// The public key of this private key.
    pub fn public(&self) -> Result<Key> {
        PrivateKey::from_private_key(&X25519, self.bytes())
            .and_then(|key| Ok(key.compute_public_key()?))
            .ok()
            .and_then(|public| public.as_ref().try_into().ok())
            .ok_or_else(|| Error::internal("the WireGuard key has no public key"))
    }
}

#[derive(Debug)]
pub(crate) struct Device {
    /// All zero while no private key is set.
    pub public_key: Key,
    pub port: u16,
    pub peers: Vec<Peer>,
}

#[derive(Debug, Default)]
pub(crate) struct Peer {
    pub key: Key,
    pub preshared: Option<Secret>,
    pub endpoint: Option<SocketAddr>,
    pub allowed: Vec<IpNet>,
    /// Seconds, 0 for none.
    pub keepalive: u16,
    /// Unix seconds of the latest handshake, 0 for none.
    pub handshake: u64,
}

/// What to set of a peer. `None` leaves what the kernel holds.
#[derive(Default)]
pub(crate) struct Settings {
    pub endpoint: Option<SocketAddr>,
    pub allowed: Option<IpNet>,
    pub keepalive: Option<u16>,
    /// `Some(None)` takes the preshared key away.
    pub preshared: Option<Option<Secret>>,
}

impl Settings {
    pub fn is_empty(&self) -> bool {
        self.endpoint.is_none()
            && self.allowed.is_none()
            && self.keepalive.is_none()
            && self.preshared.is_none()
    }
}

pub(crate) enum Change {
    Remove(Key),
    Add(Key, Settings),
    /// Does nothing when the peer is gone.
    Update(Key, Settings),
}

// include/uapi/linux/wireguard.h
const GET_DEVICE: u8 = 0;
const SET_DEVICE: u8 = 1;
const DEVICE_NAME: u16 = 2;
const DEVICE_PRIVATE_KEY: u16 = 3;
const DEVICE_PUBLIC_KEY: u16 = 4;
const DEVICE_PORT: u16 = 6;
const DEVICE_PEERS: u16 = 8;
const PEER_KEY: u16 = 1;
const PEER_PRESHARED: u16 = 2;
const PEER_FLAGS: u16 = 3;
const PEER_ENDPOINT: u16 = 4;
const PEER_KEEPALIVE: u16 = 5;
const PEER_HANDSHAKE: u16 = 6;
const PEER_ALLOWED: u16 = 9;
const REMOVE_ME: u32 = 1;
const REPLACE_ALLOWED: u32 = 2;
const UPDATE_ONLY: u32 = 4;
const ALLOWED_FAMILY: u16 = 1;
const ALLOWED_ADDRESS: u16 = 2;
const ALLOWED_PREFIX: u16 = 3;

// include/uapi/linux/genetlink.h
const GET_FAMILY: u8 = 3;
const FAMILY_ID: u16 = 1;
const FAMILY_NAME: u16 = 2;

/// Peers in one message: about 170 bytes each, in an attribute of at most 64 KiB.
const BATCH: usize = 128;

/// `struct genlmsghdr`: command, version, padding.
fn request(command: u8) -> Message {
    Message::new(&[command, 1, 0, 0])
}

/// The attributes after `struct genlmsghdr`.
fn answered(payload: &[u8]) -> impl Iterator<Item = (u16, &[u8])> {
    attributes(payload.get(4..).unwrap_or_default())
}

/// The kernel numbers its generic families as they are loaded.
fn open() -> Result<(Socket, u16)> {
    let mut socket = Socket::open(libc::NETLINK_GENERIC)?;
    let named = request(GET_FAMILY).string(FAMILY_NAME, "wireguard");
    let what = "look up WireGuard in the kernel";
    let answer = match socket.call(what, libc::GENL_ID_CTRL as u16, 0, &named) {
        Ok(answer) => answer,
        Err(refused) if refused.errno == libc::ENOENT => {
            return Err(Error::unavailable("the kernel has no WireGuard"));
        }
        Err(refused) => return Err(refused.into()),
    };
    let family = answer
        .iter()
        .flat_map(|payload| answered(payload))
        .find(|(kind, _)| *kind == FAMILY_ID)
        .and_then(|(_, value)| u16_at(value, 0))
        .ok_or_else(|| Error::unavailable("the kernel does not number its WireGuard family"))?;
    Ok((socket, family))
}

/// Everything the device holds, but its private key.
pub(crate) fn read(dev: &str) -> Result<Device> {
    let (mut socket, family) = open()?;
    let named = request(GET_DEVICE).string(DEVICE_NAME, dev);
    let what = format!("read the WireGuard device {dev}");
    let mut answer = socket.call(&what, family, libc::NLM_F_DUMP, &named)?;
    let mut device = Device {
        public_key: [0; 32],
        port: 0,
        peers: Vec::new(),
    };
    for payload in &answer {
        for (kind, value) in answered(payload) {
            match kind {
                DEVICE_PUBLIC_KEY => device.public_key = key(value).unwrap_or_default(),
                DEVICE_PORT => device.port = u16_at(value, 0).unwrap_or(0),
                DEVICE_PEERS => {
                    for (_, peer) in attributes(value) {
                        add(&mut device.peers, parse_peer(peer)?);
                    }
                }
                _ => {}
            }
        }
    }
    answer.iter_mut().for_each(Zeroize::zeroize);
    Ok(device)
}

/// A peer whose blocks do not fit one message goes on in the next one, which repeats only its
/// key.
fn add(peers: &mut Vec<Peer>, peer: Peer) {
    match peers.last_mut() {
        Some(last) if last.key == peer.key => last.allowed.extend(peer.allowed),
        _ => peers.push(peer),
    }
}

fn key(value: &[u8]) -> Option<Key> {
    value.try_into().ok()
}

fn parse_peer(bytes: &[u8]) -> Result<Peer> {
    let mut peer = Peer::default();
    let mut named = false;
    for (kind, value) in attributes(bytes) {
        match kind {
            PEER_KEY => {
                peer.key = key(value).unwrap_or_default();
                named = true;
            }
            // All zero is how the kernel says that there is none.
            PEER_PRESHARED => {
                peer.preshared = key(value).filter(|k| *k != [0; 32]).map(Secret::new);
            }
            PEER_ENDPOINT => peer.endpoint = parse_endpoint(value),
            PEER_KEEPALIVE => peer.keepalive = u16_at(value, 0).unwrap_or(0),
            // `struct __kernel_timespec`: the seconds come first.
            PEER_HANDSHAKE => {
                peer.handshake = value
                    .get(..8)
                    .and_then(|seconds| seconds.try_into().ok())
                    .and_then(|seconds| i64::from_ne_bytes(seconds).try_into().ok())
                    .unwrap_or(0);
            }
            PEER_ALLOWED => peer
                .allowed
                .extend(attributes(value).filter_map(|(_, block)| parse_allowed(block))),
            _ => {}
        }
    }
    if named {
        Ok(peer)
    } else {
        Err(Error::unavailable(
            "the kernel lists a WireGuard peer without its key",
        ))
    }
}

fn parse_address(value: &[u8]) -> Option<IpAddr> {
    match value.len() {
        4 => Some(Ipv4Addr::from(<[u8; 4]>::try_from(value).ok()?).into()),
        16 => Some(Ipv6Addr::from(<[u8; 16]>::try_from(value).ok()?).into()),
        _ => None,
    }
}

fn parse_allowed(bytes: &[u8]) -> Option<IpNet> {
    let (mut address, mut prefix) = (None, None);
    for (kind, value) in attributes(bytes) {
        match kind {
            ALLOWED_ADDRESS => address = parse_address(value),
            ALLOWED_PREFIX => prefix = value.first().copied(),
            _ => {}
        }
    }
    IpNet::new(address?, prefix?).ok()
}

/// `struct sockaddr_in` or `sockaddr_in6`: the port in network order at 2, the address at 4
/// or 8.
fn parse_endpoint(value: &[u8]) -> Option<SocketAddr> {
    let port = u16::from_be_bytes(value.get(2..4)?.try_into().ok()?);
    let address = match libc::c_int::from(u16_at(value, 0)?) {
        libc::AF_INET => value.get(4..8)?,
        libc::AF_INET6 => value.get(8..24)?,
        _ => return None,
    };
    Some(SocketAddr::new(parse_address(address)?, port))
}

fn family_of(address: IpAddr) -> u16 {
    match address {
        IpAddr::V4(_) => libc::AF_INET as u16,
        IpAddr::V6(_) => libc::AF_INET6 as u16,
    }
}

fn octets(address: IpAddr) -> Vec<u8> {
    match address {
        IpAddr::V4(ip) => ip.octets().to_vec(),
        IpAddr::V6(ip) => ip.octets().to_vec(),
    }
}

fn endpoint_bytes(endpoint: SocketAddr) -> Vec<u8> {
    let mut out = family_of(endpoint.ip()).to_ne_bytes().to_vec();
    out.extend_from_slice(&endpoint.port().to_be_bytes());
    if endpoint.is_ipv6() {
        out.extend_from_slice(&[0; 4]); // flow label
    }
    out.extend_from_slice(&octets(endpoint.ip()));
    out.resize(if endpoint.is_ipv4() { 16 } else { 28 }, 0);
    out
}

/// Sets the private key and the listen port (0: the kernel picks one).
pub(crate) fn set_identity(dev: &str, private: &Secret, port: u16) -> Result<()> {
    let (mut socket, family) = open()?;
    let message = request(SET_DEVICE)
        .string(DEVICE_NAME, dev)
        .attr(DEVICE_PRIVATE_KEY, private.bytes())
        .attr(DEVICE_PORT, &port.to_ne_bytes());
    let what = format!("set the WireGuard key and port of {dev}");
    socket.call(&what, family, 0, &message)?;
    Ok(())
}

/// Applies `changes` in their order. None of them ends an open session of a peer that stays:
/// a preshared key counts from the next handshake on.
pub(crate) fn change_peers(dev: &str, changes: &[Change]) -> Result<()> {
    if changes.is_empty() {
        return Ok(());
    }
    let (mut socket, family) = open()?;
    let what = format!("change the WireGuard peers of {dev}");
    for batch in changes.chunks(BATCH) {
        let peers = batch.iter().fold(Message::new(&[]), |peers, change| {
            peers.nest(0, peer_message(change))
        });
        let message = request(SET_DEVICE)
            .string(DEVICE_NAME, dev)
            .nest(DEVICE_PEERS, peers);
        socket.call(&what, family, 0, &message)?;
    }
    Ok(())
}

fn peer_message(change: &Change) -> Message {
    let none = Settings::default();
    let (key, settings, mut flags) = match change {
        Change::Remove(key) => (key, &none, REMOVE_ME),
        Change::Add(key, settings) => (key, settings, 0),
        Change::Update(key, settings) => (key, settings, UPDATE_ONLY),
    };
    if settings.allowed.is_some() {
        flags |= REPLACE_ALLOWED;
    }
    let mut peer = Message::new(&[])
        .attr(PEER_KEY, key)
        .attr(PEER_FLAGS, &flags.to_ne_bytes());
    if let Some(preshared) = &settings.preshared {
        let key = preshared.as_ref().map_or(&[0; 32], Secret::bytes);
        peer = peer.attr(PEER_PRESHARED, key);
    }
    if let Some(endpoint) = settings.endpoint {
        peer = peer.attr(PEER_ENDPOINT, &endpoint_bytes(endpoint));
    }
    if let Some(seconds) = settings.keepalive {
        peer = peer.attr(PEER_KEEPALIVE, &seconds.to_ne_bytes());
    }
    if let Some(block) = settings.allowed {
        let block = Message::new(&[])
            .attr(ALLOWED_FAMILY, &family_of(block.addr()).to_ne_bytes())
            .attr(ALLOWED_ADDRESS, &octets(block.network()))
            .attr(ALLOWED_PREFIX, &[block.prefix_len()]);
        peer = peer.nest(PEER_ALLOWED, Message::new(&[]).nest(0, block));
    }
    peer
}
