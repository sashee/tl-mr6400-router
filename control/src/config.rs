//! The built-in configuration, generated from nix/settings.nix (nix/router-control.nix): the
//! providers, the floor for the reported time, and where the upgrade looks for new builds.

use std::net::IpAddr;

pub struct DohServer {
    pub host: &'static str,
    pub path: &'static str,
    pub operator: &'static str,
    pub addresses: &'static [&'static str],
}

pub struct NtsServer {
    pub host: &'static str,
    pub operator: &'static str,
}

/// The repository whose builds the upgrade installs: `branch`'s newest commit, and the file
/// `file` of that commit's release.
pub struct Upgrade {
    pub host: &'static str,
    /// owner/name
    pub repository: &'static str,
    pub branch: &'static str,
    pub file: &'static str,
}

// FLOOR: i64, DOH_SERVERS: &[DohServer], NTS_SERVERS: &[NtsServer], UPGRADE: Upgrade
include!(env!("ROUTER_CONTROL_SETTINGS"));

impl DohServer {
    pub fn addresses(&self) -> Result<Vec<IpAddr>, String> {
        self.addresses
            .iter()
            .map(|a| a.parse().map_err(|_| format!("{}: {a:?} is not an IP address", self.host)))
            .collect()
    }
}

pub fn doh_operators() -> Vec<&'static str> {
    DOH_SERVERS.iter().map(|s| s.operator).collect()
}

pub fn nts_operators() -> Vec<&'static str> {
    NTS_SERVERS.iter().map(|s| s.operator).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_doh_server_has_usable_addresses_of_both_families() {
        for server in DOH_SERVERS {
            let addresses = server.addresses().unwrap();
            assert!(addresses.iter().any(IpAddr::is_ipv4), "{} has no IPv4 address", server.host);
            assert!(addresses.iter().any(IpAddr::is_ipv6), "{} has no IPv6 address", server.host);
            assert!(server.path.starts_with('/'), "{}: path {:?}", server.host, server.path);
            assert!(crate::tls::server_name(server.host).is_ok());
        }
    }

    #[test]
    fn hosts_are_valid_and_distinct() {
        let hosts: Vec<&str> =
            DOH_SERVERS.iter().map(|s| s.host).chain(NTS_SERVERS.iter().map(|s| s.host)).collect();
        for (i, host) in hosts.iter().enumerate() {
            assert!(crate::tls::server_name(host).is_ok(), "{host}");
            assert!(!hosts[..i].contains(host), "{host} is listed twice");
        }
    }

    #[test]
    fn two_independent_sets_can_be_chosen() {
        assert!(!crate::pick::choices(&doh_operators(), &nts_operators()).is_empty());
    }

    #[test]
    fn the_upgrade_source_makes_valid_urls() {
        assert!(crate::tls::server_name(UPGRADE.host).is_ok());
        let parts: Vec<&str> = UPGRADE.repository.split('/').collect();
        assert!(parts.len() == 2 && parts.iter().all(|p| !p.is_empty()), "{}", UPGRADE.repository);
        let safe = |s: &str| s.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_./".contains(&b));
        for part in [UPGRADE.repository, UPGRADE.branch, UPGRADE.file] {
            assert!(!part.is_empty() && safe(part) && !part.contains(".."), "{part:?}");
        }
        assert!(!UPGRADE.file.contains('/'), "{}", UPGRADE.file);
    }

    #[test]
    fn the_floor_is_a_recent_time() {
        // After this program was written (2026-12), and before the far future.
        const { assert!(FLOOR > 1_798_000_000 - 30 * 86_400 && FLOOR < 4_102_444_800) };
    }
}
