//! 1.2.1 user-supplied certificates: upload and checks, selection and rendering, renewal and
//! removal, access and secrecy, expiry events (plans/1.2.1/implementation.md; records VCERT-001
//! to VCERT-005 of docs/testing/1.2.1/daemon/rubrics/certificates.csv).
//!
//! Every certificate is generated here with `rcgen` (a root, an intermediate and leaves). The
//! keys of the key-encoding matrix are fixed TEST-ONLY keys: `ring` cannot generate RSA keys, and
//! the SEC1, PKCS#1 and encrypted encodings are produced once with `openssl`.
//!
//! `// CONTRACT:` marks an assumption about an API the product does not show yet; each is listed
//! in the hand-over so it can be adjusted in one pass after integration.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use chrono::{TimeZone, Utc};
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::{
    ErrorCode,
    certificates::{parse::parse, select::select},
    machine::view::build_view,
    proxy::{self, LoadedCertificate},
    state::{RaftApplyEntry, StateStore},
    types::*,
};
use rcgen::{
    BasicConstraints, CertificateParams, DnType, IsCa, Issuer, KeyPair, KeyUsagePurpose,
    PublicKeyData, SanType, SubjectPublicKeyInfo, date_time_ymd,
};
use serde_json::{Value, json};
use std::net::{IpAddr, Ipv4Addr};
use support::v2::*;
use support::v2_auth::{find_needles, scan_tree};
use support::v3::{credential_v3, invite_v3, scoped_credential_v3, start_cluster_v3};
use support::{Admin, Cluster, LONG, SHORT, db, wait_until};

// ─────────────────────── fixed TEST-ONLY keys (never used outside this file) ───────────────────────

const KEY_PASSWORD: &str = "key-password";
const PFX_PASSWORD: &str = "pfx-password-9c41";
const EC_SEC1: &str = "-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIA0Et93OeyYna8iL1JpGrkKGihFXWtgNFSA8yLj0g05moAoGCCqGSM49\nAwEHoUQDQgAE2mY4zoMqJ5mPjowohw0EUw+m88av8N49j4Bm5+CxesYOaBgtJMjW\nb6XlZyhPNKJlreKGXLuXVRg6Tobf2NC0MQ==\n-----END EC PRIVATE KEY-----
";
const EC_PKCS8: &str = "-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgDQS33c57JidryIvU\nmkauQoaKEVda2A0VIDzIuPSDTmahRANCAATaZjjOgyonmY+OjCiHDQRTD6bzxq/w\n3j2PgGbn4LF6xg5oGC0kyNZvpeVnKE80omWt4oZcu5dVGDpOht/Y0LQx\n-----END PRIVATE KEY-----
";
const EC_ENC: &str = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIH0MF8GCSqGSIb3DQEFDTBSMDEGCSqGSIb3DQEFDDAkBBAH9yqlioo8CoXzl5bS\nebe8AgIIADAMBggqhkiG9w0CCQUAMB0GCWCGSAFlAwQBKgQQ8juBpL5gh6CdBRy0\n/7MwvASBkNRBp1cpmHPiGouGt0pYI8elLicqqOr7KsZ5f49pIbbCQwPiclaoVvqG\nbrIvU2CogdO+hdTBvWpOobjXpOf61faIEpTlMv/+SEN0BWPBsvXe9SZeHmM3ZAHx\nlBi29BCAGmcFmr1T5iqFacmIykUZc47fgJ7iuz6WUcITo/Tudm9DUTPjlUA8pb1i\n0UeDBNcdag==\n-----END ENCRYPTED PRIVATE KEY-----
";
const EC_LEGACY: &str = "-----BEGIN EC PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,066292F5DD3875E4E1541A20A047284A\n\ntJxj+LjPFT7NJE/GLVf9FH2wHM0OQi7Nx/Yj7KyzxmWTo8D4X/9P3iXF7XChs3mL\n63UdJ/dEWEMk5oIb5YPpayic9KD0K0DgS6zOytX1MOXhBs058SmPumrrmsHolrnA\n4t3DkRFjLRZSyfqeIJypoxsLpsHQTjKMyuHcoOJJ5dM=\n-----END EC PRIVATE KEY-----
";
const RSA_PKCS8: &str = "-----BEGIN PRIVATE KEY-----\nMIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQDsVY3BZQaA1jUn\nBVmYD5JnIILLSevqOZft6kaSh7ra4FBhMmq4hnKR5eZz6KI8+zMkgVMPs8GFfLnl\n2ipSWD68DK30n/7cRegxIn2dxtf1V6APD7k/b2yBNQyFAnyHDvWrFX7OeIjxRYzL\npr2NU9ZyFLpV1dMrT89KrXJz3hcm1D41ILLIaO0heX5t67oVh1Q+sDT07Pp9SXJu\nkG5HZta1HnN0oTJBriDutJKCSGXSURy6xslOIR/s1WNWrT2xL9XRvdgNDu2HSCvD\nFoZF5bNUUxp2hHYZKWHdxUI7Qs6RVkNTT+KzTjtNJVPLwNa29XtecyXzO4De/u3b\nW43kxhvJAgMBAAECggEACxvQYHVHs3meIPnq5q9gsdFA5J5SZP2VCx1WeN/BZDVk\nAdWVV5wWOY5lYTBfo98o3b/ocBYCdCxTLp8tGxbDyCIOcS+uEpuEmP6mieqFTyZx\nwxN5oSYzIvWj44Kk6NJGsOZ/QeQ/h5u9zPrG8SQuMcmQoqU82k3TkA6MES8wxmXf\nb/DHGRL7bXbaSKY+mnZpISM1USkqD9b9VIPl808+wyy9SNPW6Dx2eD5ucFaPAgYY\ndhE6XByw5u+EPubLFV1jwhFbiIcSwnNClrW7Sc+u6RG3xGm7aEUlQLR+1fMmG5nl\n7l5gGq6UEPpAMgTYFKJj3yTwfVaz4skKzdp3dvnS6wKBgQD6yZZzqytRarwnX+3f\nNkQkonPcfzM837O5oXiRW4gYB81PsgAtgJZuR7zGRIgkr8qrI8gf6d0dwJgjWgbu\nDab93I8I4iAvAAyBRr8vWL70vfJqpj5wBCC3UooEJHq/PCzG2hcY4ahWmOzjKRb4\n88QKqar90+j5ahlKECM6OylqFwKBgQDxPw/VAOVPjdRWzh/SwJibzpF9Ho04ZoZK\nxZhNV84eQKi76sHzFqiHq6vow8wGv3UTi3gfk/Z4ytlNlMRlUM6uiMPOI3HGQUIl\nENIAFGuJIYYOKqYF6nBgmCIkVNxqWgXqUGSAxCuLZ51Fhh0/PpqmDkIkMYGMBz+C\nOo5am0C1HwKBgQDzHXFIeGrp5nq4APrsJAMzMHj5DCZzoLjt/2aOIxlvkkCqPXiG\no90w00JhQhZo2jGybmGW7nN4YDgcLS4CoCF+f835Ypyoc3er6xVzpKiZQXo7gSWO\nGbJNhSpeka6crI0LyGgTqs4yBNW/8RlgBY/KdmhY4JE9GGmjrrk3vhqLyQKBgQDI\nKXKRYLTiVOMhQtTUoEf+vl2oWnkBms9BqsC7K2cxYqSdhiJ19w7NwnpYHlxiHOie\n1tFMIhAWGPhDjnOFPI6/8WnE11PHEs42wsX6mva+SLpZdrlZnzKucouhaWeYNilC\nSIGa9SjL+aRb0vLhTqgxrxLhxNGfxUPEYaFLPBVsMQKBgDNdAaX6Ugh84ZS8YHRQ\nuC6OJvg410SpdS7d3iWh4VQkUeDpX30iVy/mmo/adlWiUaA9rCph5xcC9s3d3e0n\nyl08PUy0A3kNqso8EeT4UNeFZuLZ5+VN3A9SNXtYIuC/iLAEBZWzCCa7bpPFIToK\nGNL/w7DNJIQf+Mm9qKa72Np6\n-----END PRIVATE KEY-----
";
const RSA_PKCS1: &str = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7FWNwWUGgNY1JwVZmA+SZyCCy0nr6jmX7epGkoe62uBQYTJq\nuIZykeXmc+iiPPszJIFTD7PBhXy55doqUlg+vAyt9J/+3EXoMSJ9ncbX9VegDw+5\nP29sgTUMhQJ8hw71qxV+zniI8UWMy6a9jVPWchS6VdXTK0/PSq1yc94XJtQ+NSCy\nyGjtIXl+beu6FYdUPrA09Oz6fUlybpBuR2bWtR5zdKEyQa4g7rSSgkhl0lEcusbJ\nTiEf7NVjVq09sS/V0b3YDQ7th0grwxaGReWzVFMadoR2GSlh3cVCO0LOkVZDU0/i\ns047TSVTy8DWtvV7XnMl8zuA3v7t21uN5MYbyQIDAQABAoIBAAsb0GB1R7N5niD5\n6uavYLHRQOSeUmT9lQsdVnjfwWQ1ZAHVlVecFjmOZWEwX6PfKN2/6HAWAnQsUy6f\nLRsWw8giDnEvrhKbhJj+ponqhU8mccMTeaEmMyL1o+OCpOjSRrDmf0HkP4ebvcz6\nxvEkLjHJkKKlPNpN05AOjBEvMMZl32/wxxkS+2122kimPpp2aSEjNVEpKg/W/VSD\n5fNPPsMsvUjT1ug8dng+bnBWjwIGGHYROlwcsObvhD7myxVdY8IRW4iHEsJzQpa1\nu0nPrukRt8Rpu2hFJUC0ftXzJhuZ5e5eYBqulBD6QDIE2BSiY98k8H1Ws+LJCs3a\nd3b50usCgYEA+smWc6srUWq8J1/t3zZEJKJz3H8zPN+zuaF4kVuIGAfNT7IALYCW\nbke8xkSIJK/KqyPIH+ndHcCYI1oG7g2m/dyPCOIgLwAMgUa/L1i+9L3yaqY+cAQg\nt1KKBCR6vzwsxtoXGOGoVpjs4ykW+PPECqmq/dPo+WoZShAjOjspahcCgYEA8T8P\n1QDlT43UVs4f0sCYm86RfR6NOGaGSsWYTVfOHkCou+rB8xaoh6ur6MPMBr91E4t4\nH5P2eMrZTZTEZVDOrojDziNxxkFCJRDSABRriSGGDiqmBepwYJgiJFTcaloF6lBk\ngMQri2edRYYdPz6apg5CJDGBjAc/gjqOWptAtR8CgYEA8x1xSHhq6eZ6uAD67CQD\nMzB4+Qwmc6C47f9mjiMZb5JAqj14hqPdMNNCYUIWaNoxsm5hlu5zeGA4HC0uAqAh\nfn/N+WKcqHN3q+sVc6SomUF6O4EljhmyTYUqXpGunKyNC8hoE6rOMgTVv/EZYAWP\nynZoWOCRPRhpo665N74ai8kCgYEAyClykWC04lTjIULU1KBH/r5dqFp5AZrPQarA\nuytnMWKknYYidfcOzcJ6WB5cYhzontbRTCIQFhj4Q45zhTyOv/FpxNdTxxLONsLF\n+pr2vki6WXa5WZ8yrnKLoWlnmDYpQkiBmvUoy/mkW9Ly4U6oMa8S4cTRn8VDxGGh\nSzwVbDECgYAzXQGl+lIIfOGUvGB0ULgujib4ONdEqXUu3d4loeFUJFHg6V99Ilcv\n5pqP2nZVolGgPawqYecXAvbN3d3tJ8pdPD1MtAN5DarKPBHk+FDXhWbi2eflTdwP\nUjV7WCLgv4iwBAWVswgmu26TxSE6ChjS/8OwzSSEH/jJvaimu9jaeg==\n-----END RSA PRIVATE KEY-----
";
const RSA_ENC: &str = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIFNTBfBgkqhkiG9w0BBQ0wUjAxBgkqhkiG9w0BBQwwJAQQ4u1lsvpV8A4PpmmH\nh1o3JAICCAAwDAYIKoZIhvcNAgkFADAdBglghkgBZQMEASoEEFeEX4XqNCTOKAP5\nHh8RqyAEggTQFUjk0d/OiCXjjfkjRirt7aS32/W2yHAxupdBHH+JDQmrK7EWoGdd\nH143JnSpLat3CjOlfYCtL+XgaGcOH/qem40VCicAG/gxLQn/Rim00hN10QwcV+8w\nuqvKpxgZ4vvP7q8vATNZFWzNQX5p7iMDXMtVguVKRpS1x1bKLx6k/ISHMuO9snAF\nmiZVCMrT4ffb+XU+B+h56DNMefvHI9aaM+m4ug1QNTGUaMhFtu4XAg684YMROzhe\nAQeShYXgFthusURsVjX87X9Utnz5mJr9CTUN/QC38xFosLqYbSFeiGgNrU4nxKQQ\n/twWr9FDsrMGVi6Pw7h7rRj9Ylx9s8W0XmbC/SgZGhceeYWaOelFJBIaJadtqi7Q\nXFrwfIQaMCN9ObVyIegWOl2Pv822JzjgjNyX1omZdkQpJktqfgWINzJYFmwB24RJ\n6KjWPR2M6tCwLBoiViVgzjueYm0M8iZXoKLu6iKDr9PcTmpFMN5Z3MNwNkDKan5l\n5EvD1i+uTGCef0vEfwW0UNeOC2tX0enh5QR7Opxq4nRxypsR5fmbb0orYn6DBeoW\n+NlW0ZJ03bBKG4gbUoI09zhrEmhms3EM21yBrVI0r1wBFvFTGugkN0ishNDIZP6t\nle66zocgsKmBTJFdLQfRJ1WaToGMjpR4+OVHRC4nDl4PVGMenMTUeMq1sN0YphTj\n4SInytwZ+vaLllUq08X8xhVuSZVQLHkRa6gJ15Fpe8VI2dylYKqrLjKrMKgFBnYP\nAiDH6uvjsrpioeXUdzi4QcKHcNWJOM+t0f90CkZI0mTB5Uow2o1stiHTdid2YIxP\n1BLvO3in8+x1h5/FYMZy8YBoc1b9GWX0xODwA2Q5vmBkCqoPb8mGCpp+nN7PClKF\nyS+Ibfffpgew2fxdA3kMjtCXGiHB4p+1dwexk550tB+ap/VtIzCQ0SGFemcdaosU\nqeTZQ748kX7XG93lj9aFhLW1muWGqaesjI/8zOIMt23KoDyH9XbXwLe/WKmPmyCt\nIOI+SOec6ZUTAEjw5TaAofCk8WaObO0X/+V3SEqimLXWYeNqD9mEwwSdpvi8rd5W\n2emK5DmuaNsC9NKBGIiAejN/CVdqAGduzBpAi6WZsuhuJ5ckpHtFENAxSwZKK07W\nvx9G66v+YIjxhBTDZsojIsvDFpqqpvZAsCLyo6DLGcSht5fJ4kCUQt6nMlEwIVVw\nmWFffQsui2dAvsD9PvJwXjVK8V8itTqwIFaxTKH1UYcj8X9/S1xAPVRvYua898+e\nNqpcymeTCTh1F+EGHPHabwXKHL3jJaOTaJMCBLHO9RbocbApyMNfi6Cb1oZvoeFD\nM7rN5IBb+wj51UGX1FnkCzByx3sVLM2AjGZYaZQ6jpZixD4p7TRA0OEw+I/EF30R\n9fNZLIOvEjdmZxDvXR5Ak0cd9jKWhCO6nOoHQzKs2XoGeXdIV5LXe15Zd0GMkr7e\ngmaASU7ULGZyfxrFHsXOLxifJMbOAJW/FE3zm2e2EEgQoo3vCM8zd6h9dRKk17PV\n6EwSUxKnRGkMcoazDx/jMqs/SQOPOa2bBbNjRJLACvQTKnzCdH9imYl8BnDe/fD6\nPh5qDWrohSqsnU4eKJPNE7NLIyD9/ghcOklkCLAWELso0Gsg0v0Ic2A=\n-----END ENCRYPTED PRIVATE KEY-----
";
const RSA1024: &str = "-----BEGIN PRIVATE KEY-----\nMIICdwIBADANBgkqhkiG9w0BAQEFAASCAmEwggJdAgEAAoGBAL8b5c5KDWhBved1\n7ClbCic3roKllxL+Aji9Q6uy1a+ZH21BS9L+2KA9lQ9hXRfUFd8BfLrzoFia6Jbu\ntgCDrx61O+pnCUYCvrQiX5eySYHp+nVFT7tV+HgdPtn/whYq6riAtsTfqklA2pYX\nN+7fml8rr9+SVHzj7n3XEXVg4B1BAgMBAAECgYEAp2++0RVqV7y5sHBNwBIGfEO5\nvrdr/HTV53ZTMryVoarLsQJzd2JW01YBIh+Q246yttbrvDQ1eUwHmi19AkhdhUtR\nC+nGnw1gvw1FDFwCEI1G+0fgKSeAYbWnMY2XNai6jfgyTgaF91bGQOYD5dAN6hlp\nrIJx+xUUbtL22gVbHAECQQDjhlz6vHsjhXMmlNsihZqDOkLd2GVRuo52MoyujswN\n/kbp/ZCFTSwPmFNO8mwf/mY6aTsGUCAyGeYyD1YI/nFhAkEA1wbPquTwIHcRgoan\nNbUAUpZWo39Nmbs/ckhdit8buj09vPCqrBZVDJFMHx+FYRGnFE++KQTywKlS0CwK\nd8bX4QJANr+sPAGCuAdysAP9vw7bIVyxnmRl7QaxJSwAwjhGTc+0DLYhQpJRWedT\nlJms/v3eZ4vO0jQRqzykMcOS9lMTwQJAdIcga4B+EVn1h0LpwtVAQ4FtmlUW/MTY\n8Vn+N5AJOriNiKL0GyZPGOx00DkI0z35yawdZaVk2LvqQR5c3eRIgQJBALl76RZT\nq9JHwDBDxk/4IyEeHCIn1Dji2gQShlgTa4XxGnOMtu2Dgyw3wDLbRdr4OrK9MUg5\nzoTlsZg1AA6vYbI=\n-----END PRIVATE KEY-----
";

