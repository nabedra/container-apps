// Throwaway: one HTTP-01 and one TLS-ALPN-01 order with the libraries the product will use. curl carries the requests.
use aws_lc_rs::{digest, rand::SystemRandom, signature::*};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B};
use serde_json::{Value, json};
use std::{io::{Read, Write}, net::TcpListener, process::Command};
struct A { key: EcdsaKeyPair, jwk: Value, thumb: String, kid: Option<String>, nonce: Option<String>, dir: Value, bad: u32 }
fn curl(args: &[&str]) -> (u16, Vec<(String, String)>, Vec<u8>) {
    let o = Command::new("curl").args(["-sk", "-i", "--http1.1", "-A", "nca-spike"]).args(args).output().unwrap().stdout;
    let i = o.windows(4).position(|w| w == b"\r\n\r\n").unwrap();
    let head = String::from_utf8_lossy(&o[..i]).to_string(); let mut l = head.lines();
    let st = l.next().unwrap().split(' ').nth(1).unwrap().parse().unwrap();
    (st, l.filter_map(|l| l.split_once(": ").map(|(a, b)| (a.to_lowercase(), b.to_string()))).collect(), o[i + 4..].to_vec())
}
fn h<'a>(hs: &'a [(String, String)], n: &str) -> Option<&'a str> { hs.iter().find(|x| x.0 == n).map(|x| x.1.as_str()) }
impl A {
    fn post(&mut self, url: &str, payload: Option<Value>) -> (u16, Vec<(String, String)>, Vec<u8>) {
        loop {
            let nonce = self.nonce.take().unwrap_or_else(|| h(&curl(&["-I", self.dir["newNonce"].as_str().unwrap()]).1, "replay-nonce").unwrap().into());
            let mut p = json!({"alg": "ES256", "nonce": nonce, "url": url});
            match &self.kid { Some(k) => p["kid"] = json!(k), None => p["jwk"] = self.jwk.clone() }
            let p = B.encode(p.to_string()); let q = payload.as_ref().map(|v| B.encode(v.to_string())).unwrap_or_default();
            let sig = self.key.sign(&SystemRandom::new(), format!("{p}.{q}").as_bytes()).unwrap();
            let body = json!({"protected": p, "payload": q, "signature": B.encode(sig.as_ref())}).to_string();
            let r = curl(&["-H", "Content-Type: application/jose+json", "--data-binary", &body, url]);
            self.nonce = h(&r.1, "replay-nonce").map(Into::into);
            if r.0 == 400 && String::from_utf8_lossy(&r.2).contains("badNonce") { self.bad += 1; continue }
            return r;
        }
    }
    fn json(&mut self, url: &str, p: Option<Value>) -> Value { serde_json::from_slice(&self.post(url, p).2).unwrap() }
    fn until(&mut self, url: &str, ok: &[&str]) -> Value { loop { let o = self.json(url, None); if ok.contains(&o["status"].as_str().unwrap()) { return o } std::thread::sleep(std::time::Duration::from_millis(200)) } }
}
fn main() {
    let key = EcdsaKeyPair::generate(&ECDSA_P256_SHA256_FIXED_SIGNING).unwrap();
    let der = key.to_pkcs8v1().unwrap(); // what the state would hold, sealed
    println!("account key as PKCS#8: {} bytes", der.as_ref().len());
    let key = EcdsaKeyPair::from_pkcs8(&ECDSA_P256_SHA256_FIXED_SIGNING, der.as_ref()).unwrap();
    let pt = key.public_key().as_ref().to_vec(); assert_eq!((pt.len(), pt[0]), (65, 4));
    let (x, y) = (B.encode(&pt[1..33]), B.encode(&pt[33..]));
    let thumb = B.encode(digest::digest(&digest::SHA256, format!(r#"{{"crv":"P-256","kty":"EC","x":"{x}","y":"{y}"}}"#).as_bytes()));
    let dir: Value = serde_json::from_slice(&curl(&["https://10.97.128.2:14000/dir"]).2).unwrap();
    let mut a = A { key, jwk: json!({"crv":"P-256","kty":"EC","x":x,"y":y}), thumb, kid: None, nonce: None, dir, bad: 0 };
    let r = a.post(&a.dir["newAccount"].as_str().unwrap().to_string(), Some(json!({"termsOfServiceAgreed": true})));
    a.kid = h(&r.1, "location").map(Into::into); println!("account {} {:?}", r.0, a.kid.is_some());
    let name = "rust1.example.com"; let l = TcpListener::bind("10.97.128.1:5002").unwrap(); let th = a.thumb.clone();
    std::thread::spawn(move || for s in l.incoming() { let mut s = s.unwrap(); let mut b = [0; 4096]; let n = s.read(&mut b).unwrap();
        let t = String::from_utf8_lossy(&b[..n]); let t = t.split(' ').nth(1).unwrap_or("").rsplit('/').next().unwrap().to_string(); let v = format!("{t}.{th}");
        let _ = write!(s, "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{v}", v.len()); });
    let r = a.post(&a.dir["newOrder"].as_str().unwrap().to_string(), Some(json!({"identifiers":[{"type":"dns","value":name}]})));
    let url = h(&r.1, "location").unwrap().to_string(); let o: Value = serde_json::from_slice(&r.2).unwrap();
    let z = a.json(o["authorizations"][0].as_str().unwrap(), None);
    if z["status"] == "pending" { let c = z["challenges"].as_array().unwrap().iter().find(|c| c["type"] == "http-01").unwrap().clone(); a.json(c["url"].as_str().unwrap(), Some(json!({}))); }
    let o = a.until(&url, &["ready", "invalid"]); println!("order {}", o["status"]);
    let k = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).unwrap(); let k = rcgen::KeyPair::from_pem(&k.serialize_pem()).unwrap();
    let mut p = rcgen::CertificateParams::new(vec![name.to_string()]).unwrap(); p.distinguished_name = rcgen::DistinguishedName::new();
    let csr = p.serialize_request(&k).unwrap();
    a.json(o["finalize"].as_str().unwrap(), Some(json!({"csr": B.encode(csr.der())})));
    let o = a.until(&url, &["valid", "invalid"]); let pem = a.post(o["certificate"].as_str().unwrap(), None).2;
    let (_, pm) = x509_parser::pem::parse_x509_pem(&pem).unwrap(); let c = pm.parse_x509().unwrap();
    println!("certificate {} for {:?}, its key is ours: {}", c.raw_serial_as_string(), c.subject_alternative_name().unwrap().unwrap().value, c.public_key().subject_public_key.data.as_ref() == k.public_key_raw());
    let aki = c.extensions().iter().find_map(|e| match e.parsed_extension() { x509_parser::extensions::ParsedExtension::AuthorityKeyIdentifier(a) => a.key_identifier.as_ref().map(|k| k.0.to_vec()), _ => None }).unwrap();
    let id = format!("{}.{}", B.encode(aki), B.encode(c.raw_serial()));
    let r = curl(&[&format!("{}/{id}", a.dir["renewalInfo"].as_str().unwrap())]); println!("ARI {} {}", r.0, String::from_utf8_lossy(&r.2).replace('\n', ""));
    // the TLS-ALPN-01 certificate
    let mut p = rcgen::CertificateParams::new(vec![name.to_string()]).unwrap(); p.custom_extensions = vec![rcgen::CustomExtension::new_acme_identifier(digest::digest(&digest::SHA256, b"x").as_ref())];
    println!("alpn certificate {} bytes; badNonce {}", p.self_signed(&k).unwrap().der().len(), a.bad);
}
