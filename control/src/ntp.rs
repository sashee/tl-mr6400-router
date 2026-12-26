//! NTPv4 with the NTS extension fields (RFC 8915 §5), client side: one request, one reply.
//!
//! Pure: the randomness (unique identifier, nonce, transmit field) and the sockets belong to
//! the caller, so the whole authenticated exchange is testable from fixtures.

use aes_siv::KeyInit;
use aes_siv::siv::Aes128Siv;

pub const UNIQUE_ID_LENGTH: usize = 32;
pub const NONCE_LENGTH: usize = 16;

/// Seconds from the NTP epoch (1900) to the Unix epoch (1970).
const NTP_TO_UNIX: i64 = 2_208_988_800;
const HEADER_LENGTH: usize = 48;
const EF_UNIQUE_IDENTIFIER: u16 = 0x0104;
const EF_COOKIE: u16 = 0x0204;
const EF_AUTHENTICATOR: u16 = 0x0404;

/// The server's receive (T2) and transmit (T3) timestamps, in Unix nanoseconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Reply {
    pub receive: i64,
    pub transmit: i64,
}

fn extension_field(kind: u16, body: &[u8]) -> Vec<u8> {
    let padded = body.len().div_ceil(4) * 4;
    let mut out = Vec::with_capacity(4 + padded);
    out.extend_from_slice(&kind.to_be_bytes());
    out.extend_from_slice(&((4 + padded) as u16).to_be_bytes());
    out.extend_from_slice(body);
    out.resize(4 + padded, 0);
    out
}

/// (type, body start, end) of each extension field after the header.
fn extension_fields(packet: &[u8]) -> Result<Vec<(u16, usize, usize)>, String> {
    let mut found = Vec::new();
    let mut offset = HEADER_LENGTH;
    while offset + 4 <= packet.len() {
        let kind = u16::from_be_bytes([packet[offset], packet[offset + 1]]);
        let length = u16::from_be_bytes([packet[offset + 2], packet[offset + 3]]) as usize;
        if length < 4 || !length.is_multiple_of(4) || offset + length > packet.len() {
            return Err(format!("the reply has an extension field of invalid length {length} at {offset}"));
        }
        found.push((kind, offset + 4, offset + length));
        offset += length;
    }
    Ok(found)
}

/// An authenticated client request spending `cookie`. `transmit` goes into the transmit
/// timestamp field, which the server echoes as the origin timestamp.
pub fn request(
    cookie: &[u8],
    c2s: &[u8],
    unique_id: &[u8; UNIQUE_ID_LENGTH],
    nonce: &[u8; NONCE_LENGTH],
    transmit: &[u8; 8],
) -> Result<Vec<u8>, String> {
    let mut packet = vec![0u8; HEADER_LENGTH];
    packet[0] = 0x23; // leap indicator 0, version 4, mode 3 (client)
    packet[40..48].copy_from_slice(transmit);
    packet.extend(extension_field(EF_UNIQUE_IDENTIFIER, unique_id));
    packet.extend(extension_field(EF_COOKIE, cookie));
    // The authenticator covers everything before it and the nonce; nothing is encrypted, so
    // the ciphertext is the bare SIV tag.
    let mut siv = Aes128Siv::new_from_slice(c2s).map_err(|_| "the C2S key is not 32 bytes")?;
    let tag = siv
        .encrypt([packet.as_slice(), nonce.as_slice()], &[])
        .map_err(|_| "cannot authenticate the request")?;
    let mut body = Vec::with_capacity(4 + NONCE_LENGTH + tag.len());
    body.extend_from_slice(&(NONCE_LENGTH as u16).to_be_bytes());
    body.extend_from_slice(&(tag.len() as u16).to_be_bytes());
    body.extend_from_slice(nonce);
    body.extend_from_slice(&tag);
    packet.extend(extension_field(EF_AUTHENTICATOR, &body));
    Ok(packet)
}