// ───────────────────────────────────── fixtures ─────────────────────────────────────

/// The public key of `RSA1024` (`openssl pkey -pubout`).
const RSA1024_PUBLIC: &str = "-----BEGIN PUBLIC KEY-----\nMIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC/G+XOSg1oQb3ndewpWwonN66C\npZcS/gI4vUOrstWvmR9tQUvS/tigPZUPYV0X1BXfAXy686BYmuiW7rYAg68etTvq\nZwlGAr60Il+XskmB6fp1RU+7Vfh4HT7Z/8IWKuq4gLbE36pJQNqWFzfu35pfK6/f\nklR84+591xF1YOAdQQIDAQAB\n-----END PUBLIC KEY-----\n";

const DAY: Millis = 86_400_000;
const ISSUER_ORG: &str = "NCA Test Issuing Org";
/// The intermediate's common name: the incomplete-chain message names the missing issuer's
/// common name, else its organization.
const ISSUER_CN: &str = "NCA Test Intermediate";

/// 2026-12-13 00:00 UTC: the `now` handed to `parse` in the pure tests.
fn parse_now() -> Millis {
    Utc.with_ymd_and_hms(2026, 12, 13, 0, 0, 0)
        .unwrap()
        .timestamp_millis()
}

fn year_ms(year: i32) -> Millis {
    Utc.with_ymd_and_hms(year, 1, 1, 0, 0, 0)
        .unwrap()
        .timestamp_millis()
}

struct Pki {
    root_pem: String,
    inter_pem: String,
    inter_der: Vec<u8>,
    inter: Issuer<'static, KeyPair>,
}

fn pki() -> Pki {
    let root_key = KeyPair::generate().unwrap();
    let mut root_params = CertificateParams::new(Vec::<String>::new()).unwrap();
    root_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    root_params.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
    root_params
        .distinguished_name
        .push(DnType::OrganizationName, "NCA Test Root Org");
    root_params
        .distinguished_name
        .push(DnType::CommonName, "NCA Test Root");
    root_params.not_before = date_time_ymd(2020, 1, 1);
    root_params.not_after = date_time_ymd(2090, 1, 1);
    let root = root_params.self_signed(&root_key).unwrap();
    let root_issuer = Issuer::new(root_params, root_key);

    let inter_key = KeyPair::generate().unwrap();
    let mut inter_params = CertificateParams::new(Vec::<String>::new()).unwrap();
    inter_params.is_ca = IsCa::Ca(BasicConstraints::Constrained(0));
    inter_params.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
    inter_params
        .distinguished_name
        .push(DnType::OrganizationName, ISSUER_ORG);
    inter_params
        .distinguished_name
        .push(DnType::CommonName, ISSUER_CN);
    inter_params.not_before = date_time_ymd(2020, 1, 1);
    inter_params.not_after = date_time_ymd(2090, 1, 1);
    let inter = inter_params.signed_by(&inter_key, &root_issuer).unwrap();
    Pki {
        root_pem: root.pem(),
        inter_pem: inter.pem(),
        inter_der: inter.der().to_vec(),
        inter: Issuer::new(inter_params, inter_key),
    }
}

struct Leaf {
    pem: String,
    der: Vec<u8>,
}

impl Leaf {
    /// 12 lowercase hex characters of SHA-256 over the leaf DER.
    fn id(&self) -> String {
        hex::encode(&ring::digest::digest(&ring::digest::SHA256, &self.der).as_ref()[..6])
    }
}

/// A leaf for `names` issued by the test intermediate, valid from the start of `from` to the
/// start of `to`.
fn leaf_for(pki: &Pki, names: &[&str], key: &impl PublicKeyData, from: i32, to: i32) -> Leaf {
    let mut params =
        CertificateParams::new(names.iter().map(|n| n.to_string()).collect::<Vec<_>>()).unwrap();
    params
        .distinguished_name
        .push(DnType::CommonName, names.first().copied().unwrap_or("leaf"));
    params.is_ca = IsCa::NoCa;
    params.not_before = date_time_ymd(from, 1, 1);
    params.not_after = date_time_ymd(to, 1, 1);
    let cert = params.signed_by(key, &pki.inter).unwrap();
    Leaf {
        pem: cert.pem(),
        der: cert.der().to_vec(),
    }
}

