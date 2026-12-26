//! Generates the built-in trust anchors from the CA bundle named by ROUTER_CONTROL_CA_BUNDLE
//! (nixpkgs' cacert, nix/router-control.nix): only the parts certificate verification uses
//! (subject, public key, name constraints), which take about half the space of the
//! certificates.

use std::fmt::Write as _;
use std::path::Path;

use rustls_pki_types::CertificateDer;
use rustls_pki_types::pem::PemObject;

fn bytes(data: &[u8]) -> String {
    let mut literal = String::from("b\"");
    for byte in data {
        write!(literal, "\\x{byte:02x}").unwrap();
    }
    literal.push('"');
    literal
}

fn main() {
    println!("cargo::rerun-if-env-changed=ROUTER_CONTROL_CA_BUNDLE");
    println!("cargo::rerun-if-env-changed=ROUTER_CONTROL_SETTINGS");
    let bundle = std::env::var("ROUTER_CONTROL_CA_BUNDLE")
        .expect("ROUTER_CONTROL_CA_BUNDLE must name the CA bundle to build in (PEM)");
    println!("cargo::rerun-if-changed={bundle}");

    let mut anchors = String::new();
    let mut count = 0;
    let certificates = CertificateDer::pem_file_iter(&bundle).unwrap_or_else(|e| panic!("{bundle}: {e}"));
    for (index, certificate) in certificates.enumerate() {
        let certificate = certificate.unwrap_or_else(|e| panic!("{bundle}: certificate {index}: {e}"));
        match webpki::anchor_from_trusted_cert(&certificate) {
            Ok(anchor) => {
                let constraints = anchor
                    .name_constraints
                    .as_ref()
                    .map_or("None".to_string(), |c| format!("Some(Der::from_slice({}))", bytes(c.as_ref())));
                writeln!(
                    anchors,
                    "    TrustAnchor {{ subject: Der::from_slice({}), subject_public_key_info: Der::from_slice({}), name_constraints: {constraints} }},",
                    bytes(anchor.subject.as_ref()),
                    bytes(anchor.subject_public_key_info.as_ref()),
                )
                .unwrap();
                count += 1;
            }
            Err(e) => println!("cargo::warning=skipping certificate {index} of {bundle}: {e}"),
        }
    }
    assert!(count > 0, "no usable certificates in {bundle}");

    let out = Path::new(&std::env::var("OUT_DIR").unwrap()).join("anchors.rs");
    std::fs::write(out, format!("pub static BUILT_IN: &[TrustAnchor<'static>] = &[\n{anchors}];\n")).unwrap();
}
