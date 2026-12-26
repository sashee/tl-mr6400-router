//! Certificate verification with the time check deferred.
//!
//! The clock this program sets cannot be what certificates are checked against: it may be
//! years off, which makes every certificate look expired or not yet valid. So each chain is
//! verified twice:
//!
//! 1. during the handshake (`Deferred`), at an instant the leaf certificate is valid at: its
//!    own notBefore. That instant satisfies the dates of the path webpki builds (a CA issues
//!    within its own validity), so this checks everything but the time: signatures, the path
//!    to a trusted CA, the hostname.
//! 2. once the NTS server reported the time (`Evidence::verify_at`), with the same verifier,
//!    at that time. This is the real check: a chain that was not valid then fails the set.
//!
//! The NTS server's time is believed only after every chain seen on the way to it, the DoH
//! server's and the NTS-KE server's, passed the second check.

use std::sync::Arc;
use std::time::Duration;

use rustls::client::WebPkiServerVerifier;
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::CryptoProvider;
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{DigitallySignedStruct, Error, RootCertStore, SignatureScheme};

use crate::der;

fn unix_time(seconds: i64) -> Option<UnixTime> {
    u64::try_from(seconds).ok().map(|s| UnixTime::since_unix_epoch(Duration::from_secs(s)))
}

/// webpki's verifier, run at a chosen instant.
#[derive(Debug)]
pub struct Verifier {
    inner: Arc<WebPkiServerVerifier>,
}

impl Verifier {
    pub fn new(roots: RootCertStore, provider: Arc<CryptoProvider>) -> Result<Arc<Self>, String> {
        let inner = WebPkiServerVerifier::builder_with_provider(Arc::new(roots), provider)
            .build()
            .map_err(|e| format!("cannot build the certificate verifier: {e}"))?;
        Ok(Arc::new(Self { inner }))
    }

