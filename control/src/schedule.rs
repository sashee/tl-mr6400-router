//! When the time sync and the upgrade run, how often the manually-triggered upgrade's time
//! sync is retried, and whether the clock counts as synchronized.
//!
//! The time sync's intervals are measured with the monotonic clock (tokio's `Instant`), which a
//! step of the system clock does not move. Nothing is persisted: a restarted program starts
//! unsynchronized. The upgrade's time of day is read from the system clock.

use std::future::Future;
use std::time::Duration;

use tokio::sync::watch;
use tokio::time::{Instant, sleep};

use crate::decide::SECOND;

/// After a successful run, the next one starts this long after it finished.
pub const INTERVAL: Duration = Duration::from_secs(60 * 60);
/// After a failed run, the next one starts this long after it finished.
pub const RETRY: Duration = Duration::from_secs(60);
/// The clock counts as synchronized for this long after a successful run.
pub const SYNCED_FOR: Duration = Duration::from_secs(120 * 60);
/// The upgrade runs once per UTC day, when the system clock shows this minute (UTC): 02:16.
pub const UPGRADE_AT: i64 = (2 * 60 + 16) * 60 * SECOND;
/// How many times the manually-triggered upgrade's time sync is retried after failing.
pub const MANUAL_RETRIES: usize = 10;
/// How long after a failed run of the manually-triggered upgrade's time sync the retry starts.
pub const MANUAL_RETRY_WAIT: Duration = Duration::from_secs(5);

const MINUTE: i64 = 60 * SECOND;
const DAY: i64 = 24 * 60 * MINUTE;

pub fn synced(last_success: Option<Instant>, now: Instant) -> bool {
    last_success.is_some_and(|at| now.duration_since(at) < SYNCED_FOR)
}

pub fn delay_after(success: bool) -> Duration {
    if success { INTERVAL } else { RETRY }
}

/// Run `sync` right away and then forever: `INTERVAL` after a run that succeeded, `RETRY`
/// after one that failed. `sync` is told whether the clock counts as synchronized and
/// returns whether it succeeded. When the last success was is published to `last_success`.
pub async fn forever<F, Fut>(mut sync: F, last_success: &watch::Sender<Option<Instant>>) -> !
where
    F: FnMut(bool) -> Fut,
    Fut: Future<Output = bool>,
{
    loop {
        let succeeded = sync(synced(*last_success.borrow(), Instant::now())).await;
        let finished = Instant::now();
        if succeeded {
            last_success.send_replace(Some(finished));
        }
        sleep(delay_after(succeeded)).await;
    }
}

/// Run `sync` until a run succeeds, at most `1 + retries` times, each retry `wait` after the
/// failed run finished; nothing is waited for after the last run. `sync` is given the run's
/// number (0 for the first) and returns whether it succeeded. Whether a run succeeded.
pub async fn retried<F, Fut>(retries: usize, wait: Duration, mut sync: F) -> bool
where
    F: FnMut(usize) -> Fut,
    Fut: Future<Output = bool>,
{
    for run in 0..=retries {
        if run > 0 {
            sleep(wait).await;
        }
        if sync(run).await {
            return true;
        }
    }
    false
}

/// The UTC day (days since 1970) of the system time `now` (Unix nanoseconds), if the clock
/// then shows the upgrade's minute.
pub fn upgrade_day(now: i64) -> Option<i64> {
    let into_day = now.rem_euclid(DAY);
    (UPGRADE_AT..UPGRADE_AT + MINUTE).contains(&into_day).then_some(now.div_euclid(DAY))
}

/// How long to wait before looking at the clock again: until the upgrade's minute starts, but
/// at most a minute, so that a step of the clock is noticed.
pub fn upgrade_wait(now: i64) -> Duration {
    let until = (UPGRADE_AT - now.rem_euclid(DAY)).rem_euclid(DAY);
    let nanos = if until == 0 { MINUTE } else { until.min(MINUTE) };
    Duration::from_nanos(nanos as u64)
}

