//! The system clock (CLOCK_REALTIME), in Unix nanoseconds.

use std::time::{SystemTime, UNIX_EPOCH};

use nix::libc::time_t;
use nix::sys::time::TimeSpec;
use nix::time::{ClockId, clock_settime};

use crate::decide::SECOND;

pub fn now() -> i64 {
    let nanos = |d: std::time::Duration| i64::try_from(d.as_nanos()).unwrap_or(i64::MAX);
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(after) => nanos(after),
        Err(before) => -nanos(before.duration()),
    }
}

/// `nanos` as the kernel's time, if this system's time_t (32 bits on the router) holds it.
fn timespec(nanos: i64) -> Result<TimeSpec, String> {
    #[allow(clippy::useless_conversion, clippy::unnecessary_fallible_conversions)]
    let seconds = time_t::try_from(nanos.div_euclid(SECOND))
        .map_err(|_| format!("{} s is outside the range of this system's clock", nanos.div_euclid(SECOND)))?;
    Ok(TimeSpec::new(seconds, nanos.rem_euclid(SECOND) as _))
}

/// Step the clock by `offset` nanoseconds.
pub fn step(offset: i64) -> Result<(), String> {
    let target = i64::try_from(i128::from(now()) + i128::from(offset))
        .map_err(|_| format!("cannot step the clock by {offset} ns: out of range"))?;
    clock_settime(ClockId::CLOCK_REALTIME, timespec(target)?)
        .map_err(|e| format!("cannot step the clock: {e}"))
}

#[cfg(test)]
// time_t and c_long are 32 bits on the router.
#[allow(clippy::useless_conversion)]
mod tests {
    use super::*;

    #[test]
    fn the_clock_reads_like_the_kernel() {
        let kernel = nix::time::clock_gettime(ClockId::CLOCK_REALTIME).unwrap();
        let kernel = i64::from(kernel.tv_sec()) * SECOND + i64::from(kernel.tv_nsec());
        assert!((now() - kernel).abs() < SECOND);
    }

    #[test]
    fn times_convert_to_the_kernels_form() {
        let time = timespec(1_798_243_200 * SECOND + 5).unwrap();
        assert_eq!((i64::from(time.tv_sec()), i64::from(time.tv_nsec())), (1_798_243_200, 5));
        let before = timespec(-SECOND / 2).unwrap();
        assert_eq!((i64::from(before.tv_sec()), i64::from(before.tv_nsec())), (-1, 500_000_000));
    }
}
