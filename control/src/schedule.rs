//! When the time sync runs, and whether the clock counts as synchronized.
//!
//! Measured with the monotonic clock (tokio's `Instant`), which a step of the system clock
//! does not move. Nothing is persisted: a restarted program starts unsynchronized.

use std::future::Future;
use std::time::Duration;

use tokio::time::{Instant, sleep};

/// After a successful run, the next one starts this long after it finished.
pub const INTERVAL: Duration = Duration::from_secs(60 * 60);
/// After a failed run, the next one starts this long after it finished.
pub const RETRY: Duration = Duration::from_secs(60);
/// The clock counts as synchronized for this long after a successful run.
pub const SYNCED_FOR: Duration = Duration::from_secs(120 * 60);

pub fn synced(last_success: Option<Instant>, now: Instant) -> bool {
    last_success.is_some_and(|at| now.duration_since(at) < SYNCED_FOR)
}

pub fn delay_after(success: bool) -> Duration {
    if success { INTERVAL } else { RETRY }
}

/// Run `sync` right away and then forever: `INTERVAL` after a run that succeeded, `RETRY`
/// after one that failed. `sync` is told whether the clock counts as synchronized and
/// returns whether it succeeded.
pub async fn forever<F, Fut>(mut sync: F) -> !
where
    F: FnMut(bool) -> Fut,
    Fut: Future<Output = bool>,
{
    let mut last_success = None;
    loop {
        let succeeded = sync(synced(last_success, Instant::now())).await;
        let finished = Instant::now();
        if succeeded {
            last_success = Some(finished);
        }
        sleep(delay_after(succeeded)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use std::rc::Rc;

    const MINUTE: Duration = Duration::from_secs(60);

    #[test]
    fn synchronized_means_a_success_in_the_last_two_hours() {
        let start = Instant::now();
        assert!(!synced(None, start));
        assert!(synced(Some(start), start));
        assert!(synced(Some(start), start + 119 * MINUTE));
        assert!(!synced(Some(start), start + 120 * MINUTE));
    }

    /// Runs `forever` for `hours` of virtual time with runs that take `run_time` and succeed
    /// as `outcome` says (by run number); returns (start minute, synced) of every run.
    async fn timeline(hours: u64, run_time: Duration, outcome: fn(usize) -> bool) -> Vec<(u64, bool)> {
        let start = Instant::now();
        let runs = Rc::new(RefCell::new(Vec::new()));
        let recorded = runs.clone();
        let sync = move |synced: bool| {
            let recorded = recorded.clone();
            async move {
                let number = recorded.borrow().len();
                recorded.borrow_mut().push((start.elapsed().as_secs() / 60, synced));
                sleep(run_time).await;
                outcome(number)
            }
        };
        let _ = tokio::time::timeout(Duration::from_secs(hours * 3600), forever(sync)).await;
        runs.take()
    }

    #[tokio::test(start_paused = true)]
    async fn runs_at_start_then_hourly_after_each_finished_run() {
        let runs = timeline(4, 2 * MINUTE, |_| true).await;
        assert_eq!(runs, [(0, false), (62, true), (124, true), (186, true)]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_run_is_retried_a_minute_after_it_finished() {
        let runs = timeline(2, 30 * Duration::from_secs(1), |n| n >= 3).await;
        assert_eq!(runs.iter().map(|r| r.0).take(5).collect::<Vec<_>>(), [0, 1, 3, 4, 65]);
        assert!(runs.iter().all(|(minute, synced)| !synced || *minute >= 65));
    }

    #[tokio::test(start_paused = true)]
    async fn the_clock_stops_counting_as_synchronized_two_hours_after_the_last_success() {
        // Succeeds once, then fails every minute.
        let runs = timeline(3, Duration::ZERO, |n| n == 0).await;
        let synced_at = |minute| runs.iter().find(|r| r.0 == minute).map(|r| r.1);
        assert_eq!(synced_at(0), Some(false));
        assert_eq!(synced_at(60), Some(true));
        assert_eq!(synced_at(119), Some(true));
        assert_eq!(synced_at(120), Some(false));
        assert_eq!(synced_at(121), Some(false));
    }
}
