//! DNS wire format: enough to ask a DoH server for one name's addresses.
//!
//! Pure `&[u8] -> Result<_, String>` throughout, so every malformed case is a unit test. The
//! one that matters most is the compression-pointer loop: a self-referential pointer must end
//! in an error, not in a loop that never finishes.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

pub const TYPE_A: u16 = 1;
pub const TYPE_AAAA: u16 = 28;
const CLASS_IN: u16 = 1;

/// The most compression pointers followed while skipping one name. A well-formed message
/// needs a handful; a hostile one may loop.
const MAX_JUMPS: usize = 64;

pub fn type_name(qtype: u16) -> &'static str {
    match qtype {
        TYPE_A => "A",
        TYPE_AAAA => "AAAA",
        _ => "?",
    }
}

/// A recursive query for `name`, `qtype`, class IN. The server echoes `id`.
pub fn encode_query(id: u16, name: &str, qtype: u16) -> Result<Vec<u8>, String> {
    let mut out = Vec::with_capacity(18 + name.len());
    out.extend_from_slice(&id.to_be_bytes());
    out.extend_from_slice(&0x0100u16.to_be_bytes()); // RD
    out.extend_from_slice(&1u16.to_be_bytes()); // QDCOUNT
    out.extend_from_slice(&[0; 6]); // ANCOUNT, NSCOUNT, ARCOUNT
    for label in name.split('.').filter(|label| !label.is_empty()) {
        if label.len() > 63 {
            return Err(format!("{name}: label {label:?} is longer than 63 bytes"));
        }
        out.push(label.len() as u8);
        out.extend_from_slice(label.as_bytes());
    }
    out.push(0);
    out.extend_from_slice(&qtype.to_be_bytes());
    out.extend_from_slice(&CLASS_IN.to_be_bytes());
    Ok(out)
}

fn u16_at(message: &[u8], offset: usize) -> Result<u16, String> {
    message
        .get(offset..offset + 2)
        .map(|bytes| u16::from_be_bytes([bytes[0], bytes[1]]))
        .ok_or_else(|| format!("truncated message: no 2 bytes at {offset}"))
}

/// The offset just past the (possibly compressed) name at `start`.
fn skip_name(message: &[u8], start: usize) -> Result<usize, String> {
    let mut offset = start;
    let mut jumps = 0;
    let mut after_pointer = None;
    loop {
        let length = *message.get(offset).ok_or_else(|| format!("truncated name at {offset}"))?;
        match length & 0xC0 {
            0 if length == 0 => return Ok(after_pointer.unwrap_or(offset + 1)),
            0 => {
                offset += 1 + length as usize;
                if offset > message.len() {
                    return Err(format!("a label runs past the message at {offset}"));
                }
            }
            0xC0 => {
                let target = (u16_at(message, offset)? & 0x3FFF) as usize;
                after_pointer.get_or_insert(offset + 2);
                jumps += 1;
                if jumps > MAX_JUMPS {
                    return Err("too many compression pointers in a name".to_string());
                }
                if target >= message.len() {
                    return Err(format!("compression pointer to {target} is past the message"));
                }
                offset = target;
            }
            other => return Err(format!("reserved label type {other:#x} at {offset}")),
        }
    }
}

