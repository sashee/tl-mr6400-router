//! Test helpers: a throwaway CA issuing certificates with chosen validity periods, and TLS
//! handshakes in memory.

use std::sync::Arc;

use rcgen::{BasicConstraints, CertificateParams, DnType, IsCa, Issuer, KeyPair};
use rustls::crypto::{CryptoProvider, SupportedKxGroup};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName};
use rustls::{ClientConfig, ClientConnection, RootCertStore, ServerConfig, ServerConnection};

use crate::verify::Verifier;

/// Unix seconds of midnight UTC on an ISO date.
pub fn at(date: &str) -> i64 {
    let ymd: Vec<i64> = date.split('-').map(|p| p.parse().unwrap()).collect();
    let (y, m, d) = (ymd[0] - i64::from(ymd[1] <= 2), ymd[1], ymd[2]);
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    (era * 146_097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719_468) * 86_400
}

pub fn name(host: &str) -> ServerName<'static> {
    ServerName::try_from(host.to_string()).unwrap()
}

fn ymd(iso: &str) -> (i32, u8, u8) {
    let parts: Vec<i32> = iso.split('-').map(|p| p.parse().unwrap()).collect();
    (parts[0], parts[1] as u8, parts[2] as u8)
}

macro_rules! date {
    ($iso:expr) => {{
        let (y, m, d) = ymd($iso);
        rcgen::date_time_ymd(y, m, d)
    }};
}

pub struct Pki {
    issuer: Issuer<'static, KeyPair>,
    pub ca: CertificateDer<'static>,
}

impl Pki {
    pub fn new() -> Self {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::new()).unwrap();
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        // A name of its own: a CA with another's name would fail on the signature instead.
        static COUNT: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let number = COUNT.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        params.distinguished_name.push(DnType::CommonName, format!("test CA {number}"));
        params.not_before = date!("2000-01-01");
        params.not_after = date!("2200-01-01");
        let ca = params.self_signed(&key).unwrap().der().clone();
        Self { issuer: Issuer::new(params, key), ca }
    }

    /// An intermediate CA issued by this one.
    pub fn intermediate(&self, not_before: &str, not_after: &str) -> Pki {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(Vec::new()).unwrap();
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        params.distinguished_name.push(DnType::CommonName, "test intermediate");
        params.not_before = date!(not_before);
        params.not_after = date!(not_after);
        let ca = params.signed_by(&key, &self.issuer).unwrap().der().clone();
        Pki { issuer: Issuer::new(params, key), ca }
    }

    pub fn roots(&self) -> RootCertStore {
        let mut roots = RootCertStore::empty();
        roots.add(self.ca.clone()).unwrap();
        roots
    }

    pub fn verifier(&self) -> Arc<Verifier> {
        Verifier::new(self.roots(), Arc::new(crate::crypto::provider())).unwrap()
    }

    fn leaf(&self, host: &str, not_before: &str, not_after: &str) -> (CertificateDer<'static>, KeyPair) {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(vec![host.to_string()]).unwrap();
        params.not_before = date!(not_before);
        params.not_after = date!(not_after);
        (params.signed_by(&key, &self.issuer).unwrap().der().clone(), key)
    }

    /// A leaf for `host` followed by `extra` certificates.
    pub fn chain(
        &self,
        host: &str,
        not_before: &str,
        not_after: &str,
        extra: &[CertificateDer<'static>],
    ) -> Vec<CertificateDer<'static>> {
        let (leaf, _) = self.leaf(host, not_before, not_after);
        std::iter::once(leaf).chain(extra.iter().cloned()).collect()
    }

    /// A TLS 1.3 server for `host` with the given key exchanges and ALPN protocols.
    pub fn server(
        &self,
        host: &str,
        groups: Vec<&'static dyn SupportedKxGroup>,
        alpn: &[&[u8]],
    ) -> Arc<ServerConfig> {
        self.server_with(host, "2020-01-01", "2100-01-01", groups, alpn)
    }

    /// A TLS 1.3 server for `host` whose certificate is valid in the given period.
    pub fn server_valid(
        &self,
        host: &str,
        not_before: &str,
        not_after: &str,
        alpn: &[&[u8]],
    ) -> Arc<ServerConfig> {
        let groups = rustls::crypto::aws_lc_rs::default_provider().kx_groups;
        self.server_with(host, not_before, not_after, groups, alpn)
    }

    fn server_with(
        &self,
        host: &str,
        not_before: &str,
        not_after: &str,
        groups: Vec<&'static dyn SupportedKxGroup>,
        alpn: &[&[u8]],
    ) -> Arc<ServerConfig> {
        let (leaf, key) = self.leaf(host, not_before, not_after);
        let provider = CryptoProvider { kx_groups: groups, ..rustls::crypto::aws_lc_rs::default_provider() };
        let mut config = ServerConfig::builder_with_provider(Arc::new(provider))
            .with_protocol_versions(&[&rustls::version::TLS13])
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(vec![leaf], PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key.serialize_der())))
            .unwrap();
        config.alpn_protocols = alpn.iter().map(|p| p.to_vec()).collect();
        Arc::new(config)
    }
}

/// The ClientHellos among TLS records: handshake records (22) of message type 1.
fn client_hellos(mut records: &[u8]) -> usize {
    let mut count = 0;
    while records.len() >= 5 {
        let length = u16::from_be_bytes([records[3], records[4]]) as usize;
        if records[0] == 22 && records.get(5) == Some(&1) {
            count += 1;
        }
        records = records.get(5 + length..).unwrap_or_default();
    }
    count
}

/// A handshake between `client` and `server` in memory: the connections once both are done,
/// and how many ClientHellos the client sent.
pub fn handshake(
    client: Arc<ClientConfig>,
    server: Arc<ServerConfig>,
    host: &str,
) -> Result<(ClientConnection, ServerConnection, usize), rustls::Error> {
    let mut client = ClientConnection::new(client, name(host))?;
    let mut server = ServerConnection::new(server)?;
    let mut hellos = 0;
    for _ in 0..20 {
        let mut bytes = Vec::new();
        while client.wants_write() {
            client.write_tls(&mut bytes).unwrap();
        }
        hellos += client_hellos(&bytes);
        server.read_tls(&mut bytes.as_slice()).unwrap();
        server.process_new_packets()?;
        let mut bytes = Vec::new();
        while server.wants_write() {
            server.write_tls(&mut bytes).unwrap();
        }
        client.read_tls(&mut bytes.as_slice()).unwrap();
        client.process_new_packets()?;
        if !client.is_handshaking() && !server.is_handshaking() {
            return Ok((client, server, hellos));
        }
    }
    panic!("the handshake did not finish");
}
