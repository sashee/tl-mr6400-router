//! The validity period of an X.509 certificate, read from its DER encoding.
//!
//! webpki checks the dates but does not report them, and the handshake needs an instant the
//! certificate is valid at (`verify.rs`). This reads only the path to the validity field:
//! Certificate → tbsCertificate → [version] serialNumber signature issuer validity.

const INTEGER: u8 = 0x02;
const SEQUENCE: u8 = 0x30;
const UTC_TIME: u8 = 0x17;
const GENERALIZED_TIME: u8 = 0x18;
const VERSION: u8 = 0xA0;

/// (tag, content, rest) of the first element of `input`.
fn element(input: &[u8]) -> Result<(u8, &[u8], &[u8]), String> {
    let (&tag, rest) = input.split_first().ok_or("truncated certificate")?;
    let (&first, rest) = rest.split_first().ok_or("truncated certificate")?;
    let (length, rest) = if first < 0x80 {
        (first as usize, rest)
    } else {
        let count = (first & 0x7F) as usize;
        if count == 0 || count > 4 || rest.len() < count {
            return Err("unsupported length in certificate".to_string());
        }
        let length = rest[..count].iter().fold(0usize, |acc, b| (acc << 8) | *b as usize);
        (length, &rest[count..])
    };
    if rest.len() < length {
        return Err("truncated certificate".to_string());
    }
    Ok((tag, &rest[..length], &rest[length..]))
}

fn expect(input: &[u8], tag: u8) -> Result<(&[u8], &[u8]), String> {
    match element(input)? {
        (found, content, rest) if found == tag => Ok((content, rest)),
        (found, _, _) => Err(format!("unexpected tag {found:#x} in certificate, wanted {tag:#x}")),
    }
}

/// Days from 1970-01-01 to the given civil date (proleptic Gregorian).
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year - era * 400;
    let day_of_year = (153 * (month + if month > 2 { -3 } else { 9 }) + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// A UTCTime (YYMMDDHHMMSSZ) or GeneralizedTime (YYYYMMDDHHMMSSZ) as Unix seconds.
fn time(tag: u8, content: &[u8]) -> Result<i64, String> {
    let text = std::str::from_utf8(content).map_err(|_| "a certificate time is not text")?;
    let digits = text.strip_suffix('Z').ok_or("a certificate time is not in UTC")?;
    let (year, rest) = match (tag, digits.len()) {
        (UTC_TIME, 12) => {
            let yy: i64 = digits[..2].parse().map_err(|_| "bad year in certificate")?;
            (if yy < 50 { 2000 + yy } else { 1900 + yy }, &digits[2..])
        }
        (GENERALIZED_TIME, 14) => (digits[..4].parse().map_err(|_| "bad year in certificate")?, &digits[4..]),
        _ => return Err(format!("unsupported certificate time {text:?}")),
    };
    let field = |i: usize| -> Result<i64, String> {
        rest.get(i..i + 2)
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| format!("bad certificate time {text:?}"))
    };
    let (month, day, hour, minute, second) = (field(0)?, field(2)?, field(4)?, field(6)?, field(8)?);
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || minute > 59 || second > 60 {
        return Err(format!("bad certificate time {text:?}"));
    }
    Ok(days_from_civil(year, month, day) * 86_400 + hour * 3600 + minute * 60 + second)
}

/// (notBefore, notAfter) of a DER certificate, in Unix seconds.
pub fn validity(certificate: &[u8]) -> Result<(i64, i64), String> {
    let (certificate, _) = expect(certificate, SEQUENCE)?;
    let (tbs, _) = expect(certificate, SEQUENCE)?;
    let mut rest = tbs;
    if rest.first() == Some(&VERSION) {
        rest = element(rest)?.2;
    }
    rest = expect(rest, INTEGER)?.1; // serialNumber
    rest = expect(rest, SEQUENCE)?.1; // signature
    rest = expect(rest, SEQUENCE)?.1; // issuer
    let (validity, _) = expect(rest, SEQUENCE)?;
    let (tag, not_before, rest) = element(validity)?;
    let not_before = time(tag, not_before)?;
    let (tag, not_after, _) = element(rest)?;
    Ok((not_before, time(tag, not_after)?))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn civil_dates_count_from_the_epoch() {
        assert_eq!(days_from_civil(1970, 1, 1), 0);
        assert_eq!(days_from_civil(2000, 3, 1), 11_017);
        assert_eq!(days_from_civil(2026, 12, 26) * 86_400, 1_798_243_200);
        assert_eq!(days_from_civil(1969, 12, 31), -1);
        assert_eq!(days_from_civil(2100, 1, 1) * 86_400, 4_102_444_800);
    }

    #[test]
    fn both_time_forms_are_read() {
        assert_eq!(time(UTC_TIME, b"200101000000Z"), Ok(1_577_836_800));
        assert_eq!(time(UTC_TIME, b"491231235959Z"), Ok(2_524_607_999));
        assert_eq!(time(UTC_TIME, b"500101000000Z"), Ok(-631_152_000));
        assert_eq!(time(GENERALIZED_TIME, b"21000101000000Z"), Ok(4_102_444_800));
        for bad in [&b"2001010000Z"[..], b"200101000000", b"201301000000Z", b"20010100000aZ"] {
            assert!(time(UTC_TIME, bad).is_err(), "{bad:?}");
        }
    }

    fn certificate(not_before: &str, not_after: &str) -> Vec<u8> {
        let mut params = rcgen::CertificateParams::new(vec!["a.example".to_string()]).unwrap();
        let parse = |s: &str| {
            let n: Vec<i32> = s.split('-').map(|p| p.parse().unwrap()).collect();
            rcgen::date_time_ymd(n[0], n[1] as u8, n[2] as u8)
        };
        params.not_before = parse(not_before);
        params.not_after = parse(not_after);
        let key = rcgen::KeyPair::generate().unwrap();
        params.self_signed(&key).unwrap().der().to_vec()
    }

    #[test]
    fn the_validity_of_a_real_certificate_is_read() {
        // rcgen writes UTCTime up to 2049 and GeneralizedTime from 2050.
        assert_eq!(validity(&certificate("2020-01-01", "2030-01-01")), Ok((1_577_836_800, 1_893_456_000)));
        assert_eq!(validity(&certificate("2024-01-01", "2100-01-01")), Ok((1_704_067_200, 4_102_444_800)));
    }

    #[test]
    fn garbage_is_an_error_not_a_panic() {
        let good = certificate("2020-01-01", "2030-01-01");
        for cut in 0..good.len() {
            let _ = validity(&good[..cut]);
        }
        assert!(validity(&[]).is_err());
        assert!(validity(&[0x30, 0x84, 0xFF, 0xFF, 0xFF, 0xFF]).is_err());
        assert!(validity(&[0x31, 0x00]).is_err());
    }
}