/// The addresses of type `qtype` in the answer to query `id`.
///
/// Every A or AAAA record of the answer section counts, whatever its owner name (a CNAME chain
/// ends in records for another name). The addresses are only dialled, and the TLS session to
/// them verifies the name that was asked for, so an address for something else gains nothing.
pub fn parse_response(message: &[u8], id: u16, qtype: u16) -> Result<Vec<IpAddr>, String> {
    if message.len() < 12 {
        return Err(format!("the answer is {} bytes, shorter than a header", message.len()));
    }
    if u16_at(message, 0)? != id {
        return Err("the answer's id is not the query's".to_string());
    }
    let flags = u16_at(message, 2)?;
    if flags & 0x8000 == 0 {
        return Err("the answer is not marked as a response".to_string());
    }
    if flags & 0x0200 != 0 {
        return Err("the answer is truncated".to_string());
    }
    match flags & 0x000F {
        0 => {}
        3 => return Err("the name does not exist (NXDOMAIN)".to_string()),
        rcode => return Err(format!("the server answered with rcode {rcode}")),
    }

    let questions = u16_at(message, 4)?;
    let answers = u16_at(message, 6)?;
    let mut offset = 12;
    for _ in 0..questions {
        offset = skip_name(message, offset)? + 4;
        if offset > message.len() {
            return Err("the question section runs past the message".to_string());
        }
    }

    let mut found = Vec::new();
    for _ in 0..answers {
        offset = skip_name(message, offset)?;
        let rtype = u16_at(message, offset)?;
        let rclass = u16_at(message, offset + 2)?;
        let length = u16_at(message, offset + 8)? as usize;
        offset += 10;
        let data = message
            .get(offset..offset + length)
            .ok_or_else(|| format!("record data at {offset} runs past the message"))?;
        offset += length;
        if rclass != CLASS_IN || rtype != qtype {
            continue;
        }
        found.push(match data.len() {
            4 if qtype == TYPE_A => IpAddr::V4(Ipv4Addr::new(data[0], data[1], data[2], data[3])),
            16 if qtype == TYPE_AAAA => {
                let mut octets = [0u8; 16];
                octets.copy_from_slice(data);
                IpAddr::V6(Ipv6Addr::from(octets))
            }
            other => return Err(format!("{} record with {other} bytes of data", type_name(qtype))),
        });
    }
    if found.is_empty() {
        return Err(format!("no {} records in the answer", type_name(qtype)));
    }
    Ok(found)
}

#[cfg(test)]
mod tests {
    use super::*;

    const CNAME: u16 = 5;

    fn header(answers: u16, qtype: u16) -> Vec<u8> {
        let mut m = vec![0x12, 0x34, 0x81, 0x80, 0x00, 0x01];
        m.extend_from_slice(&answers.to_be_bytes());
        m.extend_from_slice(&[0, 0, 0, 0]);
        m.extend_from_slice(b"\x01a\x07example\x00");
        m.extend_from_slice(&qtype.to_be_bytes());
        m.extend_from_slice(&CLASS_IN.to_be_bytes());
        m
    }

    fn record(name: &[u8], rtype: u16, data: &[u8]) -> Vec<u8> {
        let mut r = name.to_vec();
        r.extend_from_slice(&rtype.to_be_bytes());
        r.extend_from_slice(&CLASS_IN.to_be_bytes());
        r.extend_from_slice(&60u32.to_be_bytes());
        r.extend_from_slice(&(data.len() as u16).to_be_bytes());
        r.extend_from_slice(data);
        r
    }

    #[test]
    fn a_query_has_the_shape_a_server_expects() {
        let q = encode_query(0x1234, "a.example", TYPE_AAAA).unwrap();
        assert_eq!(&q[..12], &[0x12, 0x34, 0x01, 0x00, 0, 1, 0, 0, 0, 0, 0, 0]);
        assert_eq!(&q[12..], b"\x01a\x07example\x00\x00\x1c\x00\x01");
    }

    #[test]
    fn a_trailing_dot_makes_no_difference() {
        assert_eq!(encode_query(1, "a.example.", TYPE_A), encode_query(1, "a.example", TYPE_A));
    }

    #[test]
    fn an_overlong_label_is_refused() {
        assert!(encode_query(1, &format!("{}.example", "x".repeat(64)), TYPE_A).is_err());
    }

    #[test]
    fn plain_and_compressed_answers_are_read() {
        let mut m = header(2, TYPE_A);
        m.extend(record(b"\x01a\x07example\x00", TYPE_A, &[1, 2, 3, 4]));
        m.extend(record(b"\xc0\x0c", TYPE_A, &[5, 6, 7, 8]));
        assert_eq!(
            parse_response(&m, 0x1234, TYPE_A).unwrap(),
            vec![IpAddr::from([1, 2, 3, 4]), IpAddr::from([5, 6, 7, 8])]
        );
    }

