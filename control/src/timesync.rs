//! The time sync: both sets at once, each from a hostname to an offset whose certificates were
//! verified at the time it reported, then the decision and the step.

use std::future::Future;
use std::net::IpAddr;
use std::sync::Arc;
use std::time::Duration;

use rustls::ClientConfig;
use tokio::time::timeout;

use crate::config::{DohServer, NtsServer};
use crate::decide::{self, SECOND, seconds};
use crate::eyeballs::Addresses;
use crate::pick::Set;
use crate::verify::{Evidence, Verifier};
use crate::{doh, nts, ntske, tls};

/// A set that takes longer than this fails.
pub const SET_TIMEOUT: Duration = Duration::from_secs(60);

pub struct Context {
    pub doh: &'static [DohServer],
    pub nts: &'static [NtsServer],
    pub verifier: Arc<Verifier>,
    pub doh_tls: Arc<ClientConfig>,
    pub nts_tls: Arc<ClientConfig>,
    /// No reported time before this (Unix seconds) is believed.
    pub floor: i64,
}

impl Context {
    pub fn describe(&self, set: Set) -> String {
        format!("{} and {}", self.doh[set.doh].host, self.nts[set.nts].host)
    }
}

/// One set: the offset of the local clock according to its NTS server.
///
/// All DNS lookups go to the set's DoH server. The offset counts only once the reported time
/// is not before the floor and every certificate seen on the way was valid at that time.
pub async fn measure(context: &Context, number: usize, set: Set) -> Result<i64, String> {
    let log = |message: String| eprintln!("time sync: set {number}: {message}");
    let doh = &context.doh[set.doh];
    let nts = &context.nts[set.nts];
    let mut evidence = Evidence::default();

    let resolver = doh::connect(doh, &context.doh_tls).await?;
    let link = &resolver.connection;
    log(format!("DoH {} at {} ({})", doh.host, link.peer, link.description));
    evidence.record(format!("DoH {}", doh.host), link.chain.clone(), tls::server_name(doh.host)?);

    let addresses = resolver.resolve(nts.host).await?;
    log(format!("{} is {}", nts.host, addresses.describe()));
    let session = ntske::establish(&context.nts_tls, nts.host, addresses).await?;
    log(format!("NTS-KE {} at {} ({})", nts.host, session.peer, session.description));
    evidence.record(format!("NTS-KE {}", nts.host), session.chain.clone(), tls::server_name(nts.host)?);

    // Without a server named in the agreement, the NTP server is the NTS-KE server's address.
    let servers = match &session.agreement.server {
        None => Addresses::known(vec![session.peer.ip()]),
        Some(server) => match server.parse::<IpAddr>() {
            Ok(address) => Addresses::known(vec![address]),
            Err(_) => {
                let addresses = resolver.resolve(server).await?;
                log(format!("{server} (the NTP server of {}) is {}", nts.host, addresses.describe()));
                addresses
            }
        },
    };
    let port = session.agreement.port.unwrap_or(nts::NTP_PORT);
    let (server, sample) = ntske::ask_time(&session, servers, port).await?;
    let offset = sample.offset()?;
    log(format!("NTP {server}: offset {}", seconds(offset)));

    let reported = sample.reply.transmit.div_euclid(SECOND);
    if reported < context.floor {
        return Err(format!(
            "{} reported the time {reported}, before the earliest believable time {}",
            nts.host, context.floor
        ));
    }
    evidence.verify_at(&context.verifier, reported)?;
    Ok(offset)
}

/// Measure both sets at once, each within `SET_TIMEOUT`; the step, if every set succeeded and
/// the offsets may be believed.
pub async fn run<F, Fut>(sets: [Set; 2], synced: bool, measure: F) -> Result<i64, String>
where
    F: Fn(usize, Set) -> Fut,
    Fut: Future<Output = Result<i64, String>>,
{
    let within = |number, set| {
        let measuring = measure(number, set);
        async move {
            timeout(SET_TIMEOUT, measuring)
                .await
                .unwrap_or_else(|_| Err(format!("took more than {} s", SET_TIMEOUT.as_secs())))
        }
    };
    let (first, second) = tokio::join!(within(1, sets[0]), within(2, sets[1]));
    match (first, second) {
        (Ok(first), Ok(second)) => decide::step(&[first, second], synced),
        (first, second) => {
            let failures: Vec<String> = [first, second]
                .into_iter()
                .enumerate()
                .filter_map(|(i, result)| result.err().map(|e| format!("set {}: {e}", i + 1)))
                .collect();
            Err(failures.join("; "))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::time::{Instant, sleep};

    const A: Set = Set { doh: 0, nts: 0 };
    const B: Set = Set { doh: 1, nts: 1 };

    async fn fake(result: Result<i64, &'static str>, after: Duration) -> Result<i64, String> {
        sleep(after).await;
        result.map_err(str::to_string)
    }

    #[tokio::test(start_paused = true)]
    async fn both_sets_run_at_once_and_their_median_is_the_step() {
        let start = Instant::now();
        let step = run([A, B], false, |n, _| fake(Ok(n as i64 * SECOND), Duration::from_secs(5))).await;
        assert_eq!(step, Ok(SECOND + SECOND / 2));
        assert_eq!(start.elapsed(), Duration::from_secs(5));
    }

    #[tokio::test(start_paused = true)]
    async fn a_set_taking_longer_than_a_minute_fails_the_run() {
        let start = Instant::now();
        let result =
            run([A, B], false, |n, _| fake(Ok(0), Duration::from_secs(if n == 2 { 3600 } else { 1 }))).await;
        assert_eq!(result, Err("set 2: took more than 60 s".to_string()));
        assert_eq!(start.elapsed(), SET_TIMEOUT);
        // Just under the limit is fine.
        assert_eq!(run([A, B], false, |_, _| fake(Ok(0), Duration::from_secs(59))).await, Ok(0));
    }

    #[tokio::test(start_paused = true)]
    async fn every_failure_is_reported() {
        let result =
            run([A, B], false, |n, _| fake(Err(if n == 1 { "x" } else { "y" }), Duration::ZERO)).await;
        assert_eq!(result, Err("set 1: x; set 2: y".to_string()));
        let result =
            run([A, B], false, |n, _| fake(if n == 1 { Ok(0) } else { Err("y") }, Duration::ZERO)).await;
        assert_eq!(result, Err("set 2: y".to_string()));
    }

    #[tokio::test(start_paused = true)]
    async fn the_decision_applies_to_the_measured_offsets() {
        let disagree = run([A, B], false, |n, _| fake(Ok(n as i64 * 11 * SECOND), Duration::ZERO)).await;
        assert!(disagree.unwrap_err().contains("do not agree"));
        let far = |_, _| fake(Ok(-30 * SECOND), Duration::ZERO);
        assert!(run([A, B], true, far).await.unwrap_err().contains("synchronized"));
        assert_eq!(run([A, B], false, far).await, Ok(-30 * SECOND));
    }

    #[tokio::test(start_paused = true)]
    async fn each_set_is_measured_with_its_own_providers() {
        let seen = std::cell::RefCell::new(Vec::new());
        let _ = run([A, B], false, |n, set| {
            seen.borrow_mut().push((n, set));
            fake(Ok(0), Duration::ZERO)
        })
        .await;
        assert_eq!(seen.take(), [(1, A), (2, B)]);
    }
}
