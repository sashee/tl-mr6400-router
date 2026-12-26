//! NTS key establishment records (RFC 8915 §4), client side: the request, and the parser for
//! what the server agreed to. The TLS session around them is in `ntske.rs`.
//!
//! A record with the critical bit that this client does not understand aborts the exchange:
//! that is the protocol's extensibility contract.

/// ALPN protocol of NTS-KE.
pub const ALPN: &[u8] = b"ntske/1";
/// TLS exporter label of the NTS keys (RFC 8915 §5.1).
pub const EXPORTER_LABEL: &[u8] = b"EXPORTER-network-time-security";
pub const NTS_KE_PORT: u16 = 4460;
pub const NTP_PORT: u16 = 123;

const NEXT_PROTOCOL_NTPV4: u16 = 0;
/// AEAD_AES_SIV_CMAC_256, the algorithm every NTS implementation supports.
pub const AEAD_AES_SIV_CMAC_256: u16 = 15;
/// Key length of that AEAD, per direction.
pub const KEY_LENGTH: usize = 32;

const END_OF_MESSAGE: u16 = 0;
const NEXT_PROTOCOL: u16 = 1;
const ERROR: u16 = 2;
const WARNING: u16 = 3;
const AEAD_ALGORITHM: u16 = 4;
const NEW_COOKIE: u16 = 5;
const SERVER_NEGOTIATION: u16 = 6;
const PORT_NEGOTIATION: u16 = 7;
const CRITICAL: u16 = 0x8000;

/// The exporter context of one direction's key: next protocol, AEAD and the direction.
pub fn exporter_context(client_to_server: bool) -> [u8; 5] {
    let [p0, p1] = NEXT_PROTOCOL_NTPV4.to_be_bytes();
    let [a0, a1] = AEAD_AES_SIV_CMAC_256.to_be_bytes();
    [p0, p1, a0, a1, if client_to_server { 0 } else { 1 }]
}

fn record(out: &mut Vec<u8>, kind: u16, body: &[u8]) {
    out.extend_from_slice(&(kind | CRITICAL).to_be_bytes());
    out.extend_from_slice(&(body.len() as u16).to_be_bytes());
    out.extend_from_slice(body);
}

/// The request: NTPv4 and AES-SIV-CMAC-256, both critical as RFC 8915 requires.
pub fn request() -> Vec<u8> {
    let mut out = Vec::with_capacity(16);
    record(&mut out, NEXT_PROTOCOL, &NEXT_PROTOCOL_NTPV4.to_be_bytes());
    record(&mut out, AEAD_ALGORITHM, &AEAD_AES_SIV_CMAC_256.to_be_bytes());
    record(&mut out, END_OF_MESSAGE, &[]);
    out
}

/// What the server agreed to and where the NTP requests go.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Agreement {
    pub cookies: Vec<Vec<u8>>,
    /// The NTP server, when it is not the NTS-KE server's address: a hostname or an address.
    pub server: Option<String>,
    pub port: Option<u16>,
}

/// Whether `message` holds a complete response (has reached an end-of-message record).
pub fn response_complete(message: &[u8]) -> bool {
    let mut offset = 0;
    while offset + 4 <= message.len() {
        let kind = u16::from_be_bytes([message[offset], message[offset + 1]]) & !CRITICAL;
        if kind == END_OF_MESSAGE {
            return true;
        }
        offset += 4 + u16::from_be_bytes([message[offset + 2], message[offset + 3]]) as usize;
    }
    false
}

fn two_bytes(body: &[u8], what: &str) -> Result<u16, String> {
    match body {
        [a, b] => Ok(u16::from_be_bytes([*a, *b])),
        _ => Err(format!("the server's {what} record is {} bytes, not 2", body.len())),
    }
}

