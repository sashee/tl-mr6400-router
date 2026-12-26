//! The trusted CAs: built in from nixpkgs' CA bundle (build.rs), plus those of a file given on
//! the command line.

use std::path::Path;

use rustls::RootCertStore;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, Der, TrustAnchor};

include!(concat!(env!("OUT_DIR"), "/anchors.rs"));

/// The built-in trust anchors and the CA certificates in `extra` (PEM).
pub fn roots(extra: Option<&Path>) -> Result<RootCertStore, String> {
    let mut store = RootCertStore { roots: BUILT_IN.to_vec() };
    if let Some(path) = extra {
        let what = path.display();
        let before = store.roots.len();
        for certificate in CertificateDer::pem_file_iter(path).map_err(|e| format!("{what}: {e}"))? {
            let certificate = certificate.map_err(|e| format!("{what}: {e}"))?;
            store.add(certificate).map_err(|e| format!("{what}: {e}"))?;
        }
        if store.roots.len() == before {
            return Err(format!("{what}: no certificates"));
        }
    }
    Ok(store)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_certificate_of_the_bundle_is_built_in() {
        let bundle = std::fs::read_to_string(env!("ROUTER_CONTROL_CA_BUNDLE")).unwrap();
        assert_eq!(BUILT_IN.len(), bundle.matches("-----BEGIN CERTIFICATE-----").count());
        assert!(BUILT_IN.len() > 100, "only {} CAs", BUILT_IN.len());
    }

    #[test]
    fn well_known_roots_are_among_them() {
        let names = |anchor: &TrustAnchor| String::from_utf8_lossy(anchor.subject.as_ref()).into_owned();
        for root in ["ISRG Root X1", "DigiCert Global Root G2", "GTS Root R1"] {
            assert!(BUILT_IN.iter().any(|a| names(a).contains(root)), "{root} is not built in");
        }
    }

    #[test]
    fn a_file_adds_its_certificates() {
        let key = rcgen::KeyPair::generate().unwrap();
        let mut params = rcgen::CertificateParams::new(Vec::new()).unwrap();
        params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Unconstrained);
        let ca = params.self_signed(&key).unwrap();
        let directory = std::env::temp_dir().join(format!("anchors-test-{}", std::process::id()));
        std::fs::create_dir_all(&directory).unwrap();
        let file = directory.join("ca.pem");
        std::fs::write(&file, ca.pem()).unwrap();
        assert_eq!(roots(Some(&file)).unwrap().roots.len(), BUILT_IN.len() + 1);
        assert_eq!(roots(None).unwrap().roots.len(), BUILT_IN.len());

        let empty = directory.join("empty.pem");
        std::fs::write(&empty, "no certificates here\n").unwrap();
        assert!(roots(Some(&empty)).unwrap_err().contains("no certificates"));
        assert!(roots(Some(&directory.join("missing.pem"))).is_err());
    }
}