/// Run `upgrade` once per UTC day, when the system clock (`clock`, Unix nanoseconds) shows
/// the upgrade's minute, forever. A day on which that minute was missed (the program was not
/// running, or the clock was stepped over it) has no upgrade.
pub async fn daily<C, F, Fut>(clock: C, mut upgrade: F) -> !
where
    C: Fn() -> i64,
    F: FnMut() -> Fut,
    Fut: Future<Output = ()>,
{
    let mut last_day = None;
    loop {
        if let Some(day) = upgrade_day(clock())
            && last_day != Some(day)
        {
            last_day = Some(day);
            upgrade().await;
        }
        sleep(upgrade_wait(clock())).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::at;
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
        let (last_success, _) = watch::channel(None);
        let _ = tokio::time::timeout(Duration::from_secs(hours * 3600), forever(sync, &last_success)).await;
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

    #[tokio::test(start_paused = true)]
    async fn the_last_success_is_published() {
        let (last_success, watcher) = watch::channel(None);
        let start = Instant::now();
        let sync = |_| async {
            sleep(MINUTE).await;
            true
        };
        let _ = tokio::time::timeout(Duration::from_secs(90), forever(sync, &last_success)).await;
        assert_eq!(*watcher.borrow(), Some(start + MINUTE));
    }

    /// Runs `retried` with the manually-triggered upgrade's retries and wait, with runs that
    /// take `run_time` and succeed as `outcome` says (by run number); returns its result, the
    /// (number, start second) of every run, and the seconds it took in all.
    async fn manual(run_time: Duration, outcome: fn(usize) -> bool) -> (bool, Vec<(usize, u64)>, u64) {
        let start = Instant::now();
        let runs = Rc::new(RefCell::new(Vec::new()));
        let recorded = runs.clone();
        let sync = move |number: usize| {
            let recorded = recorded.clone();
            async move {
                recorded.borrow_mut().push((number, start.elapsed().as_secs()));
                sleep(run_time).await;
                outcome(number)
            }
        };
        let succeeded = retried(MANUAL_RETRIES, MANUAL_RETRY_WAIT, sync).await;
        (succeeded, runs.take(), start.elapsed().as_secs())
    }

    #[tokio::test(start_paused = true)]
    async fn a_manual_time_sync_that_succeeds_is_not_repeated() {
        assert_eq!(manual(Duration::from_secs(3), |_| true).await, (true, vec![(0, 0)], 3));
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_manual_time_sync_is_retried_5_seconds_after_it_finished() {
        let (succeeded, runs, took) = manual(Duration::from_secs(2), |n| n == 3).await;
        assert!(succeeded);
        assert_eq!(runs, [(0, 0), (1, 7), (2, 14), (3, 21)]);
        assert_eq!(took, 23);
    }

    #[tokio::test(start_paused = true)]
    async fn a_manual_time_sync_is_retried_up_to_10_times() {
        let (succeeded, runs, took) = manual(Duration::ZERO, |_| false).await;
        assert!(!succeeded);
        assert_eq!(runs, (0..=10).map(|n| (n, 5 * n as u64)).collect::<Vec<_>>());
        // No wait after the last run.
        assert_eq!(took, 50);
        // The 11th run may still succeed.
        assert!(manual(Duration::ZERO, |n| n == 10).await.0);
    }

    const S: i64 = SECOND;

    /// Unix nanoseconds of midnight UTC on an ISO date.
    fn midnight(date: &str) -> i64 {
        at(date) * S
    }

    #[test]
    fn the_upgrade_minute_is_02_16_utc() {
        let day = midnight("2026-12-27");
        assert_eq!(upgrade_day(day + UPGRADE_AT), Some(day / (86_400 * S)));
        assert_eq!(upgrade_day(day + UPGRADE_AT + 59 * S + S / 2), Some(day / (86_400 * S)));
        assert_eq!(upgrade_day(day + UPGRADE_AT - 1), None);
        assert_eq!(upgrade_day(day + UPGRADE_AT + 60 * S), None);
        assert_eq!(upgrade_day(day + 14 * 3600 * S + 16 * 60 * S), None);
        // Before 1970, too.
        assert_eq!(upgrade_day(-86_400 * S + UPGRADE_AT), Some(-1));
    }

    #[test]
    fn the_clock_is_looked_at_when_the_minute_starts_and_at_least_every_minute() {
        let day = midnight("2026-12-27");
        let wait = |t: i64| upgrade_wait(day + t).as_nanos() as i64;
        assert_eq!(wait(UPGRADE_AT - 5 * S), 5 * S);
        assert_eq!(wait(UPGRADE_AT - 1), 1);
        assert_eq!(wait(UPGRADE_AT), 60 * S);
        assert_eq!(wait(UPGRADE_AT + 10 * S), 60 * S);
        assert_eq!(wait(0), 60 * S);
    }

    /// Runs `daily` for `hours` of virtual time on a system clock that starts at `start`
    /// (Unix nanoseconds) and is stepped by `steps` (at virtual second, by nanoseconds);
    /// returns the system time of every upgrade.
    async fn upgrades(start: i64, hours: u64, steps: &[(u64, i64)]) -> Vec<i64> {
        let began = Instant::now();
        let steps: Vec<(u64, i64)> = steps.to_vec();
        let clock = move || {
            let elapsed = began.elapsed();
            let offset: i64 =
                steps.iter().filter(|(second, _)| elapsed.as_secs() >= *second).map(|(_, by)| by).sum();
            start + elapsed.as_nanos() as i64 + offset
        };
        let runs = Rc::new(RefCell::new(Vec::new()));
        let recorded = runs.clone();
        let reader = clock.clone();
        let upgrade = move || {
            recorded.borrow_mut().push(reader());
            async { sleep(Duration::from_secs(5)).await }
        };
        let _ = tokio::time::timeout(Duration::from_secs(hours * 3600), daily(clock, upgrade)).await;
        runs.take()
    }

    #[tokio::test(start_paused = true)]
    async fn the_upgrade_runs_once_a_day_at_02_16_utc() {
        let start = midnight("2026-12-27") + 23 * 3600 * S + 59 * 60 * S + 30 * S + 123;
        let runs = upgrades(start, 72, &[]).await;
        let expected: Vec<i64> =
            ["2026-12-28", "2026-12-29", "2026-12-30"].iter().map(|d| midnight(d) + UPGRADE_AT).collect();
        assert_eq!(runs.len(), 3, "{runs:?}");
        for (run, day) in runs.iter().zip(expected) {
            assert!((day..day + S).contains(run), "ran at {run}, not just after {day}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_clock_stepped_back_into_the_minute_does_not_run_it_again() {
        // Starts at 02:15:00; the run at 02:16:00 takes 5 s; at 02:16:40 the clock goes back 30 s.
        let start = midnight("2026-12-27") + UPGRADE_AT - 60 * S;
        let runs = upgrades(start, 2, &[(100, -30 * S)]).await;
        assert_eq!(runs.len(), 1, "{runs:?}");
    }

    #[tokio::test(start_paused = true)]
    async fn a_program_started_within_the_minute_runs_it() {
        let start = midnight("2026-12-27") + UPGRADE_AT + 30 * S;
        let runs = upgrades(start, 1, &[]).await;
        assert_eq!(runs, [start]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_minute_stepped_over_is_missed() {
        // At 02:15:30 the clock jumps to 02:17:10.
        let start = midnight("2026-12-27") + UPGRADE_AT - 60 * S;
        let runs = upgrades(start, 3, &[(30, 100 * S)]).await;
        assert!(runs.is_empty(), "{runs:?}");
    }
}
