//! The crypto provider: rustls with aws-lc-rs, TLS 1.3 cipher suites only, and the
//! post-quantum key exchange X25519MLKEM768 preferred.

use rustls::crypto::CryptoProvider;
use rustls::crypto::aws_lc_rs::{self, cipher_suite, kx_group};

/// X25519MLKEM768 comes first; its X25519 half also goes into the first ClientHello as a key
/// share of its own, so a server without ML-KEM needs no second round trip.
pub fn provider() -> CryptoProvider {
    CryptoProvider {
        cipher_suites: vec![
            // Without AES instructions (the router's CPU), ChaCha20 is the faster one.
            cipher_suite::TLS13_CHACHA20_POLY1305_SHA256,
            cipher_suite::TLS13_AES_128_GCM_SHA256,
            cipher_suite::TLS13_AES_256_GCM_SHA384,
        ],
        kx_groups: vec![kx_group::X25519MLKEM768, kx_group::X25519, kx_group::SECP256R1, kx_group::SECP384R1],
        ..aws_lc_rs::default_provider()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustls::NamedGroup;

    #[test]
    fn the_provider_prefers_the_post_quantum_key_exchange_and_has_only_tls13_suites() {
        let provider = provider();
        let groups: Vec<NamedGroup> = provider.kx_groups.iter().map(|g| g.name()).collect();
        assert_eq!(groups[..2], [NamedGroup::X25519MLKEM768, NamedGroup::X25519]);
        assert!(provider.cipher_suites.iter().all(|s| s.version() == &rustls::version::TLS13));
    }
}
