//! Happy Eyeballs (RFC 8305): IPv6 first, falling back to IPv4 without waiting for a timeout.
//!
//! The same racing serves TCP connections and NTP requests over UDP.

use std::future::{Future, poll_fn};
use std::net::IpAddr;
use std::pin::Pin;
use std::task::Poll;
use std::time::Duration;

use tokio::time::{Instant, sleep_until, timeout};

/// RFC 8305 §5: how long an attempt runs alone before the next one starts.
pub const CONNECTION_ATTEMPT_DELAY: Duration = Duration::from_millis(250);
/// RFC 8305 §3: when the A answer comes first, how long to wait for the AAAA answer.
pub const RESOLUTION_DELAY: Duration = Duration::from_millis(50);

type Pending<'a> = Pin<Box<dyn Future<Output = Result<Vec<IpAddr>, String>> + 'a>>;

/// The addresses of a name: those known now, and those of a query still running.
pub struct Addresses<'a> {
    pub now: Vec<IpAddr>,
    pub later: Option<Pending<'a>>,
}

impl Addresses<'_> {
    pub fn known(now: Vec<IpAddr>) -> Self {
        Self { now, later: None }
    }

    /// For the log.
    pub fn describe(&self) -> String {
        let now: Vec<String> = self.now.iter().map(IpAddr::to_string).collect();
        let later = if self.later.is_some() { " (the other family's answer is still coming)" } else { "" };
        format!("{}{later}", now.join(", "))
    }
}

/// RFC 8305 §4: the addresses with the families interleaved, starting with IPv6, each family
/// in its original order and without duplicates.
pub fn order(addresses: &[IpAddr]) -> Vec<IpAddr> {
    interleave(addresses, true)
}

fn interleave(addresses: &[IpAddr], ipv6_first: bool) -> Vec<IpAddr> {
    let mut unique: Vec<IpAddr> = Vec::new();
    for address in addresses {
        if !unique.contains(address) {
            unique.push(*address);
        }
    }
    let (v6, v4): (Vec<IpAddr>, Vec<IpAddr>) = unique.into_iter().partition(IpAddr::is_ipv6);
    let (mut first, mut second) = if ipv6_first { (v6, v4) } else { (v4, v6) };
    first.reverse();
    second.reverse();
    let mut ordered = Vec::new();
    while !first.is_empty() || !second.is_empty() {
        ordered.extend(first.pop().or_else(|| second.pop()));
        std::mem::swap(&mut first, &mut second);
    }
    ordered
}

/// RFC 8305 §3: the AAAA and the A query run at once. A positive AAAA answer is used at once,
/// with the A answer joining when it arrives; a positive A answer first waits
/// `RESOLUTION_DELAY` for the AAAA answer.
pub async fn resolve<'a, V6, V4>(aaaa: V6, a: V4) -> Result<Addresses<'a>, String>
where
    V6: Future<Output = Result<Vec<IpAddr>, String>> + 'a,
    V4: Future<Output = Result<Vec<IpAddr>, String>> + 'a,
{
    let mut aaaa: Pending<'a> = Box::pin(aaaa);
    let mut a: Pending<'a> = Box::pin(a);
    let both_failed = |v6: String, v4: String| format!("AAAA: {v6}; A: {v4}");
    tokio::select! {
        v6 = &mut aaaa => match v6 {
            Ok(v6) => Ok(Addresses { now: v6, later: Some(a) }),
            Err(v6) => a.await.map(Addresses::known).map_err(|v4| both_failed(v6, v4)),
        },
        v4 = &mut a => match v4 {
            Ok(v4) => Ok(match timeout(RESOLUTION_DELAY, &mut aaaa).await {
                Ok(Ok(v6)) => Addresses::known(v6.into_iter().chain(v4).collect()),
                Ok(Err(_)) => Addresses::known(v4),
                Err(_) => Addresses { now: v4, later: Some(aaaa) },
            }),
            Err(v4) => aaaa.await.map(Addresses::known).map_err(|v6| both_failed(v6, v4)),
        },
    }
}