    #[test]
    fn the_addresses_behind_a_cname_are_taken() {
        let target: &[u8] = b"\x01b\x07example\x00";
        let mut m = header(2, TYPE_A);
        m.extend(record(b"\xc0\x0c", CNAME, target));
        m.extend(record(target, TYPE_A, &[9, 9, 9, 9]));
        assert_eq!(parse_response(&m, 0x1234, TYPE_A).unwrap(), vec![IpAddr::from([9, 9, 9, 9])]);
    }

    #[test]
    fn aaaa_records_are_read_and_the_other_family_is_ignored() {
        let mut m = header(2, TYPE_AAAA);
        m.extend(record(b"\xc0\x0c", TYPE_A, &[7, 7, 7, 7]));
        let v6: Ipv6Addr = "2001:db8::1".parse().unwrap();
        m.extend(record(b"\xc0\x0c", TYPE_AAAA, &v6.octets()));
        assert_eq!(parse_response(&m, 0x1234, TYPE_AAAA).unwrap(), vec![IpAddr::V6(v6)]);
    }

    #[test]
    fn compression_loops_end_in_an_error() {
        for pointers in [&[0xC0, 0x0C][..], &[0xC0, 0x0E, 0xC0, 0x0C]] {
            let mut m = vec![0x12, 0x34, 0x81, 0x80, 0, 1, 0, 0, 0, 0, 0, 0];
            m.extend_from_slice(pointers);
            let error = parse_response(&m, 0x1234, TYPE_A).unwrap_err();
            assert!(error.contains("too many compression pointers"), "{error}");
        }
    }

    #[test]
    fn a_long_but_legal_pointer_chain_is_followed() {
        let mut m = vec![0x12, 0x34, 0x81, 0x80, 0, 1, 0, 0, 0, 0, 0, 0];
        m.extend_from_slice(b"\x01a\x07example\x00");
        let mut previous = 12u16;
        for _ in 0..8 {
            let here = m.len() as u16;
            m.extend_from_slice(&(0xC000 | previous).to_be_bytes());
            previous = here;
        }
        assert_eq!(skip_name(&m, previous as usize), Ok(previous as usize + 2));
    }

    #[test]
    fn malformed_answers_are_refused() {
        let ok = {
            let mut m = header(1, TYPE_A);
            m.extend(record(b"\xc0\x0c", TYPE_A, &[1, 2, 3, 4]));
            m
        };
        assert!(parse_response(&ok, 0x9999, TYPE_A).unwrap_err().contains("id"));
        let mut query = ok.clone();
        query[2] = 0x01;
        assert!(parse_response(&query, 0x1234, TYPE_A).is_err());
        let mut truncated = ok.clone();
        truncated[2] |= 0x02;
        assert!(parse_response(&truncated, 0x1234, TYPE_A).unwrap_err().contains("truncated"));
        let mut nxdomain = header(0, TYPE_A);
        nxdomain[3] = 0x83;
        assert!(parse_response(&nxdomain, 0x1234, TYPE_A).unwrap_err().contains("NXDOMAIN"));
        let mut servfail = header(0, TYPE_A);
        servfail[3] = 0x82;
        assert!(parse_response(&servfail, 0x1234, TYPE_A).unwrap_err().contains("rcode 2"));
        assert!(parse_response(&header(0, TYPE_A), 0x1234, TYPE_A).unwrap_err().contains("no A records"));
        let mut five = header(1, TYPE_A);
        five.extend(record(b"\xc0\x0c", TYPE_A, &[1, 2, 3, 4, 5]));
        assert!(parse_response(&five, 0x1234, TYPE_A).unwrap_err().contains("5 bytes"));
        let mut short = header(1, TYPE_A);
        short.extend(record(b"\xc0\x0c", TYPE_A, &[1, 2, 3, 4]));
        short.truncate(short.len() - 2);
        assert!(parse_response(&short, 0x1234, TYPE_A).is_err());
        assert!(parse_response(&[0x12, 0x34], 0x1234, TYPE_A).is_err());
        let mut reserved = vec![0x12, 0x34, 0x81, 0x80, 0, 1, 0, 0, 0, 0, 0, 0];
        reserved.extend_from_slice(&[0x80, 0x00]);
        assert!(parse_response(&reserved, 0x1234, TYPE_A).unwrap_err().contains("reserved label"));
    }
}