/// Check a reply to the request with `unique_id` and `transmit`, and read its timestamps.
///
/// The reply must be authenticated with the S2C key before anything in it is believed; then
/// it must answer this request, and be a usable time (not stratum 0 or 16, not leap indicator
/// 3, which mean "kiss-o'-death" and "unsynchronized").
pub fn parse_reply(
    packet: &[u8],
    s2c: &[u8],
    unique_id: &[u8; UNIQUE_ID_LENGTH],
    transmit: &[u8; 8],
) -> Result<Reply, String> {
    if packet.len() < HEADER_LENGTH {
        return Err(format!("the reply is {} bytes, shorter than an NTP header", packet.len()));
    }
    let mode = packet[0] & 0x07;
    if mode != 4 {
        return Err(format!("the reply has mode {mode}, not 4 (server)"));
    }
    let fields = extension_fields(packet)?;
    let &(_, auth_start, auth_end) = fields
        .iter()
        .find(|(kind, _, _)| *kind == EF_AUTHENTICATOR)
        .ok_or("the reply is not authenticated")?;
    let body = &packet[auth_start..auth_end];
    if body.len() < 4 {
        return Err("the reply's authenticator is too short".to_string());
    }
    let nonce_length = u16::from_be_bytes([body[0], body[1]]) as usize;
    let tag_length = u16::from_be_bytes([body[2], body[3]]) as usize;
    let nonce_end = 4 + nonce_length.div_ceil(4) * 4;
    let nonce = body.get(4..4 + nonce_length).ok_or("the reply's nonce runs past its field")?;
    let ciphertext =
        body.get(nonce_end..nonce_end + tag_length).ok_or("the reply's ciphertext runs past its field")?;
    let mut siv = Aes128Siv::new_from_slice(s2c).map_err(|_| "the S2C key is not 32 bytes")?;
    siv.decrypt([&packet[..auth_start - 4], nonce], ciphertext)
        .map_err(|_| "the reply failed authentication")?;

    // Only what precedes the authenticator is covered by it.
    let &(_, id_start, id_end) = fields
        .iter()
        .find(|(kind, _, _)| *kind == EF_UNIQUE_IDENTIFIER)
        .ok_or("the reply carries no unique identifier")?;
    if id_end > auth_start || &packet[id_start..id_end] != unique_id.as_slice() {
        return Err("the reply's unique identifier is not the request's".to_string());
    }
    if &packet[24..32] != transmit.as_slice() {
        return Err("the reply's origin timestamp is not the request's transmit timestamp".to_string());
    }

    let leap = packet[0] >> 6;
    let stratum = packet[1];
    if leap == 3 {
        return Err("the server is not synchronized (leap indicator 3)".to_string());
    }
    match stratum {
        0 => return Err("the server sent a kiss-o'-death (stratum 0)".to_string()),
        16 => return Err("the server is not synchronized (stratum 16)".to_string()),
        17.. => return Err(format!("the reply has an invalid stratum {stratum}")),
        _ => {}
    }
    Ok(Reply { receive: timestamp(&packet[32..40])?, transmit: timestamp(&packet[40..48])? })
}

/// An NTP timestamp (32.32 fixed point seconds since 1900) in Unix nanoseconds. Seconds below
/// 2^31 belong to the next era (2036 onwards).
fn timestamp(bytes: &[u8]) -> Result<i64, String> {
    let value = u64::from_be_bytes(bytes.try_into().map_err(|_| "a timestamp is not 8 bytes")?);
    if value == 0 {
        return Err("the reply has a zero timestamp".to_string());
    }
    let seconds = (value >> 32) as i64;
    let seconds = if seconds < 1 << 31 { seconds + (1 << 32) } else { seconds };
    let nanos = ((value & 0xFFFF_FFFF) * 1_000_000_000) >> 32;
    Ok((seconds - NTP_TO_UNIX) * 1_000_000_000 + nanos as i64)
}

/// The clock offset of RFC 5905: ((T2 - T1) + (T3 - T4)) / 2, where T1 and T4 are the local
/// clock when the request left and the reply arrived, and T2 and T3 the server's receive and
/// transmit timestamps. Positive when the local clock is behind.
pub fn offset(t1: i64, reply: &Reply, t4: i64) -> Result<i64, String> {
    let sum = (i128::from(reply.receive) - i128::from(t1)) + (i128::from(reply.transmit) - i128::from(t4));
    i64::try_from(sum / 2).map_err(|_| "the offset is out of range".to_string())
}