/// A leaf valid for the whole life of the test host's clock.
fn leaf(pki: &Pki, names: &[&str], key: &impl PublicKeyData) -> Leaf {
    leaf_for(pki, names, key, 2020, 2060)
}

fn key_of(pem: &str) -> KeyPair {
    KeyPair::from_pem(pem).unwrap()
}

fn pem_der(pem: &str, label: &str) -> Vec<u8> {
    let begin = format!("-----BEGIN {label}-----");
    let end = format!("-----END {label}-----");
    let body = pem
        .split(&begin)
        .nth(1)
        .unwrap()
        .split(&end)
        .next()
        .unwrap();
    let body: String = body.chars().filter(|c| !c.is_whitespace()).collect();
    B64.decode(body).unwrap()
}

fn b64_body(pem: &str, label: &str) -> String {
    B64.encode(pem_der(pem, label))
}

fn pfx(key_pkcs8_der: &[u8], chain: &[&[u8]], password: &str) -> Vec<u8> {
    use p12_keystore::{Certificate, KeyStore, KeyStoreEntry, PrivateKey, PrivateKeyChain};
    let certs: Vec<Certificate> = chain
        .iter()
        .map(|der| Certificate::from_der(der).unwrap())
        .collect();
    let key = PrivateKey::from_der(key_pkcs8_der).unwrap();
    let mut store = KeyStore::new();
    store.add_entry(
        "leaf",
        KeyStoreEntry::PrivateKeyChain(PrivateKeyChain::new(vec![1u8, 2, 3, 4], key, certs)),
    );
    store.writer(password).write().unwrap()
}

fn certificate_blocks(pem: &str) -> Vec<Vec<u8>> {
    pem.split("-----BEGIN CERTIFICATE-----")
        .skip(1)
        .map(|part| pem_der(&format!("-----BEGIN CERTIFICATE-----{part}"), "CERTIFICATE"))
        .collect()
}

fn is_self_signed(der: &[u8]) -> bool {
    let (_, cert) = x509_parser::parse_x509_certificate(der).unwrap();
    cert.subject().as_raw() == cert.issuer().as_raw()
}

fn bytes(s: &str) -> Vec<u8> {
    s.as_bytes().to_vec()
}

// ───────────────────────────── 1. accepts_every_format ─────────────────────────────

/// One key pair, every accepted file form, every key encoding: the same `id`, `domains`,
/// `issuer`, `key_type` and dates; a private chain with its self-signed root among the files is
/// accepted and the stored chain holds no self-signed certificate (VCERT-001).
#[test]
fn accepts_every_format() {
    let pki = pki();
    let names = ["mapfre.es", "*.mapfre.es", "MAPFRE.es"];
    struct Pair {
        key_type: &'static str,
        plain: &'static str,
        encodings: Vec<(&'static str, &'static str, Option<&'static str>)>,
    }
    let pairs = [
        Pair {
            key_type: "ecdsa-p256",
            plain: EC_PKCS8,
            encodings: vec![
                ("pkcs8", EC_PKCS8, None),
                ("sec1", EC_SEC1, None),
                ("encrypted pkcs8", EC_ENC, Some(KEY_PASSWORD)),
            ],
        },
        Pair {
            key_type: "rsa-2048",
            plain: RSA_PKCS8,
            encodings: vec![
                ("pkcs8", RSA_PKCS8, None),
                ("pkcs1", RSA_PKCS1, None),
                ("encrypted pkcs8", RSA_ENC, Some(KEY_PASSWORD)),
            ],
        },
    ];
    for pair in &pairs {
        let leaf = leaf(&pki, &names, &key_of(pair.plain));
        let fullchain = format!("{}{}", leaf.pem, pki.inter_pem);
        let mut reference: Option<CertificateMeta> = None;
        let mut check = |label: &str, files: Vec<Vec<u8>>, password: Option<&str>| {
            let parsed = parse(&files, password, parse_now())
                .unwrap_or_else(|e| panic!("{} / {label}: refused: {e}", pair.key_type));
            let meta = parsed.meta.clone();
            assert_eq!(meta.id, leaf.id(), "{} / {label}: id", pair.key_type);
            assert_eq!(
                meta.domains,
                vec!["*.mapfre.es".to_string(), "mapfre.es".to_string()],
                "{} / {label}: domains are lowercased, deduplicated and sorted",
                pair.key_type
            );
            assert_eq!(meta.issuer, ISSUER_ORG, "{} / {label}", pair.key_type);
            assert_eq!(meta.key_type, pair.key_type, "{label}");
            assert_eq!(
                meta.not_before,
                year_ms(2020),
                "{} / {label}",
                pair.key_type
            );
            assert_eq!(meta.not_after, year_ms(2060), "{} / {label}", pair.key_type);
            let chain = certificate_blocks(&parsed.chain_pem);
            assert_eq!(
                chain,
                vec![leaf.der.clone(), pki.inter_der.clone()],
                "{} / {label}: leaf first, then the intermediate",
                pair.key_type
            );
            assert!(
                chain.iter().all(|der| !is_self_signed(der)),
                "{} / {label}: the stored chain holds a self-signed certificate",
                pair.key_type
            );
            assert!(
                parsed
                    .key_pkcs8_pem
                    .starts_with("-----BEGIN PRIVATE KEY-----"),
                "{} / {label}: the key is stored as unencrypted PKCS#8",
                pair.key_type
            );
            match &reference {
                None => reference = Some(meta),
                Some(first) => {
                    assert_eq!(
                        (&first.id, &first.domains, &first.issuer, &first.key_type),
                        (&meta.id, &meta.domains, &meta.issuer, &meta.key_type),
                        "{} / {label}",
                        pair.key_type
                    );
                    assert_eq!(
                        (first.not_before, first.not_after),
                        (meta.not_before, meta.not_after),
                        "{} / {label}",
                        pair.key_type
                    );
                }
            }
        };
        for (encoding, key_pem, password) in &pair.encodings {
            // CONTRACT: a leaf issued by a private intermediate passes only with that intermediate
            // present, so the "certificate and key in two files" row carries the chain in the
            // certificate file (the usual `fullchain.pem`).
            check(
                &format!("two PEM files, {encoding}"),
                vec![bytes(&fullchain), bytes(key_pem)],
                *password,
            );
            check(
                &format!("certificate, chain and key files, {encoding}"),
                vec![bytes(&leaf.pem), bytes(&pki.inter_pem), bytes(key_pem)],
                *password,
            );
            check(
                &format!("key first, any order, {encoding}"),
                vec![bytes(key_pem), bytes(&pki.inter_pem), bytes(&leaf.pem)],
                *password,
            );
            check(
                &format!("one combined PEM, {encoding}"),
                vec![bytes(&format!("{fullchain}{key_pem}"))],
                *password,
            );
            check(
                &format!("DER certificate and chain with a key, {encoding}"),
                vec![leaf.der.clone(), pki.inter_der.clone(), bytes(key_pem)],
                *password,
            );
            check(
                &format!("private chain with its self-signed root among the files, {encoding}"),
                vec![
                    bytes(key_pem),
                    bytes(&pki.root_pem),
                    bytes(&leaf.pem),
                    bytes(&pki.inter_pem),
                ],
                *password,
            );
        }
        let key_der = pem_der(pair.plain, "PRIVATE KEY");
        check(
            "PFX with a password",
            vec![pfx(
                &key_der,
                &[leaf.der.as_slice(), pki.inter_der.as_slice()],
                PFX_PASSWORD,
            )],
            Some(PFX_PASSWORD),
        );
        check(
            "DER key with DER certificates",
            vec![leaf.der.clone(), pki.inter_der.clone(), key_der.clone()],
            None,
        );
    }
}

// ───────────────────────────────────── cluster helpers ─────────────────────────────────────

fn v3<'a>(api: &'a V2, method: &str, path: &str) -> Call<'a> {
    api.call(method, path).version("3")
}

/// A cluster whose nodes are voters; `ingress[i]` marks node `i` as an ingress machine. It is
/// started on the v3 API (`support::v3`): the daemon of this base refuses every `/v2` path, which
/// the v2-era `Cluster::init`, `join` and `wait_serving` use.
async fn cluster_of(test_id: u8, ingress: &[bool]) -> (Cluster, V2) {
    let cluster = start_cluster_v3(test_id, ingress).await;
    let key = admin_credential(&cluster);
    let api = V2::node_tls(&cluster, 0, Some(&key));
    (cluster, api)
}

async fn add(api: &V2, files: &[Vec<u8>], password: Option<&str>) -> Resp {
    let mut body = json!({"files": files.iter().map(|f| B64.encode(f)).collect::<Vec<_>>()});
    if let Some(password) = password {
        body["password"] = json!(password);
    }
    v3(api, "POST", "/v3/certificates").json(body).send().await
}

async fn list(api: &V2) -> Vec<Value> {
    let mut items = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let mut call = v3(api, "GET", "/v3/certificates").query("limit", "100");
        if let Some(token) = &token {
            call = call.query("page_token", token);
        }
        let page = call.send().await.ok();
        items.extend(page["items"].as_array().cloned().unwrap_or_default());
        match page["next_page_token"].as_str() {
            Some(next) if !next.is_empty() => token = Some(next.to_string()),
            _ => return items,
        }
    }
}

async fn ids(api: &V2) -> Vec<String> {
    let mut ids: Vec<String> = list(api)
        .await
        .iter()
        .map(|c| c["id"].as_str().unwrap().to_string())
        .collect();
    ids.sort();
    ids
}

async fn certificate_events(api: &V2) -> Vec<Value> {
    let page = v3(api, "GET", "/v3/events")
        .queries(&[
            ("cursor", "0"),
            ("types", "certificate.*"),
            ("limit", "1000"),
        ])
        .send()
        .await
        .ok();
    page["items"].as_array().cloned().unwrap_or_default()
}

async fn deploy_app(api: &V2, id: &str, routes: Value) -> Resp {
    let spec = json!({
        "id": id, "image": "fixtures/web:1", "port": 8080,
        "reserved_cpu": 0.1, "reserved_memory": 32 * 1024 * 1024,
        "routes": routes,
    });
    v3(api, "POST", "/v3/deploy")
        .json(json!({"resources": [{"kind": "app", "spec": spec}]}))
        .send()
        .await
}

fn route(domain: &str, https: Value) -> Value {
    json!({"domain": domain, "path": "/", "https": https})
}

fn error_of(resp: &Resp, status: u16, code: &str) -> ApiErr {
    resp.expect_error(status, code)
}

// ───────────────────────────── 2. rejects_bad_input ─────────────────────────────