/// RFC 8305 §5: try the addresses in `order`, starting the next attempt
/// `CONNECTION_ATTEMPT_DELAY` after the previous one or as soon as it fails, until one
/// succeeds. Addresses that arrive later join the queue. The first success wins and the other
/// attempts are dropped; all failures if none succeeds. `attempt` gets the address and the
/// number of the attempt.
pub async fn race<T, F, Fut>(
    addresses: Addresses<'_>,
    attempt: F,
) -> Result<(IpAddr, T), Vec<(String, String)>>
where
    F: Fn(IpAddr, usize) -> Fut,
    Fut: Future<Output = Result<T, String>>,
{
    let Addresses { now, mut later } = addresses;
    let mut waiting = order(&now);
    let mut tried: Vec<IpAddr> = Vec::new();
    let mut running: Vec<(IpAddr, Pin<Box<Fut>>)> = Vec::new();
    let mut failures = Vec::new();
    let mut next = Instant::now();
    loop {
        if Instant::now() >= next && !waiting.is_empty() {
            let address = waiting.remove(0);
            running.push((address, Box::pin(attempt(address, tried.len()))));
            tried.push(address);
            next = Instant::now() + CONNECTION_ATTEMPT_DELAY;
        }
        if running.is_empty() && waiting.is_empty() && later.is_none() {
            return Err(failures);
        }
        enum Event<T> {
            Finished(usize, Result<T, String>),
            Arrived(Result<Vec<IpAddr>, String>),
            Due,
        }
        let mut due = Box::pin(sleep_until(next));
        let event = poll_fn(|cx| {
            for (i, (_, attempt)) in running.iter_mut().enumerate() {
                if let Poll::Ready(result) = attempt.as_mut().poll(cx) {
                    return Poll::Ready(Event::Finished(i, result));
                }
            }
            if let Some(Poll::Ready(result)) = later.as_mut().map(|l| l.as_mut().poll(cx)) {
                return Poll::Ready(Event::Arrived(result));
            }
            if !waiting.is_empty() && due.as_mut().poll(cx).is_ready() {
                return Poll::Ready(Event::Due);
            }
            Poll::Pending
        })
        .await;
        match event {
            Event::Finished(i, Ok(value)) => return Ok((running.swap_remove(i).0, value)),
            Event::Finished(i, Err(error)) => {
                failures.push((running.swap_remove(i).0.to_string(), error));
                next = Instant::now();
            }
            Event::Arrived(result) => {
                later = None;
                match result {
                    Ok(arrived) => {
                        // Interleaved on from the family tried last.
                        waiting.extend(arrived.into_iter().filter(|a| !tried.contains(a)));
                        waiting = interleave(&waiting, tried.last().is_none_or(IpAddr::is_ipv4));
                    }
                    Err(error) => failures.push(("the other address family".to_string(), error)),
                }
                if running.is_empty() {
                    next = Instant::now();
                }
            }
            Event::Due => {}
        }
    }
}

