//! TLS 1.3 client connections: post-quantum key exchange preferred, no session resumption (a
//! resumed session presents no certificates to check). Certificates are checked either with
//! the time deferred (`verify.rs`, the time sync) or against the system clock (`checked_config`,
//! everything else, which runs only while the clock counts as synchronized).

use std::net::SocketAddr;
use std::sync::Arc;

use rustls::client::danger::ServerCertVerifier;
use rustls::client::{Resumption, WebPkiServerVerifier};
use rustls::pki_types::{CertificateDer, ServerName};
use rustls::{ClientConfig, RootCertStore};
use tokio::net::TcpStream;
use tokio_rustls::TlsConnector;
use tokio_rustls::client::TlsStream;

use crate::eyeballs::{self, Addresses};
use crate::verify::{Deferred, Verifier};

pub type Stream = TlsStream<TcpStream>;

fn config(verifier: Arc<dyn ServerCertVerifier>, alpn: &[&[u8]]) -> Result<Arc<ClientConfig>, String> {
    let mut config = ClientConfig::builder_with_provider(Arc::new(crate::crypto::provider()))
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(|e| format!("cannot configure TLS: {e}"))?
        .dangerous()
        .with_custom_certificate_verifier(verifier)
        .with_no_client_auth();
    config.alpn_protocols = alpn.iter().map(|p| p.to_vec()).collect();
    config.resumption = Resumption::disabled();
    Ok(Arc::new(config))
}

/// For the time sync: the time check deferred to the time the NTS server reports.
pub fn client_config(verifier: Arc<Verifier>, alpn: &[&[u8]]) -> Result<Arc<ClientConfig>, String> {
    config(Arc::new(Deferred(verifier)), alpn)
}

/// For everything else: certificates checked completely, against the system clock.
pub fn checked_config(roots: RootCertStore, alpn: &[&[u8]]) -> Result<Arc<ClientConfig>, String> {
    let verifier =
        WebPkiServerVerifier::builder_with_provider(Arc::new(roots), Arc::new(crate::crypto::provider()))
            .build()
            .map_err(|e| format!("cannot build the certificate verifier: {e}"))?;
    config(verifier, alpn)
}

pub fn server_name(host: &str) -> Result<ServerName<'static>, String> {
    ServerName::try_from(host.to_string()).map_err(|_| format!("{host} is not a valid server name"))
}

/// A TCP connection to the first of `addresses` that answers (RFC 8305), then TLS for `host`.
pub async fn connect(
    config: &Arc<ClientConfig>,
    host: &str,
    addresses: Addresses<'_>,
    port: u16,
) -> Result<(SocketAddr, Stream), String> {
    let name = server_name(host)?;
    let (address, tcp) = eyeballs::race(addresses, |address, _| async move {
        TcpStream::connect(SocketAddr::new(address, port)).await.map_err(|e| e.to_string())
    })
    .await
    .map_err(|failures| format!("cannot connect to {host} port {port}: {}", eyeballs::describe(&failures)))?;
    let peer = SocketAddr::new(address, port);
    let stream = TlsConnector::from(config.clone())
        .connect(name, tcp)
        .await
        .map_err(|e| format!("TLS with {host} at {peer} failed: {e}"))?;
    Ok((peer, stream))
}

/// The certificates the server presented.
pub fn chain(stream: &Stream) -> Vec<CertificateDer<'static>> {
    stream.get_ref().1.peer_certificates().map(|c| c.to_vec()).unwrap_or_default()
}