/// One input per row of the checks table, refused as `invalid` with the message and path of the
/// table, nothing stored, and a valid upload after each refusal succeeds (VCERT-001).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rejects_bad_input() {
    let pki = pki();
    let ec = key_of(EC_PKCS8);
    let good = leaf(&pki, &["good.example.com"], &ec);
    let good_files = vec![bytes(&good.pem), bytes(&pki.inter_pem), bytes(EC_PKCS8)];
    let other_key = KeyPair::generate().unwrap();
    let other_leaf = leaf(&pki, &["other.example.com"], &other_key);
    let mismatch = leaf(&pki, &["mismatch.example.com"], &other_key);
    let expired = leaf_for(&pki, &["expired.example.com"], &ec, 2020, 2021);
    let future = leaf_for(&pki, &["future.example.com"], &ec, 2090, 2095);
    let no_names = {
        let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
        params
            .subject_alt_names
            .push(SanType::IpAddress(IpAddr::V4(Ipv4Addr::new(10, 0, 0, 1))));
        params
            .distinguished_name
            .push(DnType::CommonName, "only-a-common-name.example.com");
        params.not_before = date_time_ymd(2020, 1, 1);
        params.not_after = date_time_ymd(2060, 1, 1);
        let cert = params.signed_by(&ec, &pki.inter).unwrap();
        Leaf {
            pem: cert.pem(),
            der: cert.der().to_vec(),
        }
    };
    // `ring` (so `rcgen::KeyPair`) refuses RSA under 2048 bits: issue the leaf for the public key.
    let weak_key = SubjectPublicKeyInfo::from_pem(RSA1024_PUBLIC).unwrap();
    let weak = leaf(&pki, &["weak.example.com"], &weak_key);

    struct Case {
        row: &'static str,
        files: Vec<Vec<u8>>,
        password: Option<&'static str>,
        message: String,
        path: Option<&'static str>,
    }
    let cases = vec![
        Case {
            row: "no certificate",
            files: vec![bytes(EC_PKCS8)],
            password: None,
            message: "no certificate found in the files".into(),
            path: None,
        },
        Case {
            row: "no key",
            files: vec![bytes(&good.pem), bytes(&pki.inter_pem)],
            password: None,
            message: "no private key found: a certificate needs the key it was requested with"
                .into(),
            path: None,
        },
        Case {
            row: "two leaf certificates",
            files: vec![
                bytes(&good.pem),
                bytes(&other_leaf.pem),
                bytes(&pki.inter_pem),
                bytes(EC_PKCS8),
                bytes(RSA_PKCS8),
            ],
            password: None,
            message: "the files hold 2 certificates for different names: add them one at a time"
                .into(),
            path: None,
        },
        Case {
            row: "the key does not belong to the leaf",
            files: vec![bytes(&mismatch.pem), bytes(&pki.inter_pem), bytes(EC_PKCS8)],
            password: None,
            message: "the private key does not match the certificate for mismatch.example.com"
                .into(),
            path: None,
        },
        Case {
            row: "encrypted, no password",
            files: vec![bytes(&good.pem), bytes(&pki.inter_pem), bytes(EC_ENC)],
            password: None,
            // CONTRACT: the daemon receives no file names; messages that name a file say `file <n>`
            // with n counted from 1 in the order sent.
            message: "file 3 is encrypted: a password is required".into(),
            path: Some("password"),
        },
        Case {
            row: "wrong password",
            files: vec![bytes(&good.pem), bytes(&pki.inter_pem), bytes(EC_ENC)],
            password: Some("not-the-password"),
            message: "wrong password for file 3".into(),
            path: Some("password"),
        },
        Case {
            row: "incomplete chain",
            files: vec![bytes(&good.pem), bytes(EC_PKCS8)],
            password: None,
            message: format!(
                "the chain is incomplete: missing the certificate of \"{ISSUER_CN}\". Ask your CA for the full chain file"
            ),
            path: None,
        },
        Case {
            row: "expired",
            files: vec![bytes(&expired.pem), bytes(&pki.inter_pem), bytes(EC_PKCS8)],
            password: None,
            // CONTRACT: `<date>` is rendered as an ISO date (YYYY-MM-DD).
            message: "the certificate expired on 2021-01-01".into(),
            path: None,
        },
        Case {
            row: "not yet valid",
            files: vec![bytes(&future.pem), bytes(&pki.inter_pem), bytes(EC_PKCS8)],
            password: None,
            message: "the certificate is not valid until 2090-01-01".into(),
            path: None,
        },
        Case {
            row: "no DNS names",
            files: vec![bytes(&no_names.pem), bytes(&pki.inter_pem), bytes(EC_PKCS8)],
            password: None,
            message: "the certificate covers no domain names".into(),
            path: None,
        },
        Case {
            row: "RSA under 2048 bits",
            files: vec![bytes(&weak.pem), bytes(&pki.inter_pem), bytes(RSA1024)],
            password: None,
            // CONTRACT: `<type>` of a 1024-bit RSA key is `rsa-1024`.
            message: "unsupported key: rsa-1024".into(),
            path: None,
        },
        Case {
            row: "legacy OpenSSL-encrypted PEM key",
            files: vec![bytes(&good.pem), bytes(&pki.inter_pem), bytes(EC_LEGACY)],
            password: Some(KEY_PASSWORD),
            message:
                "this key uses legacy OpenSSL encryption: convert it with \"openssl pkcs8 -topk8\""
                    .into(),
            path: None,
        },
    ];

    let (cluster, api) = cluster_of(240, &[true]).await;
    let mut stored = ids(&api).await;
    assert!(stored.is_empty(), "a new cluster stores no certificate");
    for case in &cases {
        let resp = add(&api, &case.files, case.password).await;
        let error = error_of(&resp, 400, "invalid");
        assert_eq!(error.message, case.message, "{}: message", case.row);
        assert_eq!(error.path.as_deref(), case.path, "{}: path", case.row);
        assert_eq!(
            ids(&api).await,
            stored,
            "{}: a refusal stored something",
            case.row
        );
        assert!(
            !resp.text().contains(KEY_PASSWORD) && !resp.text().contains("not-the-password"),
            "{}: the answer echoes a password",
            case.row
        );
        // Control: a valid upload after the refusal succeeds (201 the first time, 200 after).
        let control = add(&api, &good_files, None).await;
        let expected = if stored.is_empty() { 201 } else { 200 };
        assert_eq!(
            control.status,
            expected,
            "{}: control: {}",
            case.row,
            control.summary()
        );
        assert_eq!(
            control.json["id"],
            json!(good.id()),
            "{}: control id",
            case.row
        );
        stored = vec![good.id()];
        assert_eq!(ids(&api).await, stored, "{}: after the control", case.row);
    }
    cluster_shutdown(cluster).await;
}

async fn cluster_shutdown(mut cluster: Cluster) {
    cluster.shutdown_all().await;
}

// ───────────────────────────── 3. selection_and_render ─────────────────────────────

fn meta(id: &str, domains: &[&str], not_after: Millis) -> CertificateMeta {
    CertificateMeta {
        id: id.into(),
        domains: domains.iter().map(|d| d.to_string()).collect(),
        issuer: "issuer".into(),
        key_type: "ecdsa-p256".into(),
        not_before: year_ms(2020),
        not_after,
        created_at: year_ms(2020),
    }
}

fn picked(domain: &str, stored: &[CertificateMeta]) -> Option<String> {
    select(domain, stored).map(|m| m.id.clone())
}

fn resolved(domain: &str, https: Https, certificate: Option<&str>) -> ResolvedRoute {
    ResolvedRoute {
        app: "web".into(),
        name: domain.replace('.', "-"),
        domain: domain.into(),
        path: "/".into(),
        https,
        port: 8080,
        upstreams: vec!["10.0.0.2:8080".parse().unwrap()],
        certificate: certificate.map(str::to_string),
    }
}

async fn node_view(cluster: &Cluster, node: usize) -> Option<View> {
    let state = cluster.nodes[node].cluster().group_state()?;
    build_view(state, cluster.nodes[node].id()).ok()
}

async fn view_certificate_ids(cluster: &Cluster, node: usize) -> Vec<String> {
    let mut ids: Vec<String> = node_view(cluster, node)
        .await
        .map(|v| v.certificates.iter().map(|c| c.id.clone()).collect())
        .unwrap_or_default();
    ids.sort();
    ids
}