/// A server's reply to `request`, authenticated with `s2c`: for tests of the exchange.
#[cfg(test)]
pub fn server_reply(request: &[u8], s2c: &[u8], receive: i64, transmit: i64) -> Vec<u8> {
    let ntp = |unix_nanos: i64| {
        let seconds = (unix_nanos.div_euclid(1_000_000_000) + NTP_TO_UNIX) as u64 & 0xFFFF_FFFF;
        let fraction = ((unix_nanos.rem_euclid(1_000_000_000) as u64) << 32) / 1_000_000_000;
        ((seconds << 32) | fraction).to_be_bytes()
    };
    let (_, id_start, id_end) = extension_fields(request).unwrap()[0];
    let mut packet = vec![0u8; HEADER_LENGTH];
    packet[0] = 0x24;
    packet[1] = 2;
    packet[24..32].copy_from_slice(&request[40..48]);
    packet[32..40].copy_from_slice(&ntp(receive));
    packet[40..48].copy_from_slice(&ntp(transmit));
    packet.extend(extension_field(EF_UNIQUE_IDENTIFIER, &request[id_start..id_end]));
    let nonce = [11u8; NONCE_LENGTH];
    let tag =
        Aes128Siv::new_from_slice(s2c).unwrap().encrypt([packet.as_slice(), nonce.as_slice()], &[]).unwrap();
    let mut body = (NONCE_LENGTH as u16).to_be_bytes().to_vec();
    body.extend_from_slice(&(tag.len() as u16).to_be_bytes());
    body.extend_from_slice(&nonce);
    body.extend_from_slice(&tag);
    packet.extend(extension_field(EF_AUTHENTICATOR, &body));
    packet
}

#[cfg(test)]
mod tests {
    use super::*;

    const C2S: [u8; 32] = [7; 32];
    const S2C: [u8; 32] = [9; 32];
    const UID: [u8; UNIQUE_ID_LENGTH] = [3; UNIQUE_ID_LENGTH];
    const NONCE: [u8; NONCE_LENGTH] = [5; NONCE_LENGTH];
    const XMT: [u8; 8] = [1, 2, 3, 4, 5, 6, 7, 8];
    const SECOND: i64 = 1_000_000_000;

    fn ntp(unix_nanos: i64) -> [u8; 8] {
        let seconds = unix_nanos.div_euclid(SECOND) + NTP_TO_UNIX;
        let fraction = ((unix_nanos.rem_euclid(SECOND) as u64) << 32) / SECOND as u64;
        (((seconds as u64 & 0xFFFF_FFFF) << 32) | fraction).to_be_bytes()
    }

    /// A reply built the way a server builds it.
    fn reply_with(header: impl Fn(&mut [u8]), unique_id: &[u8], key: &[u8]) -> Vec<u8> {
        let mut packet = vec![0u8; HEADER_LENGTH];
        packet[0] = 0x24; // version 4, mode 4
        packet[1] = 2;
        packet[24..32].copy_from_slice(&XMT);
        packet[32..40].copy_from_slice(&ntp(1_800_000_000 * SECOND + 250_000_000));
        packet[40..48].copy_from_slice(&ntp(1_800_000_000 * SECOND + 500_000_000));
        header(&mut packet);
        packet.extend(extension_field(EF_UNIQUE_IDENTIFIER, unique_id));
        let nonce = [11u8; NONCE_LENGTH];
        let tag = Aes128Siv::new_from_slice(key)
            .unwrap()
            .encrypt([packet.as_slice(), nonce.as_slice()], &[])
            .unwrap();
        let mut body = (NONCE_LENGTH as u16).to_be_bytes().to_vec();
        body.extend_from_slice(&(tag.len() as u16).to_be_bytes());
        body.extend_from_slice(&nonce);
        body.extend_from_slice(&tag);
        packet.extend(extension_field(EF_AUTHENTICATOR, &body));
        packet
    }

    fn reply(header: impl Fn(&mut [u8])) -> Vec<u8> {
        reply_with(header, &UID, &S2C)
    }

    #[test]
    fn a_request_is_authenticated_and_ordered() {
        let packet = request(b"cookie", &C2S, &UID, &NONCE, &XMT).unwrap();
        assert_eq!(packet[0], 0x23);
        assert_eq!(&packet[40..48], &XMT);
        let fields = extension_fields(&packet).unwrap();
        let kinds: Vec<u16> = fields.iter().map(|f| f.0).collect();
        assert_eq!(kinds, [EF_UNIQUE_IDENTIFIER, EF_COOKIE, EF_AUTHENTICATOR]);
        // The server's view: the authenticator verifies with the C2S key.
        let (_, start, end) = fields[2];
        let body = &packet[start..end];
        assert!(
            Aes128Siv::new_from_slice(&C2S)
                .unwrap()
                .decrypt([&packet[..start - 4], &body[4..20]], &body[20..])
                .is_ok()
        );
    }

    #[test]
    fn fields_are_padded_to_four_bytes() {
        let packet = request(b"abcdef", &C2S, &UID, &NONCE, &XMT).unwrap();
        assert!(extension_fields(&packet).unwrap().iter().all(|(_, s, e)| (e - s) % 4 == 0));
    }

    #[test]
    fn a_genuine_reply_gives_the_servers_timestamps() {
        let got = parse_reply(&reply(|_| {}), &S2C, &UID, &XMT).unwrap();
        assert_eq!(got.receive, 1_800_000_000 * SECOND + 250_000_000);
        assert_eq!(got.transmit, 1_800_000_000 * SECOND + 500_000_000);
    }