    fn verify(
        &self,
        chain: &[CertificateDer<'_>],
        name: &ServerName<'_>,
        ocsp: &[u8],
        at: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        let (leaf, intermediates) = chain.split_first().ok_or(Error::NoCertificatesPresented)?;
        self.inner.verify_server_cert(leaf, intermediates, name, ocsp, at)
    }

    /// The second check: `chain` was valid for `name` at `seconds`.
    pub fn verify_at(
        &self,
        chain: &[CertificateDer<'_>],
        name: &ServerName<'_>,
        seconds: i64,
    ) -> Result<(), String> {
        let at = unix_time(seconds).ok_or_else(|| format!("{seconds} is before 1970"))?;
        self.verify(chain, name, &[], at).map(|_| ()).map_err(|e| e.to_string())
    }
}

/// The instants the first check tries, oldest first: the notBefore of every sent certificate
/// that falls within the leaf's validity. The leaf is on every path webpki can build, so the
/// start of the period in which the path it uses is valid is one of these, whatever else the
/// server sent (an expired cross-signature left in its chain file, an intermediate issued
/// after the leaf).
fn instants(chain: &[CertificateDer<'_>]) -> Vec<i64> {
    let Some(Ok((leaf_start, leaf_end))) = chain.first().map(|leaf| der::validity(leaf)) else {
        return Vec::new();
    };
    let mut starts: Vec<i64> = chain
        .iter()
        .filter_map(|c| der::validity(c).ok())
        .map(|(start, _)| start)
        .filter(|start| (leaf_start..=leaf_end).contains(start))
        .collect();
    starts.sort_unstable();
    starts.dedup();
    starts
}

/// The first check, for handshakes: everything but the time.
#[derive(Debug)]
pub struct Deferred(pub Arc<Verifier>);

impl ServerCertVerifier for Deferred {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        let chain: Vec<CertificateDer<'_>> =
            std::iter::once(end_entity.clone()).chain(intermediates.iter().cloned()).collect();
        let mut last = Error::General("the certificate's validity period cannot be read".to_string());
        for at in instants(&chain).into_iter().filter_map(unix_time) {
            match self.0.verify(&chain, server_name, ocsp_response, at) {
                Ok(verified) => return Ok(verified),
                Err(e) => last = e,
            }
        }
        Err(last)
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        self.0.inner.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        self.0.inner.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.0.inner.supported_verify_schemes()
    }
}

/// The chains one set's handshakes presented, waiting for the second check.
#[derive(Default)]
pub struct Evidence {
    chains: Vec<(String, Vec<CertificateDer<'static>>, ServerName<'static>)>,
}

impl Evidence {
    pub fn record(&mut self, what: String, chain: Vec<CertificateDer<'static>>, name: ServerName<'static>) {
        self.chains.push((what, chain, name));
    }

    /// The second check, for every recorded chain at once.
    pub fn verify_at(&self, verifier: &Verifier, seconds: i64) -> Result<(), String> {
        if self.chains.is_empty() {
            return Err("no certificates were recorded, so nothing vouches for the time".to_string());
        }
        for (what, chain, name) in &self.chains {
            verifier.verify_at(chain, name, seconds).map_err(|e| {
                format!("{what}: the certificate was not valid at the reported time {seconds}: {e}")
            })?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Pki, at, name};

    #[test]
    fn the_leafs_own_start_is_tried_first() {
        let pki = Pki::new();
        let chain = pki.chain("a.example", "2020-01-01", "2021-01-01", &[]);
        assert_eq!(instants(&chain), [at("2020-01-01")]);
    }

    #[test]
    fn the_starts_of_the_other_certificates_within_the_leafs_validity_follow() {
        let pki = Pki::new();
        let cert = |from, until| pki.chain("a.example", from, until, &[]).remove(0);
        let chain = [
            cert("2020-01-01", "2030-01-01"),
            cert("2024-01-01", "2026-01-01"),
            cert("2010-01-01", "2011-01-01"),
            cert("2031-01-01", "2032-01-01"),
            cert("2022-01-01", "2040-01-01"),
        ];
        assert_eq!(instants(&chain), [at("2020-01-01"), at("2022-01-01"), at("2024-01-01")]);
        assert!(instants(&[]).is_empty());
    }

    #[test]
    fn a_leaf_older_than_its_intermediate_passes_despite_a_stray_certificate() {
        let root = Pki::new();
        let intermediate = root.intermediate("2024-01-01", "2100-01-01");
        let stray = Pki::new().chain("stray.example", "2010-01-01", "2011-01-01", &[]).remove(0);
        let chain =
            intermediate.chain("a.example", "2020-01-01", "2100-01-01", &[intermediate.ca.clone(), stray]);
        let deferred = Deferred(root.verifier());
        let checked =
            deferred.verify_server_cert(&chain[0], &chain[1..], &name("a.example"), &[], UnixTime::now());
        assert!(checked.is_ok(), "{checked:?}");
    }

    #[test]
    fn the_deferred_check_accepts_an_expired_chain_and_the_second_check_refuses_it() {
        let pki = Pki::new();
        let verifier = pki.verifier();
        let chain = pki.chain("a.example", "2020-01-01", "2021-01-01", &[]);
        let deferred = Deferred(verifier.clone());
        assert!(
            deferred
                .verify_server_cert(&chain[0], &chain[1..], &name("a.example"), &[], UnixTime::now())
                .is_ok()
        );
        let mut evidence = Evidence::default();
        evidence.record("DoH a.example".to_string(), chain, name("a.example"));
        assert!(evidence.verify_at(&verifier, at("2020-06-01")).is_ok());
        let error = evidence.verify_at(&verifier, at("2026-12-26")).unwrap_err();
        assert!(
            error.starts_with("DoH a.example: the certificate was not valid at the reported time"),
            "{error}"
        );
        assert!(error.contains("expired"), "{error}");
        assert!(evidence.verify_at(&verifier, at("2019-06-01")).unwrap_err().contains("not valid yet"));
    }

    #[test]
    fn the_deferred_check_still_checks_the_name_and_the_issuer() {
        let pki = Pki::new();
        let chain = pki.chain("a.example", "2020-01-01", "2100-01-01", &[]);
        let deferred = Deferred(pki.verifier());
        let wrong_name =
            deferred.verify_server_cert(&chain[0], &[], &name("b.example"), &[], UnixTime::now());
        assert!(wrong_name.unwrap_err().to_string().contains("not valid for name"));
        let other = Pki::new().chain("a.example", "2020-01-01", "2100-01-01", &[]);
        let untrusted = deferred.verify_server_cert(&other[0], &[], &name("a.example"), &[], UnixTime::now());
        assert!(untrusted.unwrap_err().to_string().contains("UnknownIssuer"));
    }

    #[test]
    fn a_sent_certificate_off_the_path_changes_nothing() {
        // A server that also sends an unrelated, long expired certificate (a superseded
        // cross-signature left in its chain file).
        let pki = Pki::new();
        let stray = Pki::new().chain("stray.example", "2010-01-01", "2011-01-01", &[]).remove(0);
        let chain = pki.chain("a.example", "2020-01-01", "2100-01-01", &[stray]);
        assert_eq!(chain.len(), 2);
        let verifier = pki.verifier();
        let deferred = Deferred(verifier.clone());
        assert!(
            deferred
                .verify_server_cert(&chain[0], &chain[1..], &name("a.example"), &[], UnixTime::now())
                .is_ok()
        );
        let mut evidence = Evidence::default();
        evidence.record("DoH".to_string(), chain, name("a.example"));
        assert!(evidence.verify_at(&verifier, at("2026-12-26")).is_ok());
    }

    #[test]
    fn every_recorded_chain_is_checked_and_named() {
        let pki = Pki::new();
        let verifier = pki.verifier();
        let mut evidence = Evidence::default();
        assert!(evidence.verify_at(&verifier, at("2026-12-26")).unwrap_err().contains("nothing vouches"));
        evidence.record(
            "DoH a".to_string(),
            pki.chain("a.example", "2020-01-01", "2100-01-01", &[]),
            name("a.example"),
        );
        evidence.record(
            "NTS-KE b".to_string(),
            pki.chain("b.example", "2020-01-01", "2021-01-01", &[]),
            name("b.example"),
        );
        let error = evidence.verify_at(&verifier, at("2026-12-26")).unwrap_err();
        assert!(error.starts_with("NTS-KE b:"), "{error}");
        assert!(evidence.verify_at(&verifier, -1).unwrap_err().contains("before 1970"));
    }
}