/// The rule of `select`, the `routes` of reads, the view and the proxy input of a real cluster,
/// and the rendered Caddy configuration (VCERT-002).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn selection_and_render() {
    // ── the one selection rule ──
    let year = year_ms;
    let wild = meta(
        "bbbbbbbbbbbb",
        &["*.example.com", "example.com"],
        year(2050),
    );
    let exact_early = meta("cccccccccccc", &["a.example.com"], year(2040));
    assert_eq!(
        picked("a.example.com", &[wild.clone(), exact_early.clone()]).as_deref(),
        Some("cccccccccccc"),
        "an exact name beats a wildcard even when it expires earlier"
    );
    assert_eq!(
        picked("a.example.com", &[exact_early.clone(), wild.clone()]).as_deref(),
        Some("cccccccccccc"),
        "the order of the stored set does not matter"
    );
    let wild_late = meta("dddddddddddd", &["*.example.com"], year(2055));
    assert_eq!(
        picked("b.example.com", &[wild.clone(), wild_late.clone()]).as_deref(),
        Some("dddddddddddd"),
        "among wildcards the later not_after wins"
    );
    let exact_late = meta("eeeeeeeeeeee", &["a.example.com"], year(2045));
    assert_eq!(
        picked("a.example.com", &[exact_early.clone(), exact_late.clone()]).as_deref(),
        Some("eeeeeeeeeeee"),
        "among exact names the later not_after wins"
    );
    let tie_small = meta("111111111111", &["x.example.com"], year(2050));
    let tie_big = meta(
        "999999999999",
        &["x.example.com", "y.example.com"],
        year(2050),
    );
    assert_eq!(
        picked("x.example.com", &[tie_big.clone(), tie_small.clone()]).as_deref(),
        Some("111111111111"),
        "a tie on not_after goes to the smaller id"
    );
    let only_wild = [meta("aaaaaaaaaaaa", &["*.example.com"], year(2050))];
    assert_eq!(
        picked("a.example.com", &only_wild).as_deref(),
        Some("aaaaaaaaaaaa")
    );
    assert_eq!(
        picked("example.com", &only_wild),
        None,
        "a wildcard does not cover the apex"
    );
    assert_eq!(
        picked("a.b.example.com", &only_wild),
        None,
        "a wildcard covers one label only"
    );
    assert_eq!(
        picked("other.org", &only_wild),
        None,
        "an uncovered domain stays on ACME"
    );
    assert_eq!(picked("a.example.com", &[]), None);
    let deep = [meta("aaaaaaaaaaaa", &["a.b.example.com"], year(2050))];
    assert_eq!(
        picked("a.b.example.com", &deep).as_deref(),
        Some("aaaaaaaaaaaa")
    );

    // ── a cluster: node 0 is an ingress machine, node 1 is not ──
    let pki = pki();
    let ec = key_of(EC_PKCS8);
    let wildcard = leaf(&pki, &["*.mapfre.es", "mapfre.es"], &ec);
    let unrelated_key = KeyPair::generate().unwrap();
    let unrelated = leaf(&pki, &["unused.example.org"], &unrelated_key);
    let exact_key = KeyPair::generate().unwrap();
    let exact = leaf_for(&pki, &["portal.mapfre.es"], &exact_key, 2020, 2040);
    let (cluster, api) = cluster_of(241, &[true, false]).await;
    let routes = json!([
        route("portal.mapfre.es", json!(true)),
        route("a.b.mapfre.es", json!(true)),
        route("internal.mapfre.es", json!("internal")),
        route("plain.mapfre.es", json!(false)),
        route("other.example.net", json!(true)),
    ]);
    deploy_app(&api, "sel", routes).await.ok();
    for (leaf, key) in [(&wildcard, EC_PKCS8), (&unrelated, "")] {
        let key_pem = if key.is_empty() {
            unrelated_key.serialize_pem()
        } else {
            key.to_string()
        };
        add(
            &api,
            &[bytes(&leaf.pem), bytes(&pki.inter_pem), bytes(&key_pem)],
            None,
        )
        .await
        .ok();
    }
    let routes_of = |items: &[Value], id: &str| -> Vec<String> {
        items
            .iter()
            .find(|c| c["id"] == json!(id))
            .map(|c| {
                c["routes"]
                    .as_array()
                    .unwrap_or(&Vec::new())
                    .iter()
                    .map(|r| r.as_str().unwrap().to_string())
                    .collect()
            })
            .unwrap_or_else(|| panic!("certificate {id} is not listed"))
    };
    let items = list(&api).await;
    assert_eq!(
        routes_of(&items, &wildcard.id()),
        vec!["portal.mapfre.es/".to_string()],
        "routes on reads: the exact name under the wildcard only; two labels, internal, plain and uncovered routes are not served with it"
    );
    assert!(routes_of(&items, &unrelated.id()).is_empty());
    let one = v3(&api, "GET", &format!("/v3/certificates/{}", wildcard.id()))
        .send()
        .await
        .ok();
    assert_eq!(one["routes"], json!(["portal.mapfre.es/"]));

    // The ingress machine's proxy input, and the view.
    let proxy_certificate = |domain: &str| {
        cluster.nodes[0]
            .proxy
            .last_routes()
            .into_iter()
            .find(|r| r.domain == domain)
            .map(|r| r.certificate)
    };
    wait_until(
        LONG,
        "the ingress proxy loads portal.mapfre.es with the wildcard",
        || async {
            (proxy_certificate("portal.mapfre.es") == Some(Some(wildcard.id()))).then_some(())
        },
    )
    .await;
    for domain in [
        "a.b.mapfre.es",
        "internal.mapfre.es",
        "plain.mapfre.es",
        "other.example.net",
    ] {
        assert_ne!(
            proxy_certificate(domain),
            Some(Some(wildcard.id())),
            "{domain} must not use the wildcard"
        );
        if let Some(certificate) = proxy_certificate(domain) {
            assert_eq!(certificate, None, "{domain} uses no stored certificate");
        }
    }
    wait_until(
        SHORT,
        "the ingress view carries the selected certificate",
        || async { (view_certificate_ids(&cluster, 0).await == vec![wildcard.id()]).then_some(()) },
    )
    .await;
    assert!(
        view_certificate_ids(&cluster, 1).await.is_empty(),
        "a machine that is not ingress receives no certificate"
    );
    let view = node_view(&cluster, 0).await.unwrap();
    assert_eq!(
        view.certificates[0].domains,
        vec!["*.mapfre.es".to_string(), "mapfre.es".to_string()]
    );
    assert_eq!(
        view.certificates[0].chain,
        certificate_pem_chain(&wildcard, &pki)
    );
    assert!(
        !view.certificates.iter().any(|c| c.id == unrelated.id()),
        "an unselected certificate is not carried"
    );

    // An exact name that expires earlier still beats the wildcard, without a deploy.
    let before = v3(&api, "GET", "/v3/apps/sel").send().await.ok()["version"].clone();
    add(
        &api,
        &[
            bytes(&exact.pem),
            bytes(&pki.inter_pem),
            bytes(&exact_key.serialize_pem()),
        ],
        None,
    )
    .await
    .ok();
    wait_until(
        LONG,
        "portal.mapfre.es moves to the exact certificate",
        || async {
            (proxy_certificate("portal.mapfre.es") == Some(Some(exact.id()))).then_some(())
        },
    )
    .await;
    let items = list(&api).await;
    assert_eq!(
        routes_of(&items, &exact.id()),
        vec!["portal.mapfre.es/".to_string()]
    );
    assert!(routes_of(&items, &wildcard.id()).is_empty());
    assert_eq!(view_certificate_ids(&cluster, 0).await, vec![exact.id()]);
    assert_eq!(
        v3(&api, "GET", "/v3/apps/sel").send().await.ok()["version"],
        before,
        "a certificate change is not a deploy"
    );
    // Removing the exact certificate falls back to the wildcard (another row covers the route).
    let removed = v3(&api, "DELETE", &format!("/v3/certificates/{}", exact.id()))
        .send()
        .await
        .ok();
    assert_eq!(removed, json!({"removed": true}));
    wait_until(LONG, "portal.mapfre.es returns to the wildcard", || async {
        (proxy_certificate("portal.mapfre.es") == Some(Some(wildcard.id()))).then_some(())
    })
    .await;
    cluster_shutdown(cluster).await;

    // ── the rendered proxy configuration ──
    let id = wildcard.id();
    let loaded = LoadedCertificate {
        id: id.clone(),
        chain_pem: certificate_pem_chain(&wildcard, &pki),
        key_pem: EC_PKCS8.into(),
    };
    let with = vec![
        resolved("portal.mapfre.es", Https::Bool(true), Some(&id)),
        resolved("acme.example.net", Https::Bool(true), None),
        resolved(
            "internal.mapfre.es",
            Https::Named(HttpsNamed::Internal),
            None,
        ),
        resolved("plain.mapfre.es", Https::Bool(false), None),
    ];
    let config = render(&with, std::slice::from_ref(&loaded));
    assert_eq!(
        config.pointer("/apps/tls/certificates/load_files"),
        Some(&json!([{
            "certificate": format!("/certs/{id}/fullchain.pem"),
            "key": format!("/certs/{id}/key.pem"),
            "tags": [format!("nca:{id}")],
        }])),
        "one load_files entry for the selected certificate"
    );
    let https_server = config
        .pointer("/apps/http/servers/nca_https")
        .expect("the https server");
    assert_eq!(
        https_server.pointer("/automatic_https/skip_certificates"),
        Some(&json!(["portal.mapfre.es"])),
        "Caddy must not obtain a certificate for a domain with a stored one"
    );
    let policies = https_server["tls_connection_policies"]
        .as_array()
        .expect("connection policies");
    assert_eq!(
        policies[0],
        json!({"match": {"sni": ["portal.mapfre.es"]}, "certificate_selection": {"any_tag": [format!("nca:{id}")]}}),
        "the SNI policy names the tag"
    );
    assert_eq!(
        policies.last(),
        Some(&json!({})),
        "the catch-all policy stays last"
    );
    let acme_subjects = config
        .pointer("/apps/tls/automation/policies")
        .map(|p| p.to_string())
        .unwrap_or_default();
    assert!(
        !acme_subjects.contains("portal.mapfre.es"),
        "a domain with a stored certificate is out of the ACME policy: {acme_subjects}"
    );
    assert!(
        acme_subjects.contains("acme.example.net"),
        "an uncovered domain stays on ACME: {acme_subjects}"
    );
    let text = config.to_string();
    assert!(
        !text.contains(&b64_body(EC_PKCS8, "PRIVATE KEY")),
        "the key never enters the Caddy config"
    );
    for domain in ["internal.mapfre.es", "plain.mapfre.es", "acme.example.net"] {
        assert!(
            !config
                .pointer("/apps/tls/certificates/load_files")
                .unwrap()
                .to_string()
                .contains(domain),
            "{domain} never gets a stored certificate"
        );
        assert!(
            !https_server["tls_connection_policies"]
                .to_string()
                .contains(domain),
            "{domain} has no SNI policy"
        );
    }

    // With no stored certificate in use the rendering is the 1.2.0 rendering.
    let without = vec![
        resolved("acme.example.net", Https::Bool(true), None),
        resolved(
            "internal.mapfre.es",
            Https::Named(HttpsNamed::Internal),
            None,
        ),
        resolved("plain.mapfre.es", Https::Bool(false), None),
    ];
    let plain = render(&without, &[]);
    let unused = render(&without, std::slice::from_ref(&loaded));
    assert_eq!(
        plain,
        proxy::render(&without),
        "`render(routes)` is `render_with_certificates(routes, &[])`"
    );
    assert_eq!(
        plain, unused,
        "a stored certificate no route selects changes nothing"
    );
    let text = plain.to_string();
    for forbidden in ["load_files", "skip_certificates", "nca:", "/certs/"] {
        assert!(
            !text.contains(forbidden),
            "1.2.0 rendering has no {forbidden}: {text}"
        );
    }
    assert!(plain.pointer("/apps/tls/certificates").is_none());
}

/// The full Caddy config for the routes and the loaded certificates; `proxy::render(routes)`
/// equals this with no certificates.
fn render(routes: &[ResolvedRoute], certificates: &[LoadedCertificate]) -> Value {
    proxy::render_with_certificates(routes, certificates)
}

fn certificate_pem_chain(leaf: &Leaf, pki: &Pki) -> String {
    format!("{}{}", leaf.pem, pki.inter_pem)
}

// ───────────────────────────── 4. renewal_and_removal ─────────────────────────────

fn added_count(events: &[Value]) -> usize {
    events
        .iter()
        .filter(|e| e["type"] == "certificate.added")
        .count()
}