/// The protocol, key exchange and application protocol of a connection, for the log.
pub fn describe(stream: &Stream) -> String {
    let connection = stream.get_ref().1;
    let version = connection.protocol_version().map_or("?".to_string(), |v| format!("{v:?}"));
    let group =
        connection.negotiated_key_exchange_group().map_or("?".to_string(), |g| format!("{:?}", g.name()));
    let alpn =
        connection.alpn_protocol().map_or("none".to_string(), |p| String::from_utf8_lossy(p).into_owned());
    format!("{version}, {group}, {alpn}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Pki, handshake};
    use rustls::NamedGroup;
    use rustls::crypto::aws_lc_rs::kx_group;

    #[test]
    fn the_post_quantum_key_exchange_is_used_when_the_server_has_it() {
        let pki = Pki::new();
        let server = pki.server("a.example", vec![kx_group::X25519MLKEM768, kx_group::X25519], &[b"h2"]);
        let client = client_config(pki.verifier(), &[b"h2", b"http/1.1"]).unwrap();
        let (client, _, hellos) = handshake(client, server, "a.example").unwrap();
        assert_eq!(client.negotiated_key_exchange_group().unwrap().name(), NamedGroup::X25519MLKEM768);
        assert_eq!(client.protocol_version(), Some(rustls::ProtocolVersion::TLSv1_3));
        assert_eq!(client.alpn_protocol(), Some(&b"h2"[..]));
        assert_eq!(hellos, 1);
    }

    #[test]
    fn a_server_without_it_gets_x25519_without_a_second_client_hello() {
        let pki = Pki::new();
        let server = pki.server("a.example", vec![kx_group::X25519], &[]);
        let client = client_config(pki.verifier(), &[]).unwrap();
        let (client, _, hellos) = handshake(client, server, "a.example").unwrap();
        assert_eq!(client.negotiated_key_exchange_group().unwrap().name(), NamedGroup::X25519);
        assert_eq!(hellos, 1);
    }

    #[test]
    fn a_server_with_only_other_groups_still_works_after_a_retry() {
        let pki = Pki::new();
        let server = pki.server("a.example", vec![kx_group::SECP384R1], &[]);
        let client = client_config(pki.verifier(), &[]).unwrap();
        let (client, _, hellos) = handshake(client, server, "a.example").unwrap();
        assert_eq!(client.negotiated_key_exchange_group().unwrap().name(), NamedGroup::secp384r1);
        assert_eq!(hellos, 2);
    }

    #[test]
    fn tls_1_2_is_refused() {
        let pki = Pki::new();
        let client = client_config(pki.verifier(), &[]).unwrap();
        // The client offers only TLS 1.3; a server limited to TLS 1.2 cannot complete.
        let provider = rustls::crypto::aws_lc_rs::default_provider();
        assert!(
            provider.cipher_suites.iter().all(|s| s.version() == &rustls::version::TLS13),
            "rustls is built without TLS 1.2"
        );
        let mut connection =
            rustls::ClientConnection::new(client, crate::testing::name("a.example")).unwrap();
        let mut hello = Vec::new();
        connection.write_tls(&mut hello).unwrap();
        // supported_versions (43) lists exactly TLS 1.3 (0x0304).
        assert!(hello.windows(7).any(|w| w == [0x00, 0x2b, 0x00, 0x03, 0x02, 0x03, 0x04]));
    }

    #[test]
    fn the_checked_configuration_checks_the_time_too() {
        let pki = Pki::new();
        let checked = || checked_config(pki.roots(), &[b"h2"]).unwrap();
        let current = pki.server_valid("a.example", "2020-01-01", "2100-01-01", &[b"h2"]);
        let (client, _, _) = handshake(checked(), current, "a.example").unwrap();
        assert_eq!(client.negotiated_key_exchange_group().unwrap().name(), NamedGroup::X25519MLKEM768);

        let expired = pki.server_valid("a.example", "2020-01-01", "2021-01-01", &[b"h2"]);
        let error = handshake(checked(), expired.clone(), "a.example").unwrap_err();
        assert!(error.to_string().contains("expired"), "{error}");
        let later = pki.server_valid("a.example", "2090-01-01", "2100-01-01", &[b"h2"]);
        assert!(handshake(checked(), later, "a.example").unwrap_err().to_string().contains("not valid yet"));
        // The time sync's configuration leaves the time to later.
        assert!(handshake(client_config(pki.verifier(), &[b"h2"]).unwrap(), expired, "a.example").is_ok());

        let other = Pki::new().server("a.example", vec![kx_group::X25519], &[]);
        assert!(handshake(checked(), other, "a.example").unwrap_err().to_string().contains("UnknownIssuer"));
        let current = pki.server_valid("a.example", "2020-01-01", "2100-01-01", &[b"h2"]);
        assert!(
            handshake(checked(), current, "b.example")
                .unwrap_err()
                .to_string()
                .contains("not valid for name")
        );
    }

    #[test]
    fn sessions_are_never_resumed() {
        let pki = Pki::new();
        let server = pki.server("a.example", vec![kx_group::X25519], &[]);
        let client = client_config(pki.verifier(), &[]).unwrap();
        for _ in 0..2 {
            let (client, _, _) = handshake(client.clone(), server.clone(), "a.example").unwrap();
            assert!(client.peer_certificates().is_some_and(|c| !c.is_empty()));
            assert_eq!(client.handshake_kind(), Some(rustls::HandshakeKind::Full));
        }
    }
}