pub fn parse_response(message: &[u8]) -> Result<Agreement, String> {
    let mut offset = 0;
    let mut next_protocol = None;
    let mut aead = None;
    let mut agreement = Agreement { cookies: Vec::new(), server: None, port: None };
    loop {
        let header = message
            .get(offset..offset + 4)
            .ok_or("the NTS-KE response ends without an end-of-message record")?;
        let kind = u16::from_be_bytes([header[0], header[1]]);
        let length = u16::from_be_bytes([header[2], header[3]]) as usize;
        let body = message
            .get(offset + 4..offset + 4 + length)
            .ok_or_else(|| format!("NTS-KE record {} runs past the response", kind & !CRITICAL))?;
        offset += 4 + length;
        match kind & !CRITICAL {
            END_OF_MESSAGE => break,
            NEXT_PROTOCOL => next_protocol = Some(two_bytes(body, "next protocol")?),
            ERROR => {
                let code = two_bytes(body, "error").map_or("?".to_string(), |c| c.to_string());
                return Err(format!("the server sent NTS-KE error {code}"));
            }
            WARNING => return Err("the server sent an NTS-KE warning".to_string()),
            AEAD_ALGORITHM => aead = Some(two_bytes(body, "AEAD algorithm")?),
            NEW_COOKIE => agreement.cookies.push(body.to_vec()),
            SERVER_NEGOTIATION => {
                let server =
                    std::str::from_utf8(body).map_err(|_| "the server negotiation record is not text")?;
                agreement.server = Some(server.to_string());
            }
            PORT_NEGOTIATION => agreement.port = Some(two_bytes(body, "port negotiation")?),
            unknown if kind & CRITICAL != 0 => {
                return Err(format!(
                    "the server sent critical NTS-KE record {unknown}, which this client does not know"
                ));
            }
            _ => {}
        }
    }
    match next_protocol {
        Some(NEXT_PROTOCOL_NTPV4) => {}
        Some(other) => return Err(format!("the server chose next protocol {other}, not NTPv4")),
        None => return Err("the server agreed to no next protocol".to_string()),
    }
    match aead {
        Some(AEAD_AES_SIV_CMAC_256) => {}
        Some(other) => return Err(format!("the server chose AEAD {other}, which was not offered")),
        None => return Err("the server agreed to no AEAD algorithm".to_string()),
    }
    if agreement.cookies.is_empty() {
        return Err("the server sent no cookies".to_string());
    }
    Ok(agreement)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rec(kind: u16, critical: bool, body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(&(if critical { kind | CRITICAL } else { kind }).to_be_bytes());
        out.extend_from_slice(&(body.len() as u16).to_be_bytes());
        out.extend_from_slice(body);
        out
    }

    fn response(extra: &[u8]) -> Vec<u8> {
        let mut m = rec(NEXT_PROTOCOL, true, &[0, 0]);
        m.extend(rec(AEAD_ALGORITHM, true, &[0, 15]));
        m.extend(rec(NEW_COOKIE, false, b"cookie-1"));
        m.extend(rec(NEW_COOKIE, false, b"cookie-2"));
        m.extend_from_slice(extra);
        m.extend(rec(END_OF_MESSAGE, true, b""));
        m
    }

    #[test]
    fn the_request_is_the_sixteen_bytes_of_rfc_8915() {
        assert_eq!(request(), [0x80, 1, 0, 2, 0, 0, 0x80, 4, 0, 2, 0, 15, 0x80, 0, 0, 0]);
    }

    #[test]
    fn exporter_contexts_differ_only_in_the_direction() {
        assert_eq!(exporter_context(true), [0, 0, 0, 15, 0]);
        assert_eq!(exporter_context(false), [0, 0, 0, 15, 1]);
    }

    #[test]
    fn an_agreement_carries_the_cookies() {
        let agreement = parse_response(&response(b"")).unwrap();
        assert_eq!(agreement.cookies, vec![b"cookie-1".to_vec(), b"cookie-2".to_vec()]);
        assert_eq!((agreement.server, agreement.port), (None, None));
    }

    #[test]
    fn a_server_and_port_redirect_is_kept() {
        let mut extra = rec(SERVER_NEGOTIATION, true, b"ntp.example");
        extra.extend(rec(PORT_NEGOTIATION, true, &4123u16.to_be_bytes()));
        let agreement = parse_response(&response(&extra)).unwrap();
        assert_eq!(agreement.server.as_deref(), Some("ntp.example"));
        assert_eq!(agreement.port, Some(4123));
    }

    #[test]
    fn unknown_records_abort_only_when_critical() {
        assert!(parse_response(&response(&rec(999, false, b"x"))).is_ok());
        let error = parse_response(&response(&rec(999, true, b"x"))).unwrap_err();
        assert!(error.contains("critical NTS-KE record 999"), "{error}");
    }

    #[test]
    fn errors_warnings_and_refusals_are_reported() {
        let mut error = rec(ERROR, true, &[0, 1]);
        error.extend(rec(END_OF_MESSAGE, true, b""));
        assert!(parse_response(&error).unwrap_err().contains("error 1"));
        let mut warning = rec(WARNING, true, &[0, 1]);
        warning.extend(rec(END_OF_MESSAGE, true, b""));
        assert!(parse_response(&warning).unwrap_err().contains("warning"));
        let mut refused = rec(NEXT_PROTOCOL, true, b"");
        refused.extend(rec(END_OF_MESSAGE, true, b""));
        assert!(parse_response(&refused).is_err());
    }

    #[test]
    fn a_different_protocol_aead_or_no_cookies_is_refused() {
        let build = |protocol: &[u8], aead: &[u8], cookie: bool| {
            let mut m = rec(NEXT_PROTOCOL, true, protocol);
            m.extend(rec(AEAD_ALGORITHM, true, aead));
            if cookie {
                m.extend(rec(NEW_COOKIE, false, b"c"));
            }
            m.extend(rec(END_OF_MESSAGE, true, b""));
            m
        };
        assert!(parse_response(&build(&[0, 0], &[0, 15], true)).is_ok());
        assert!(parse_response(&build(&[0, 1], &[0, 15], true)).unwrap_err().contains("protocol 1"));
        assert!(parse_response(&build(&[0, 0], &[0, 17], true)).unwrap_err().contains("AEAD 17"));
        assert!(parse_response(&build(&[0, 0], &[0, 15], false)).unwrap_err().contains("no cookies"));
    }

    #[test]
    fn incomplete_responses_are_recognised() {
        let full = response(b"");
        assert!(response_complete(&full));
        for cut in 0..full.len() - 4 {
            assert!(!response_complete(&full[..cut]), "a prefix of {cut} bytes looked complete");
            assert!(parse_response(&full[..cut]).is_err(), "a prefix of {cut} bytes parsed");
        }
    }

    #[test]
    fn bytes_after_the_end_are_ignored() {
        let mut m = response(b"");
        m.extend_from_slice(b"trailing");
        assert!(parse_response(&m).is_ok());
    }

    #[test]
    fn a_record_longer_than_the_response_is_refused() {
        assert!(parse_response(&[0x80, 5, 0xFF, 0xFF, 1]).is_err());
    }
}