/// Renewal replaces an identical name set only, an identical re-add changes nothing, and removal
/// protects the routes that depend on a certificate (VCERT-003).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn renewal_and_removal() {
    let pki = pki();
    let (cluster, api) = cluster_of(242, &[true]).await;
    let names = ["*.mapfre.es", "mapfre.es"];
    let upload = |leaf: &Leaf, key: &KeyPair| {
        vec![
            bytes(&leaf.pem),
            bytes(&pki.inter_pem),
            bytes(&key.serialize_pem()),
        ]
    };
    let replaced = |resp: &Resp| -> Vec<String> {
        resp.json["replaced"]
            .as_array()
            .map(|a| a.iter().map(|v| v.as_str().unwrap().to_string()).collect())
            .unwrap_or_default()
    };

    let (k1, k2, k3, kb, kc) = (
        KeyPair::generate().unwrap(),
        KeyPair::generate().unwrap(),
        KeyPair::generate().unwrap(),
        KeyPair::generate().unwrap(),
        KeyPair::generate().unwrap(),
    );
    let first = leaf_for(&pki, &names, &k1, 2020, 2060);
    let renewed = leaf_for(&pki, &names, &k2, 2021, 2061);
    let again = leaf_for(&pki, &names, &k3, 2022, 2062);
    let specific = leaf(&pki, &["pay.mapfre.es"], &kb);

    let resp = add(&api, &upload(&first, &k1), None).await;
    assert_eq!(resp.status, 201, "{}", resp.summary());
    assert!(
        replaced(&resp).is_empty(),
        "nothing to replace the first time"
    );
    assert_eq!(resp.json["id"], json!(first.id()));

    // The same name set replaces and lists `replaced`.
    let resp = add(&api, &upload(&renewed, &k2), None).await;
    assert_eq!(resp.status, 201, "{}", resp.summary());
    assert_eq!(replaced(&resp), vec![first.id()]);
    assert_eq!(ids(&api).await, vec![renewed.id()], "the old row is gone");

    // A different name set is kept beside it, and survives the next renewal.
    let resp = add(&api, &upload(&specific, &kb), None).await;
    assert_eq!(resp.status, 201, "{}", resp.summary());
    assert!(replaced(&resp).is_empty());
    let mut both = vec![renewed.id(), specific.id()];
    both.sort();
    assert_eq!(ids(&api).await, both);
    let resp = add(&api, &upload(&again, &k3), None).await;
    assert_eq!(replaced(&resp), vec![renewed.id()]);
    let mut both = vec![again.id(), specific.id()];
    both.sort();
    assert_eq!(
        ids(&api).await,
        both,
        "a specific certificate survives a renewal of the wildcard"
    );
    assert!(
        list(&api).await.iter().all(|c| c.get("replaced").is_none()),
        "`replaced` is in the add answer only"
    );

    // Identical files again: 200, the same ID, no new event.
    let added = added_count(&certificate_events(&api).await);
    assert_eq!(added, 4);
    let resp = add(&api, &upload(&again, &k3), None).await;
    assert_eq!(resp.status, 200, "{}", resp.summary());
    assert_eq!(resp.json["id"], json!(again.id()));
    assert_eq!(ids(&api).await, both);
    assert_eq!(
        added_count(&certificate_events(&api).await),
        added,
        "an identical re-add emits no event"
    );
    let get = v3(&api, "GET", &format!("/v3/certificates/{}", again.id()))
        .send()
        .await
        .ok();
    assert_eq!(get["domains"], json!(["*.mapfre.es", "mapfre.es"]));

    // Removal of the only covering certificate is refused with the routes.
    deploy_app(
        &api,
        "portal",
        json!([route("portal.mapfre.es", json!(true))]),
    )
    .await
    .ok();
    let path = format!("/v3/certificates/{}", again.id());
    let refused = v3(&api, "DELETE", &path).send().await;
    let error = error_of(&refused, 409, "conflict");
    assert_eq!(
        refused.json["error"]["details"]["routes"],
        json!(["portal.mapfre.es/"]),
        "details.routes lists the dependent routes: {}",
        error.message
    );
    assert_eq!(ids(&api).await, both, "a refused removal removes nothing");
    // A certificate no route selects is removed without force.
    let removed = v3(
        &api,
        "DELETE",
        &format!("/v3/certificates/{}", specific.id()),
    )
    .send()
    .await
    .ok();
    assert_eq!(removed, json!({"removed": true}));
    // An exact certificate added later covers the route too, so the wildcard may go.
    let exact = leaf(&pki, &["portal.mapfre.es"], &kc);
    add(&api, &upload(&exact, &kc), None).await.ok();
    let removed = v3(&api, "DELETE", &path).send().await.ok();
    assert_eq!(
        removed,
        json!({"removed": true}),
        "another stored certificate covers the route"
    );
    // Now the exact certificate is the only one: refused, then forced.
    let exact_path = format!("/v3/certificates/{}", exact.id());
    let refused = v3(&api, "DELETE", &exact_path).send().await;
    error_of(&refused, 409, "conflict");
    assert_eq!(
        refused.json["error"]["details"]["routes"],
        json!(["portal.mapfre.es/"])
    );
    assert_eq!(ids(&api).await, vec![exact.id()]);
    let forced = v3(&api, "DELETE", &exact_path)
        .query("force", "true")
        .send()
        .await
        .ok();
    assert_eq!(forced, json!({"removed": true}));
    assert!(ids(&api).await.is_empty());
    // Unknown IDs answer 200 {"removed": false}, twice.
    for id in [exact.id(), "000000000000".to_string()] {
        let resp = v3(&api, "DELETE", &format!("/v3/certificates/{id}"))
            .send()
            .await;
        assert_eq!(resp.status, 200, "{}", resp.summary());
        assert_eq!(resp.json, json!({"removed": false}));
    }
    v3(&api, "GET", &exact_path)
        .send()
        .await
        .expect_error(404, "not_found");
    let events = certificate_events(&api).await;
    assert_eq!(
        events
            .iter()
            .filter(|e| e["type"] == "certificate.removed")
            .count(),
        3,
        "one removal event per removal, none for the unknown IDs: {events:?}"
    );
    cluster_shutdown(cluster).await;
}

// ───────────────────────────── 5. authorization_and_secrecy ─────────────────────────────

/// A job responder's attempt key: the `NCA_API_KEY` of a running attempt the cluster started
/// for an event. Panics (with the cause) when no attempt with a key starts.
// CONTRACT: only an infrastructure job's attempt gets `NCA_API_KEY` (`handlers::run_environment`
// adds the `NCA_*` variables to `hr-` handler runs only; an ordinary event job's attempt has no
// key at all). An infrastructure job accepts `capacity.needed`, which the cluster emits once an
// app has been unplaceable for `capacity_grace` (30 s): an app requiring a machine label no
// machine has stays pending. Both controllers get roomy machine facts first, and the leader must
// report them, or the job has no capacity to run on.
async fn responder_attempt_key(cluster: &Cluster, api: &V2) -> String {
    for node in &cluster.nodes {
        let local = &node.node.as_ref().unwrap().local;
        wait_until(LONG, "local facts initialized", || async {
            local.get(keys::FACTS).unwrap().map(|_| ())
        })
        .await;
        local
            .put(
                keys::FACTS,
                &serde_json::to_vec(&mach::Spec::roomy().report()).unwrap(),
            )
            .unwrap();
    }
    let state = cluster.nodes[0].cluster().group_state().unwrap();
    wait_until(
        LONG,
        "infrastructure capacity reported by both controllers",
        || async {
            cluster
                .nodes
                .iter()
                .all(|node| {
                    state
                        .machine(node.id())
                        .unwrap()
                        .is_some_and(|machine| machine.info.facts.cpu_milli == Some(8_000))
                })
                .then_some(())
        },
    )
    .await;
    let job = json!({"kind": "job", "spec": {
        "id": "cert-responder", "image": "fixture/cert-responder:1", "on": ["capacity.needed"],
        "reserved_cpu": 0.1, "reserved_memory": 32 * 1024 * 1024, "timeout": 300_000,
        "infrastructure": true,
    }});
    let unplaceable = json!({"kind": "app", "spec": {
        "id": "cert-unplaceable", "image": "fixtures/web:1", "port": 8080,
        "reserved_cpu": 0.1, "reserved_memory": 32 * 1024 * 1024,
        "requires": {"pool": "certificate-responder-test"},
    }});
    v3(api, "POST", "/v3/deploy")
        .json(json!({"resources": [job, unplaceable]}))
        .send()
        .await
        .ok();
    // An attempt may be listed before its environment is complete: wait for the key itself.
    wait_until(
        LONG + LONG,
        "a responder attempt with an API key (capacity.needed starts one after the grace period)",
        || async {
            cluster
                .world
                .running_of("_crons/cert-responder.")
                .into_iter()
                .find_map(|attempt| attempt.spec.env.get("NCA_API_KEY").cloned())
        },
    )
    .await
}

/// A token of a custom role, or `None` when no custom-role credential can be minted. Custom
/// roles are created through the legacy-v1 role routes (no v3 route exists); right after
/// start-up those answer `Conflict` ("Raft membership changed before activation"), so each
/// attempt is retried for up to 20 s on that conflict.
async fn custom_role_key(
    cluster: &Cluster,
    admin_key: &str,
    name: &str,
    permissions: &[&str],
) -> Option<String> {
    let admin = Admin::tls(cluster.nodes[0].listen(), Some(admin_key));
    let deadline = std::time::Instant::now() + SHORT;
    let mut last = String::new();
    loop {
        let role = admin
            .post(
                "/v1/roles",
                json!({"name": name, "permissions": permissions}),
            )
            .await;
        // A first attempt that answered the activation conflict may still have created the role
        // ("role is at version N, not 0"): then the role exists and the token is next.
        let token = match role {
            Ok(_) => admin.post("/v1/tokens", json!({"role": name})).await,
            Err(e) if e.code == ErrorCode::Conflict && e.to_string().contains("is at version") => {
                admin.post("/v1/tokens", json!({"role": name})).await
            }
            Err(e) => Err(e),
        };
        match token {
            Ok(token) => return token["token"].as_str().map(str::to_string),
            Err(e) if e.code == ErrorCode::Conflict && std::time::Instant::now() < deadline => {
                last = e.to_string();
                tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            }
            Err(e) => {
                println!("custom role {name}: not minted: {e} (earlier conflict: {last})");
                return None;
            }
        }
    }
}