    #[test]
    fn a_reply_with_another_key_or_tampered_is_refused() {
        let wrong_key = reply_with(|_| {}, &UID, &[1; 32]);
        assert!(parse_reply(&wrong_key, &S2C, &UID, &XMT).unwrap_err().contains("authentication"));
        let mut tampered = reply(|_| {});
        tampered[43] ^= 1;
        assert!(parse_reply(&tampered, &S2C, &UID, &XMT).unwrap_err().contains("authentication"));
    }

    #[test]
    fn a_reply_to_another_request_is_refused() {
        let other = reply_with(|_| {}, &[4; UNIQUE_ID_LENGTH], &S2C);
        assert!(parse_reply(&other, &S2C, &UID, &XMT).unwrap_err().contains("unique identifier"));
        let other_origin = reply(|p| p[24] ^= 1);
        assert!(parse_reply(&other_origin, &S2C, &UID, &XMT).unwrap_err().contains("origin"));
    }

    #[test]
    fn a_unique_identifier_after_the_authenticator_does_not_count() {
        let mut packet = reply_with(|_| {}, b"", &S2C);
        packet.extend(extension_field(EF_UNIQUE_IDENTIFIER, &UID));
        assert!(parse_reply(&packet, &S2C, &UID, &XMT).unwrap_err().contains("unique identifier"));
    }

    #[test]
    fn unusable_times_are_refused() {
        type Change = fn(&mut [u8]);
        let cases: [(Change, &str); 5] = [
            (|p| p[1] = 0, "stratum 0"),
            (|p| p[1] = 16, "stratum 16"),
            (|p| p[1] = 17, "invalid stratum"),
            (|p| p[0] |= 0xC0, "leap indicator 3"),
            (|p| p[40..48].fill(0), "zero timestamp"),
        ];
        for (change, expected) in cases {
            let error = parse_reply(&reply(change), &S2C, &UID, &XMT).unwrap_err();
            assert!(error.contains(expected), "{expected}: {error}");
        }
        // Leap indicators 1 and 2 announce a leap second; the time is still good.
        assert!(parse_reply(&reply(|p| p[0] |= 0x40), &S2C, &UID, &XMT).is_ok());
    }

    #[test]
    fn malformed_replies_are_refused() {
        assert!(parse_reply(&[0x24, 2], &S2C, &UID, &XMT).is_err());
        assert!(parse_reply(&reply(|p| p[0] = 0x23), &S2C, &UID, &XMT).unwrap_err().contains("mode 3"));
        let mut unauthenticated = vec![0u8; HEADER_LENGTH];
        unauthenticated[0] = 0x24;
        unauthenticated.extend(extension_field(EF_UNIQUE_IDENTIFIER, &UID));
        assert!(parse_reply(&unauthenticated, &S2C, &UID, &XMT).unwrap_err().contains("not authenticated"));
        let mut zero_length = vec![0u8; HEADER_LENGTH];
        zero_length[0] = 0x24;
        zero_length.extend_from_slice(&[1, 4, 0, 0]);
        assert!(parse_reply(&zero_length, &S2C, &UID, &XMT).unwrap_err().contains("invalid length"));
    }

    #[test]
    fn timestamps_convert_across_eras() {
        for unix in [0, 1_000_000_000 * SECOND, 1_800_000_000 * SECOND + 123_456_789, 2_208_988_800 * SECOND]
        {
            let back = timestamp(&ntp(unix)).unwrap();
            assert!((back - unix).abs() <= 1, "{unix} came back as {back}");
        }
        // 2040 is in era 1: its 32-bit seconds are small.
        assert!(u32::from_be_bytes(ntp(2_208_988_800 * SECOND)[..4].try_into().unwrap()) < 1 << 31);
    }

    #[test]
    fn the_offset_is_the_rfc_5905_formula() {
        let reply = Reply { receive: 1_000 * SECOND + 30, transmit: 1_000 * SECOND + 40 };
        // Local clock 5 s behind, 10 ns each way.
        let t1 = 995 * SECOND + 20;
        let t4 = 995 * SECOND + 50;
        assert_eq!(offset(t1, &reply, t4), Ok(5 * SECOND));
        // A clock far in the past gives a large positive offset, not an overflow.
        let far = offset(0, &Reply { receive: 1_800_000_000 * SECOND, transmit: 1_800_000_000 * SECOND }, 0);
        assert_eq!(far, Ok(1_800_000_000 * SECOND));
    }
}