/// The failures of `race`, for a message.
pub fn describe(failures: &[(String, String)]) -> String {
    if failures.is_empty() {
        return "no addresses to try".to_string();
    }
    let all: Vec<String> = failures.iter().map(|(target, error)| format!("{target}: {error}")).collect();
    all.join("; ")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use tokio::time::sleep;

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    #[test]
    fn families_are_interleaved_starting_with_ipv6() {
        let given = [ip("1.1.1.1"), ip("1.0.0.1"), ip("2606::1"), ip("2606::2"), ip("2606::3")];
        assert_eq!(
            order(&given),
            [ip("2606::1"), ip("1.1.1.1"), ip("2606::2"), ip("1.0.0.1"), ip("2606::3")]
        );
        assert_eq!(order(&[ip("1.1.1.1"), ip("1.0.0.1")]), [ip("1.1.1.1"), ip("1.0.0.1")]);
        assert_eq!(order(&[ip("::1"), ip("1.1.1.1"), ip("::1")]), [ip("::1"), ip("1.1.1.1")]);
        assert!(order(&[]).is_empty());
        assert_eq!(
            interleave(&[ip("::1"), ip("::2"), ip("1.1.1.1")], false),
            [ip("1.1.1.1"), ip("::1"), ip("::2")]
        );
    }

    /// What each address does when tried: (address, after ms, result).
    type Script = [(&'static str, u64, Result<u32, &'static str>)];

    async fn later(
        after: u64,
        result: Result<&'static [&'static str], &'static str>,
    ) -> Result<Vec<IpAddr>, String> {
        sleep(Duration::from_millis(after)).await;
        result.map(|list| list.iter().map(|s| ip(s)).collect()).map_err(str::to_string)
    }

    /// Race the addresses of `script`: those in `now` at once, plus `late` ones. The result,
    /// (address, ms since the start, attempt number) of every attempt, and the time taken.
    async fn run(
        script: &Script,
        now: &[&str],
        late: Option<Pending<'static>>,
    ) -> (Result<(IpAddr, u32), Vec<(String, String)>>, Vec<(IpAddr, u128, usize)>, u128) {
        let origin = Instant::now();
        let started = RefCell::new(Vec::new());
        let addresses = Addresses { now: now.iter().map(|s| ip(s)).collect(), later: late };
        let result = race(addresses, |address, number| {
            started.borrow_mut().push((address, origin.elapsed().as_millis(), number));
            let (_, after, result) = *script.iter().find(|s| ip(s.0) == address).unwrap();
            async move {
                sleep(Duration::from_millis(after)).await;
                result.map_err(str::to_string)
            }
        })
        .await;
        (result, started.take(), origin.elapsed().as_millis())
    }

    #[tokio::test(start_paused = true)]
    async fn a_fast_first_attempt_wins_alone() {
        let (result, started, took) =
            run(&[("::1", 100, Ok(6)), ("1.1.1.1", 10, Ok(4))], &["1.1.1.1", "::1"], None).await;
        assert_eq!(result, Ok((ip("::1"), 6)));
        assert_eq!(started, [(ip("::1"), 0, 0)]);
        assert_eq!(took, 100);
    }

    #[tokio::test(start_paused = true)]
    async fn a_hanging_first_attempt_gets_company_after_the_delay() {
        let (result, started, took) =
            run(&[("::1", 10_000, Ok(6)), ("1.1.1.1", 30, Ok(4))], &["::1", "1.1.1.1"], None).await;
        assert_eq!(result, Ok((ip("1.1.1.1"), 4)));
        assert_eq!(started, [(ip("::1"), 0, 0), (ip("1.1.1.1"), 250, 1)]);
        assert_eq!(took, 280);
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_attempt_starts_the_next_at_once() {
        let (result, started, _) =
            run(&[("::1", 5, Err("unreachable")), ("1.1.1.1", 20, Ok(4))], &["::1", "1.1.1.1"], None).await;
        assert_eq!(result, Ok((ip("1.1.1.1"), 4)));
        assert_eq!(started, [(ip("::1"), 0, 0), (ip("1.1.1.1"), 5, 1)]);
    }

    #[tokio::test(start_paused = true)]
    async fn an_earlier_attempt_can_still_win() {
        let script = [("::1", 300, Ok(1)), ("1.1.1.1", 10_000, Ok(2)), ("::2", 10_000, Ok(3))];
        let (result, started, took) = run(&script, &["::1", "::2", "1.1.1.1"], None).await;
        assert_eq!(result, Ok((ip("::1"), 1)));
        assert_eq!(started, [(ip("::1"), 0, 0), (ip("1.1.1.1"), 250, 1)]);
        assert_eq!(took, 300);
    }

    #[tokio::test(start_paused = true)]
    async fn all_failures_are_reported() {
        let script = [("::1", 1, Err("refused")), ("1.1.1.1", 2, Err("timed out"))];
        let (result, _, _) = run(&script, &["::1", "1.1.1.1"], None).await;
        assert_eq!(describe(&result.unwrap_err()), "::1: refused; 1.1.1.1: timed out");
        assert_eq!(describe(&[]), "no addresses to try");
    }

    #[tokio::test(start_paused = true)]
    async fn addresses_arriving_later_are_tried_when_the_first_ones_failed() {
        // An IPv4-only host: the AAAA answer came first, its addresses fail at once, and the
        // A answer arrives later.
        let script = [("::1", 1, Err("network unreachable")), ("1.1.1.1", 20, Ok(4))];
        let (result, started, _) = run(&script, &["::1"], Some(Box::pin(later(100, Ok(&["1.1.1.1"]))))).await;
        assert_eq!(result, Ok((ip("1.1.1.1"), 4)));
        assert_eq!(started, [(ip("::1"), 0, 0), (ip("1.1.1.1"), 100, 1)]);
    }

    #[tokio::test(start_paused = true)]
    async fn addresses_arriving_later_wait_their_turn() {
        let script = [("::1", 10_000, Ok(6)), ("::2", 10_000, Ok(7)), ("1.1.1.1", 20, Ok(4))];
        let late = Some(Box::pin(later(100, Ok(&["1.1.1.1", "::1"]))) as Pending);
        let (result, started, _) = run(&script, &["::1", "::2"], late).await;
        assert_eq!(result, Ok((ip("1.1.1.1"), 4)));
        // The IPv4 address goes before the second IPv6 address, and ::1 is not tried twice.
        assert_eq!(started, [(ip("::1"), 0, 0), (ip("1.1.1.1"), 250, 1)]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_later_answer_is_reported() {
        let script = [("::1", 1, Err("network unreachable"))];
        let (result, _, _) = run(&script, &["::1"], Some(Box::pin(later(50, Err("no A records"))))).await;
        assert_eq!(
            describe(&result.unwrap_err()),
            "::1: network unreachable; the other address family: no A records"
        );
    }

    async fn answer(
        after: u64,
        result: Result<&'static [&'static str], &'static str>,
    ) -> Result<Vec<IpAddr>, String> {
        later(after, result).await
    }

    async fn resolved(addresses: Addresses<'_>) -> (Vec<IpAddr>, Option<Result<Vec<IpAddr>, String>>) {
        let later = match addresses.later {
            Some(pending) => Some(pending.await),
            None => None,
        };
        (addresses.now, later)
    }

    #[tokio::test(start_paused = true)]
    async fn a_positive_aaaa_answer_is_used_at_once_and_the_a_answer_follows() {
        let origin = Instant::now();
        let addresses = resolve(answer(10, Ok(&["::1"])), answer(500, Ok(&["1.1.1.1"]))).await.unwrap();
        assert_eq!(origin.elapsed().as_millis(), 10);
        assert_eq!(resolved(addresses).await, (vec![ip("::1")], Some(Ok(vec![ip("1.1.1.1")]))));
    }

    #[tokio::test(start_paused = true)]
    async fn an_early_a_answer_waits_briefly_for_the_aaaa_answer() {
        let addresses = resolve(answer(30, Ok(&["::1"])), answer(10, Ok(&["1.1.1.1"]))).await.unwrap();
        assert_eq!(resolved(addresses).await, (vec![ip("::1"), ip("1.1.1.1")], None));
        let origin = Instant::now();
        let addresses = resolve(answer(500, Ok(&["::1"])), answer(10, Ok(&["1.1.1.1"]))).await.unwrap();
        assert_eq!(origin.elapsed().as_millis(), 60);
        assert_eq!(resolved(addresses).await, (vec![ip("1.1.1.1")], Some(Ok(vec![ip("::1")]))));
        let addresses =
            resolve(answer(20, Err("no AAAA records")), answer(10, Ok(&["1.1.1.1"]))).await.unwrap();
        assert_eq!(resolved(addresses).await, (vec![ip("1.1.1.1")], None));
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_family_waits_for_the_other() {
        let addresses =
            resolve(answer(5, Err("no AAAA records")), answer(1_000, Ok(&["1.1.1.1"]))).await.unwrap();
        assert_eq!(resolved(addresses).await, (vec![ip("1.1.1.1")], None));
        let addresses = resolve(answer(1_000, Ok(&["::1"])), answer(5, Err("no A records"))).await.unwrap();
        assert_eq!(resolved(addresses).await, (vec![ip("::1")], None));
        let error = resolve(answer(5, Err("x")), answer(6, Err("y"))).await.err().unwrap();
        assert_eq!(error, "AAAA: x; A: y");
    }
}