/// The access table of the four routes, the peer key route, and the secrecy of the key and the
/// password (VCERT-004).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn authorization_and_secrecy() {
    let pki = pki();
    let (cluster, api) = cluster_of(243, &[true, false]).await;
    let admin_key = admin_credential(&cluster);
    let key_der = pem_der(EC_PKCS8, "PRIVATE KEY");
    let ec = key_of(EC_PKCS8);
    let served = leaf(&pki, &["portal.mapfre.es", "*.mapfre.es"], &ec);
    let spare_key = KeyPair::generate().unwrap();
    let spare = leaf(&pki, &["unused.example.org"], &spare_key);
    let mut answers: Vec<u8> = Vec::new();
    let mut record = |resp: &Resp| {
        answers.extend_from_slice(&support::v2_auth::answer_bytes(resp));
        answers.push(b'\n');
    };

    // A PFX with a password: neither the key nor the password may be found afterwards.
    let bundle = pfx(
        &key_der,
        &[served.der.as_slice(), pki.inter_der.as_slice()],
        PFX_PASSWORD,
    );
    let wrong = add(&api, &[bundle.clone()], Some("a-wrong-password")).await;
    error_of(&wrong, 400, "invalid");
    record(&wrong);
    let missing = add(&api, &[bundle.clone()], None).await;
    error_of(&missing, 400, "invalid");
    record(&missing);
    let created = add(&api, &[bundle], Some(PFX_PASSWORD)).await;
    assert_eq!(created.status, 201, "{}", created.summary());
    record(&created);
    let spare_files = [
        bytes(&spare.pem),
        bytes(&pki.inter_pem),
        bytes(&spare_key.serialize_pem()),
    ];
    let spare_resp = add(&api, &spare_files, None).await;
    assert_eq!(spare_resp.status, 201, "{}", spare_resp.summary());
    deploy_app(
        &api,
        "portal",
        json!([route("portal.mapfre.es", json!(true))]),
    )
    .await
    .ok();
    let (served_id, spare_id) = (served.id(), spare.id());
    wait_until(
        SHORT,
        "the ingress view selects the served certificate",
        || async {
            (view_certificate_ids(&cluster, 0).await == vec![served_id.clone()]).then_some(())
        },
    )
    .await;

    // The access table.
    let credentials: Vec<(&str, String, [u16; 4])> = {
        let read = scoped_credential_v3(&cluster, 0, "read").await;
        // `POST /v3/tokens` refuses a `deploy` key without workloads ("supply at least one
        // existing app or ordinary job"): the key is issued for the deployed app `portal`.
        let deploy = credential_v3(
            &cluster,
            0,
            json!({"scope": "deploy", "workloads": ["app/portal"]}),
        )
        .await;
        let infrastructure = scoped_credential_v3(&cluster, 0, "infrastructure").await;
        // CONTRACT (frozen record VCERT-004 names the role `certificates.read`; the orchestrator
        // reports that clause as not observable): `/v3` refuses custom-role tokens since 1.1.0
        // (`api/v2/scope.rs`) and the plan says the certificate routes behave like another
        // read-only collection. 1.2.2 removed the registries collection that this comparison
        // used, so it now uses `events` (read only, `GET /v3/events`). The observable requirement
        // is that a `certificates.read` token gets on the two read routes the SAME status an
        // `events.read` token gets on `GET /v3/events`, and that add and remove are refused.
        let custom =
            custom_role_key(&cluster, &admin_key, "cert-reader", &["certificates.read"]).await;
        let events_reader =
            custom_role_key(&cluster, &admin_key, "events-reader", &["events.read"]).await;
        let responder = responder_attempt_key(&cluster, &api).await;
        // Control: the key is live. `GET /v3/machines` is a call a `capacity.needed` attempt may
        // make (`handlers::authorize`), so it must answer 200, not a refusal.
        let control = v3(&api.with_bearer(Some(&responder)), "GET", "/v3/machines")
            .send()
            .await;
        println!(
            "responder attempt: control GET /v3/machines status {}",
            control.status
        );
        assert_eq!(
            control.status,
            200,
            "the responder key is live and may list machines: {}",
            control.summary()
        );
        let join = invite_v3(&cluster, 0, "worker").await;
        // add, list, get, remove
        let mut table: Vec<(&str, String, [u16; 4])> = vec![
            ("read key", read, [403, 200, 200, 403]),
            ("deploy key", deploy, [403, 403, 403, 403]),
            ("infrastructure key", infrastructure, [403, 403, 403, 403]),
            ("join token", join, [403, 403, 403, 403]),
        ];
        match (custom, events_reader) {
            (Some(custom), Some(events_reader)) => {
                let reference_status =
                    v3(&api.with_bearer(Some(&events_reader)), "GET", "/v3/events")
                        .send()
                        .await
                        .status;
                // A custom-role token is refused on /v3 at authentication, so every route answers
                // what the events.read token gets on GET /v3/events. The frozen record,
                // as corrected (STATUS.md, "Rubric change after the freeze"), says "A custom-role
                // token is refused on all four routes": each status is also asserted below to be
                // a refusal (401 or 403).
                table.push((
                    "custom role certificates.read (same as events.read on /v3/events)",
                    custom,
                    [reference_status; 4],
                ));
            }
            _ => {
                // A custom-role credential cannot exist on this base: the legacy-v1 role routes
                // do not mint one, and `/v3/tokens` refuses a custom-role scope. So VCERT-004's
                // clause about a custom role `certificates.read` is not observable; the standing
                // rule is asserted instead.
                println!("custom role: not minted on this base");
                let admin = cluster.admin_of(0);
                let refused = admin
                    .post("/v3/tokens", json!({"scope": "cert-reader"}))
                    .await;
                let err = refused.expect_err("a custom-role scope is refused when minting");
                assert_eq!(err.code, ErrorCode::Invalid, "custom-role scope: {err}");
            }
        }
        table.push(("responder attempt", responder, [403, 403, 403, 403]));
        table
    };
    for (name, bearer, expected) in &credentials {
        let who = api.with_bearer(Some(bearer));
        let new_files = [
            bytes(&spare.pem),
            bytes(&pki.inter_pem),
            bytes(&spare_key.serialize_pem()),
        ];
        let got = [
            add(&who, &new_files, None).await,
            v3(&who, "GET", "/v3/certificates").send().await,
            v3(&who, "GET", &format!("/v3/certificates/{served_id}"))
                .send()
                .await,
            v3(&who, "DELETE", &format!("/v3/certificates/{spare_id}"))
                .send()
                .await,
        ];
        println!(
            "{name}: add/list/get/remove statuses {:?}",
            got.iter().map(|r| r.status).collect::<Vec<_>>()
        );
        for (index, (resp, want)) in got.iter().zip(expected).enumerate() {
            let route = ["POST", "GET list", "GET one", "DELETE"][index];
            assert_eq!(resp.status, *want, "{name}: {route}: {}", resp.summary());
            if name.starts_with("custom role") {
                assert!(
                    [401, 403].contains(&resp.status),
                    "{name}: {route}: a custom-role token is refused (401 or 403): {}",
                    resp.summary()
                );
            }
            if *want == 403 {
                resp.expect_error(403, "forbidden");
            }
        }
    }
    assert_eq!(
        ids(&api).await.len(),
        2,
        "no refused call changed the store"
    );
    let no_key = api.with_bearer(None);
    assert_eq!(
        v3(&no_key, "GET", "/v3/certificates").send().await.status,
        401
    );
    // Admin and read answers also go through the search.
    for resp in [
        v3(&api, "GET", "/v3/certificates").send().await,
        v3(&api, "GET", &format!("/v3/certificates/{served_id}"))
            .send()
            .await,
    ] {
        assert_eq!(resp.status, 200);
        record(&resp);
    }

    // The peer key route.
    let peer_as = |node: usize| {
        let ident = &cluster.nodes[node].cluster().identity;
        Admin::tls_with_cert(
            cluster.nodes[0].advertise(),
            &ident.cert.cert_pem,
            &ident.cert.key_pem,
        )
    };
    // `api::peer::INGRESS_CERTIFICATE_KEYS_PATH` is `pub(crate)`, so the literal is used; the
    // request is `IngressCertificateKeysRequest { ids }`, the answer `IngressCertificateKeys`.
    let path = "/peer/v1/ingress-certificate-keys";
    let denied = |result: &Result<Value, nabedra_container_apps::Error>, what: &str| {
        let code = result.as_ref().err().map(|e| e.code);
        assert_eq!(code, Some(ErrorCode::Forbidden), "{what}: {result:?}");
        assert!(
            !format!("{result:?}").contains(&b64_body(EC_PKCS8, "PRIVATE KEY")),
            "{what}: a refusal leaks no key"
        );
    };
    // The peer route is served by every voter; here node 0 is both a voter and the ingress
    // machine, and node 1 is a voter that is not ingress.
    denied(
        &peer_as(1).post(path, json!({"ids": [served_id]})).await,
        "a machine that is not ingress",
    );
    denied(
        &peer_as(0).post(path, json!({"ids": [spare_id]})).await,
        "an unselected ID",
    );
    denied(
        &peer_as(0)
            .post(path, json!({"ids": [served_id, spare_id]}))
            .await,
        "one selected and one unselected ID",
    );
    // Control: the ingress machine asking for its selected ID gets the key.
    let granted = peer_as(0)
        .post(path, json!({"ids": [served_id]}))
        .await
        .unwrap();
    let returned = granted["keys"][&served_id]
        .as_str()
        .expect("the key of the selected ID");
    assert_eq!(
        pem_der(returned, "PRIVATE KEY"),
        key_der,
        "the returned key is the uploaded key"
    );

    // The search: key base64, key DER, the PEM's first body line and the password, in every
    // admin answer, event, view, `Debug` output and raw database byte.
    let first_body_line = EC_PKCS8.lines().nth(1).unwrap().to_string();
    let needles: Vec<(String, Vec<u8>)> = vec![
        ("key DER".into(), key_der.clone()),
        (
            "key base64".into(),
            b64_body(EC_PKCS8, "PRIVATE KEY").into_bytes(),
        ),
        ("key PEM line".into(), first_body_line.into_bytes()),
        ("PFX password".into(), PFX_PASSWORD.as_bytes().to_vec()),
        ("wrong password".into(), b"a-wrong-password".to_vec()),
    ];
    let mut haystacks: Vec<(String, Vec<u8>)> = vec![("admin answers".into(), answers)];
    let events = v3(&api, "GET", "/v3/events")
        .queries(&[("cursor", "0"), ("limit", "1000")])
        .send()
        .await;
    haystacks.push(("events".into(), events.body.clone()));
    for node in 0..2 {
        if let Some(view) = node_view(&cluster, node).await {
            haystacks.push((
                format!("view of node {node}"),
                serde_json::to_vec(&view).unwrap(),
            ));
            haystacks.push((
                format!("Debug of the view of node {node}"),
                format!("{view:?}").into_bytes(),
            ));
        }
    }
    let row = CertificateRow {
        id: served_id.clone(),
        fingerprint: vec![7; 32],
        domains: vec!["portal.mapfre.es".into()],
        issuer: ISSUER_ORG.into(),
        key_type: "ecdsa-p256".into(),
        not_before: year_ms(2020),
        not_after: year_ms(2060),
        created_at: year_ms(2026),
        chain: served.pem.clone(),
        key: EC_PKCS8.as_bytes().to_vec(),
        warned: None,
    };
    let command = Command::PutCertificate { row: row.clone() };
    haystacks.push((
        "Debug of the row".into(),
        format!("{row:?} {row:#?}").into_bytes(),
    ));
    haystacks.push((
        "Debug of the command".into(),
        format!("{command:?}").into_bytes(),
    ));
    for (name, haystack) in &haystacks {
        assert_eq!(
            find_needles(haystack, &needles),
            Vec::<String>::new(),
            "found in {name}"
        );
    }
    for node in 0..2 {
        let dir = cluster.nodes[node].cfg.data_dir.clone();
        assert_eq!(
            scan_tree(&dir, &needles),
            Vec::<String>::new(),
            "node {node}: the key or the password is in a database or file in the data directory"
        );
        let state = std::fs::read(cluster.nodes[node].cfg.state_db()).unwrap();
        assert_eq!(
            find_needles(&state, &needles),
            Vec::<String>::new(),
            "raw state.db of node {node}"
        );
    }
    // Control: the search finds a planted copy.
    let planted = cluster.nodes[0].cfg.data_dir.join("planted.key");
    std::fs::write(&planted, EC_PKCS8).unwrap();
    let hits = scan_tree(&cluster.nodes[0].cfg.data_dir, &needles);
    assert!(
        hits.iter().any(|h| h.contains("planted.key")),
        "the search does not find a planted copy: {hits:?}"
    );
    std::fs::remove_file(&planted).unwrap();
    cluster_shutdown(cluster).await;
}

// ───────────────────────────── 6. expiry_events ─────────────────────────────

fn row_for(id: &str, created_at: Millis, not_after: Millis) -> CertificateRow {
    CertificateRow {
        id: id.into(),
        fingerprint: ring::digest::digest(&ring::digest::SHA256, id.as_bytes())
            .as_ref()
            .to_vec(),
        domains: vec!["*.mapfre.es".into(), "mapfre.es".into()],
        issuer: ISSUER_ORG.into(),
        key_type: "ecdsa-p256".into(),
        not_before: created_at - DAY,
        not_after,
        created_at,
        chain: "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n".into(),
        key: vec![1, 2, 3, 4],
        warned: None,
    }
}

struct Log {
    store: StateStore,
    path: std::path::PathBuf,
}

impl Log {
    fn apply(&self, term: u64, at: Millis, command: Command) -> Response {
        let idx = self.store.reader().applied() + 1;
        self.store
            .apply_raft_entries(&[RaftApplyEntry {
                idx,
                term,
                membership_idx: Some(1),
                entry: Entry {
                    at,
                    idempotency: None,
                    command,
                },
            }])
            .unwrap()
            .remove(0)
    }

    fn events(&self) -> Vec<Event> {
        let types = [
            "certificate.expiring".to_string(),
            "certificate.expired".to_string(),
        ];
        self.store.reader().events(0, &types, 1000).unwrap()
    }
}

