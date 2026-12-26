//! Whether the offsets of the sets may be believed, and the step they call for.

/// Nanoseconds per second.
pub const SECOND: i64 = 1_000_000_000;
/// How far apart the offsets of the sets may be.
pub const MAX_DISAGREEMENT: i64 = 10 * SECOND;
/// How large an offset may be while the clock counts as synchronized.
pub const MAX_SYNCED_OFFSET: i64 = 10 * SECOND;

/// Seconds with a sign and millisecond precision, for messages.
pub fn seconds(nanos: i64) -> String {
    let sign = if nanos < 0 { "-" } else { "+" };
    let millis = nanos.unsigned_abs() / 1_000_000;
    format!("{sign}{}.{:03} s", millis / 1000, millis % 1000)
}

/// The median of the offsets (the mean of the middle two for an even count).
fn median(offsets: &[i64]) -> i64 {
    let mut sorted = offsets.to_vec();
    sorted.sort_unstable();
    let middle = sorted.len() / 2;
    if sorted.len() % 2 == 1 {
        sorted[middle]
    } else {
        ((i128::from(sorted[middle - 1]) + i128::from(sorted[middle])) / 2) as i64
    }
}

/// The step for the measured offsets, or why the clock must not be stepped.
///
/// The offsets must agree within `MAX_DISAGREEMENT`; a clock that counts as synchronized must
/// not be off by more than `MAX_SYNCED_OFFSET` according to any set.
pub fn step(offsets: &[i64], synced: bool) -> Result<i64, String> {
    let (Some(&lowest), Some(&highest)) = (offsets.iter().min(), offsets.iter().max()) else {
        return Err("no offsets were measured".to_string());
    };
    let spread = i128::from(highest) - i128::from(lowest);
    if spread > i128::from(MAX_DISAGREEMENT) {
        let all: Vec<String> = offsets.iter().map(|o| seconds(*o)).collect();
        return Err(format!(
            "the offsets do not agree within {}: {}",
            seconds(MAX_DISAGREEMENT).trim_start_matches('+'),
            all.join(", ")
        ));
    }
    if let Some(far) = offsets.iter().find(|o| synced && o.unsigned_abs() > MAX_SYNCED_OFFSET.unsigned_abs())
    {
        return Err(format!(
            "the clock is synchronized, but a set measured an offset of {}, more than {}",
            seconds(*far),
            seconds(MAX_SYNCED_OFFSET).trim_start_matches('+')
        ));
    }
    Ok(median(offsets))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agreeing_offsets_step_by_their_median() {
        assert_eq!(step(&[2 * SECOND, 4 * SECOND], false), Ok(3 * SECOND));
        assert_eq!(step(&[-SECOND, 5, SECOND], false), Ok(5));
        assert_eq!(step(&[7], true), Ok(7));
        // A clock decades off is stepped while it does not count as synchronized.
        let decades = 800_000_000 * SECOND;
        assert_eq!(step(&[decades, decades + SECOND], false), Ok(decades + SECOND / 2));
    }

    #[test]
    fn the_median_of_extreme_values_does_not_overflow() {
        assert_eq!(step(&[i64::MAX - 1, i64::MAX], false), Ok(i64::MAX - 1));
    }

    #[test]
    fn offsets_further_apart_than_ten_seconds_are_refused() {
        assert_eq!(step(&[0, 10 * SECOND], false), Ok(5 * SECOND), "exactly 10 s still agrees");
        let error = step(&[0, 10 * SECOND + 1], false).unwrap_err();
        assert!(error.contains("do not agree within 10.000 s"), "{error}");
        assert!(step(&[-6 * SECOND, 6 * SECOND], false).is_err());
        assert!(step(&[i64::MIN, i64::MAX], false).is_err());
    }

    #[test]
    fn a_synchronized_clock_refuses_large_offsets() {
        assert_eq!(step(&[10 * SECOND, 10 * SECOND], true), Ok(10 * SECOND));
        let error = step(&[10 * SECOND, 10 * SECOND + 1], true).unwrap_err();
        assert!(error.contains("synchronized"), "{error}");
        assert!(step(&[-11 * SECOND, -10 * SECOND], true).is_err());
        // The same offsets are fine while the clock does not count as synchronized.
        assert_eq!(step(&[-11 * SECOND, -10 * SECOND], false), Ok(-10 * SECOND - SECOND / 2));
    }

    #[test]
    fn nothing_measured_is_an_error() {
        assert!(step(&[], false).is_err());
    }

    #[test]
    fn seconds_are_shown_with_a_sign() {
        assert_eq!(seconds(1_500_000_000), "+1.500 s");
        assert_eq!(seconds(-2_000_000), "-0.002 s");
        assert_eq!(seconds(0), "+0.000 s");
        assert_eq!(seconds(i64::MIN), "-9223372036.854 s");
    }
}