/// With a controlled clock (the `Entry.at` the leader stamps), a certificate valid for more than
/// 30 days announces 30, 14, 7 and 1 days and then expiry, each once, across repeated proposals,
/// a leader change and a restart (VCERT-005).
#[test]
fn expiry_events() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.db");
    let mut log = Log {
        store: StateStore::open(&path).unwrap(),
        path: path.clone(),
    };
    let t0 = year_ms(2027);
    let not_after = t0 + 40 * DAY;
    let id = "3fa91c02d4e7";
    let put = log.apply(
        1,
        t0,
        Command::PutCertificate {
            row: row_for(id, t0, not_after),
        },
    );
    assert!(
        matches!(put, Ok(Outcome::Certificate { created: true, .. })),
        "stored: {put:?}"
    );
    let expiry = |days: u32| Command::CertificateExpiry {
        id: id.into(),
        days,
    };

    // Too early: 31 days before expiry nothing is announced, for any threshold.
    for days in [30, 14, 7, 1, 0] {
        let _ = log.apply(1, not_after - 31 * DAY, expiry(days));
    }
    assert!(
        log.events().is_empty(),
        "nothing is announced before the first threshold"
    );

    // Each threshold, with the clock advanced exactly to it. The leader changes (term 2) after
    // the 14-day step, and the daemon restarts (the store is reopened) after the 7-day step.
    let mut term = 1;
    for (step, days) in [30u32, 14, 7, 1, 0].into_iter().enumerate() {
        let at = not_after - days as i64 * DAY;
        if days == 7 {
            term = 2;
        }
        if days == 1 {
            drop(std::mem::replace(
                &mut log.store,
                StateStore::open(&log.path).unwrap(),
            ));
            term = 3;
        }
        // A larger threshold than the one reached is ignored.
        if days > 0 {
            let _ = log.apply(term, at, expiry(days + 100));
        }
        for _ in 0..3 {
            let _ = log.apply(term, at, expiry(days));
        }
        let seen = log.events();
        assert_eq!(
            seen.len(),
            step + 1,
            "after the {days}-day step exactly one more event: {seen:?}"
        );
        let last = seen.last().unwrap();
        let (kind, left) = if days == 0 {
            ("certificate.expired", None)
        } else {
            ("certificate.expiring", Some(days as u64))
        };
        assert_eq!(last.event_type, kind, "{days}-day step");
        assert_eq!(last.data["id"], json!(id));
        assert_eq!(last.data["domains"], json!(["*.mapfre.es", "mapfre.es"]));
        assert_eq!(last.data["expires_at"], json!(not_after));
        assert_eq!(
            last.data.get("days_left").and_then(Value::as_u64),
            left,
            "{days}-day step"
        );
    }
    // Later proposals, from any leader and after another restart, repeat nothing.
    log.store = StateStore::open(&log.path).unwrap();
    for days in [30, 14, 7, 1, 0] {
        let _ = log.apply(4, not_after + 5 * DAY, expiry(days));
    }
    let seen = log.events();
    assert_eq!(
        seen.iter()
            .map(|e| e.event_type.as_str())
            .collect::<Vec<_>>(),
        [
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expired"
        ]
    );
    assert_eq!(
        seen.iter()
            .filter_map(|e| e.data["days_left"].as_u64())
            .collect::<Vec<_>>(),
        [30, 14, 7, 1]
    );
    assert!(seen.windows(2).all(|w| w[0].seq < w[1].seq), "in order");
    // Expiry never removes the certificate.
    let tables = db::dump(&log.path).unwrap();
    assert_eq!(
        tables["certificate"].len(),
        1,
        "the expired certificate is still stored"
    );
    assert!(tables["certificate"][0].contains(id));

    // A jump from before the first threshold straight past several: the leader task proposes
    // the smallest threshold reached, and only that one is announced.
    let other = "a41b77c09e12";
    let at = not_after + 10 * DAY;
    let _ = log.apply(
        4,
        at,
        Command::PutCertificate {
            row: row_for(other, at - 60 * DAY, at + 3 * DAY),
        },
    );
    let before = log.events().len();
    let _ = log.apply(
        4,
        at + 2 * DAY + DAY / 2,
        Command::CertificateExpiry {
            id: other.into(),
            days: 1,
        },
    );
    let _ = log.apply(
        4,
        at + 2 * DAY + DAY / 2,
        Command::CertificateExpiry {
            id: other.into(),
            days: 7,
        },
    );
    let announced: Vec<Event> = log.events().into_iter().skip(before).collect();
    assert_eq!(
        announced.len(),
        1,
        "a skipped threshold is not announced afterwards: {announced:?}"
    );
    assert_eq!(announced[0].data["days_left"], json!(1));

    // Phase 2: the same behaviour driven by the leader's own due list. From here the test never
    // builds a `CertificateExpiry` command: at each controlled time it asks the state which
    // announcements are due (`due_certificate_expiries`, what the leader task proposes) and
    // applies exactly what comes back, stamped with that time.
    let dir2 = tempfile::tempdir().unwrap();
    let path2 = dir2.path().join("state.db");
    let mut leader = Log {
        store: StateStore::open(&path2).unwrap(),
        path: path2.clone(),
    };
    // The announced thresholds of one certificate, in the order returned.
    fn due_days(due: &[Command], cert: &str) -> Vec<u32> {
        due.iter()
            .filter_map(|c| match c {
                Command::CertificateExpiry { id, days } if id == cert => Some(*days),
                _ => None,
            })
            .collect()
    }
    // Applies exactly the commands returned, at `now`.
    fn apply_due(log: &Log, term: u64, now: Millis, due: Vec<Command>) {
        for command in due {
            let response = log.apply(term, now, command);
            assert!(response.is_ok(), "applying a due command: {response:?}");
        }
    }
    let c0 = year_ms(2028);
    let lna = c0 + 45 * DAY;
    let lid = "b52c88d1f034";
    let put = leader.apply(
        1,
        c0,
        Command::PutCertificate {
            row: row_for(lid, c0, lna),
        },
    );
    assert!(
        matches!(put, Ok(Outcome::Certificate { created: true, .. })),
        "stored: {put:?}"
    );
    let lid_events = |log: &Log| -> Vec<Event> {
        log.events()
            .into_iter()
            .filter(|e| e.data["id"] == json!(lid))
            .collect()
    };

    // Before the 30-day threshold the leader proposes nothing: not when the certificate is new,
    // not 31 days before expiry, not a moment before the 30-day mark.
    for now in [c0, lna - 31 * DAY, lna - 30 * DAY - 1_000] {
        let due = leader.store.due_certificate_expiries(now).unwrap();
        assert!(
            due.is_empty(),
            "nothing is due before the first threshold (now = not_after - {} ms): {due:?}",
            lna - now
        );
        assert!(lid_events(&leader).is_empty());
    }

    let mut term = 1;
    for days in [30u32, 14, 7, 1, 0] {
        let now = lna - days as i64 * DAY;
        if days == 7 {
            // The leader changes: the next one proposes from the same state.
            term = 2;
        }
        if days == 1 {
            // The daemon restarts: the reopened store proposes the same single announcement.
            drop(std::mem::replace(
                &mut leader.store,
                StateStore::open(&leader.path).unwrap(),
            ));
            term = 3;
        }
        let due = leader.store.due_certificate_expiries(now).unwrap();
        assert_eq!(
            due_days(&due, lid),
            [days],
            "the {days}-day step proposes exactly one command for the certificate: {due:?}"
        );
        assert_eq!(due.len(), 1, "nothing else is due at the {days}-day step");
        // Proposing is a read: asking again before applying returns the same list.
        assert_eq!(
            due_days(&leader.store.due_certificate_expiries(now).unwrap(), lid),
            [days],
            "asking twice proposes the same thing at the {days}-day step"
        );
        apply_due(&leader, term, now, due);
        let after = leader.store.due_certificate_expiries(now).unwrap();
        assert!(
            after.is_empty(),
            "after applying, nothing is due again at the {days}-day step: {after:?}"
        );
        // A second leader, or the same one after a restart, proposes nothing new.
        leader.store = StateStore::open(&leader.path).unwrap();
        let again = leader.store.due_certificate_expiries(now).unwrap();
        assert!(
            again.is_empty(),
            "after reopening, nothing is due at the {days}-day step: {again:?}"
        );
        // Neither does the same moment a little later.
        let later = leader.store.due_certificate_expiries(now + 1_000).unwrap();
        assert!(
            later.is_empty(),
            "nothing new a moment after the {days}-day step: {later:?}"
        );
    }
    // Long after expiry, from any leader and after another restart, nothing is repeated.
    leader.store = StateStore::open(&leader.path).unwrap();
    for now in [lna + 5 * DAY, lna + 400 * DAY] {
        let due = leader.store.due_certificate_expiries(now).unwrap();
        assert!(due.is_empty(), "an expired, announced certificate: {due:?}");
    }
    let seen = lid_events(&leader);
    assert_eq!(
        seen.iter()
            .map(|e| e.event_type.as_str())
            .collect::<Vec<_>>(),
        [
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expiring",
            "certificate.expired"
        ],
        "the leader's own commands produce one event per threshold: {seen:?}"
    );
    assert_eq!(
        seen.iter()
            .filter_map(|e| e.data["days_left"].as_u64())
            .collect::<Vec<_>>(),
        [30, 14, 7, 1]
    );
    assert!(seen[4].data.get("days_left").is_none_or(Value::is_null));
    assert!(seen.windows(2).all(|w| w[0].seq < w[1].seq), "in order");

    // A jump: a certificate first looked at with 10 days left gets one command, the 14-day
    // threshold, and its event reports the 10 whole days remaining (rounded up).
    let jid = "c63d99e2a145";
    let jat = lna + 20 * DAY;
    let jump_not_after = jat + 10 * DAY;
    let put = leader.apply(
        4,
        jat,
        Command::PutCertificate {
            row: row_for(jid, jat - 60 * DAY, jump_not_after),
        },
    );
    assert!(
        matches!(put, Ok(Outcome::Certificate { created: true, .. })),
        "stored: {put:?}"
    );
    let now = jump_not_after - 9 * DAY - DAY / 2;
    let before = leader.events().len();
    let due = leader.store.due_certificate_expiries(now).unwrap();
    assert_eq!(
        due_days(&due, jid),
        [14],
        "a certificate with 10 days left gets only the 14-day command: {due:?}"
    );
    assert_eq!(due.len(), 1, "and nothing else is due: {due:?}");
    apply_due(&leader, 4, now, due);
    let announced: Vec<Event> = leader.events().into_iter().skip(before).collect();
    assert_eq!(announced.len(), 1, "exactly one event: {announced:?}");
    assert_eq!(announced[0].event_type, "certificate.expiring");
    assert_eq!(announced[0].data["id"], json!(jid));
    assert_eq!(announced[0].data["days_left"], json!(10));
    let again = leader.store.due_certificate_expiries(now).unwrap();
    assert!(again.is_empty(), "nothing more at the same time: {again:?}");
    leader.store = StateStore::open(&leader.path).unwrap();
    let again = leader.store.due_certificate_expiries(now).unwrap();
    assert!(again.is_empty(), "nor after a restart: {again:?}");
}
