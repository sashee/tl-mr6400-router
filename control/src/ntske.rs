//! An NTS session: key establishment over TLS (RFC 8915 §4), then authenticated NTP requests
//! over UDP, raced across the server's addresses (RFC 8305).

use std::cell::Cell;
use std::net::SocketAddr;
use std::sync::Arc;

use std::time::Duration;

use rustls::ClientConfig;
use rustls::pki_types::CertificateDer;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UdpSocket;
use tokio::time::timeout;
use zeroize::Zeroizing;

use crate::eyeballs::{self, Addresses};
use crate::{clock, ntp, nts, random, tls};

/// A key establishment response is a handful of cookies.
const MAX_RESPONSE: usize = 64 * 1024;

pub struct Session {
    pub peer: SocketAddr,
    pub agreement: nts::Agreement,
    c2s: Zeroizing<[u8; nts::KEY_LENGTH]>,
    s2c: Zeroizing<[u8; nts::KEY_LENGTH]>,
    pub chain: Vec<CertificateDer<'static>>,
    pub description: String,
}

/// One NTP exchange: the server's timestamps and the local clock around them.
#[derive(Debug, Clone, Copy)]
pub struct Sample {
    pub sent: i64,
    pub reply: ntp::Reply,
    pub received: i64,
}

impl Sample {
    pub fn offset(&self) -> Result<i64, String> {
        ntp::offset(self.sent, &self.reply, self.received)
    }
}

pub async fn establish(
    config: &Arc<ClientConfig>,
    host: &str,
    addresses: Addresses<'_>,
) -> Result<Session, String> {
    let (peer, mut stream) = tls::connect(config, host, addresses, nts::NTS_KE_PORT).await?;
    let description = tls::describe(&stream);
    let alpn = stream.get_ref().1.alpn_protocol();
    if alpn != Some(nts::ALPN) {
        return Err(format!(
            "{host} at {peer} did not agree to NTS-KE (ALPN {:?})",
            alpn.map(String::from_utf8_lossy)
        ));
    }
    let failed = |e: std::io::Error| format!("NTS-KE with {host} at {peer} failed: {e}");
    stream.write_all(&nts::request()).await.map_err(failed)?;
    stream.flush().await.map_err(failed)?;

    let mut response = Vec::new();
    let mut chunk = [0u8; 4096];
    while !nts::response_complete(&response) {
        match stream.read(&mut chunk).await {
            Ok(0) => break,
            Ok(read) => response.extend_from_slice(&chunk[..read]),
            // Servers may close without close_notify once they have answered; whether the
            // answer is complete is decided by what arrived.
            Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(e) => return Err(failed(e)),
        }
        if response.len() > MAX_RESPONSE {
            return Err(format!("the NTS-KE response of {host} is larger than {MAX_RESPONSE} bytes"));
        }
    }
    let agreement =
        nts::parse_response(&response).map_err(|e| format!("NTS-KE with {host} at {peer}: {e}"))?;

    let connection = stream.get_ref().1;
    let export = |client_to_server| {
        connection
            .export_keying_material(
                [0u8; nts::KEY_LENGTH],
                nts::EXPORTER_LABEL,
                Some(&nts::exporter_context(client_to_server)),
            )
            .map(Zeroizing::new)
            .map_err(|e| format!("cannot export the NTS keys of {host}: {e}"))
    };
    Ok(Session {
        peer,
        c2s: export(true)?,
        s2c: export(false)?,
        agreement,
        chain: tls::chain(&stream),
        description,
    })
}

/// Seconds to wait for an answer before sending another request (UDP may lose either).
const RETRANSMIT: [u64; 6] = [1, 2, 4, 8, 16, 32];

/// The cookie the next request spends.
fn take_cookie<'a>(session: &'a Session, spent: &Cell<usize>) -> Option<&'a [u8]> {
    let cookie = session.agreement.cookies.get(spent.get())?;
    spent.set(spent.get() + 1);
    Some(cookie)
}

/// Requests to `server` until one is answered: another one, with a cookie of its own, after
/// each `RETRANSMIT` interval without an answer. A late answer to an earlier request counts.
async fn exchange(session: &Session, server: SocketAddr, spent: &Cell<usize>) -> Result<Sample, String> {
    let local: SocketAddr = if server.is_ipv4() { ([0, 0, 0, 0], 0).into() } else { ([0u16; 8], 0).into() };
    let socket = UdpSocket::bind(local).await.map_err(|e| e.to_string())?;
    socket.connect(server).await.map_err(|e| e.to_string())?;
    // (unique identifier, transmit field, local time) of every request sent.
    let mut requests: Vec<([u8; ntp::UNIQUE_ID_LENGTH], [u8; 8], i64)> = Vec::new();
    let mut buffer = [0u8; 2048];
    for wait in RETRANSMIT.into_iter().map(|s| Some(Duration::from_secs(s))).chain([None]) {
        if let Some(cookie) = take_cookie(session, spent) {
            let unique_id = random::bytes()?;
            let transmit = random::bytes()?;
            let request =
                ntp::request(cookie, session.c2s.as_ref(), &unique_id, &random::bytes()?, &transmit)?;
            let sent = clock::now();
            socket.send(&request).await.map_err(|e| e.to_string())?;
            requests.push((unique_id, transmit, sent));
        } else if requests.is_empty() {
            return Err("no cookie left".to_string());
        }
        let length = match wait {
            Some(wait) => match timeout(wait, socket.recv(&mut buffer)).await {
                Ok(received) => received,
                Err(_) => continue,
            },
            None => socket.recv(&mut buffer).await,
        }
        .map_err(|e| e.to_string())?;
        let received = clock::now();
        let reply = &buffer[..length];
        // The request it answers, by the origin timestamp it echoes; checked in full below.
        let (unique_id, transmit, sent) = requests
            .iter()
            .find(|(_, transmit, _)| reply.get(24..32) == Some(transmit.as_slice()))
            .unwrap_or(&requests[requests.len() - 1]);
        let reply = ntp::parse_reply(reply, session.s2c.as_ref(), unique_id, transmit)?;
        return Ok(Sample { sent: *sent, reply, received });
    }
    unreachable!("the last wait has no limit")
}

/// The time from the first of `servers` (at `port`) that answers.
pub async fn ask_time(
    session: &Session,
    servers: Addresses<'_>,
    port: u16,
) -> Result<(SocketAddr, Sample), String> {
    let spent = Cell::new(0);
    let (address, sample) =
        eyeballs::race(servers, |address, _| exchange(session, SocketAddr::new(address, port), &spent))
            .await
            .map_err(|failures| {
                format!("no NTP reply from port {port}: {}", eyeballs::describe(&failures))
            })?;
    Ok((SocketAddr::new(address, port), sample))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::decide::SECOND;
    use std::net::IpAddr;
    use std::time::Instant;

    const S2C: [u8; 32] = [9; 32];

    fn session(cookies: usize) -> Session {
        Session {
            peer: "127.0.0.1:4460".parse().unwrap(),
            agreement: nts::Agreement {
                cookies: (0..cookies).map(|i| vec![i as u8; 8]).collect(),
                server: None,
                port: None,
            },
            c2s: Zeroizing::new([7; 32]),
            s2c: Zeroizing::new(S2C),
            chain: Vec::new(),
            description: String::new(),
        }
    }

    /// A server on localhost that gets requests and answers the ones `respond` picks (by the
    /// number of the request; it may answer an earlier one), with garbage for `None`.
    async fn server(respond: fn(usize) -> Option<Option<usize>>) -> u16 {
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let port = socket.local_addr().unwrap().port();
        tokio::spawn(async move {
            let mut requests = Vec::new();
            let mut buffer = [0u8; 2048];
            loop {
                let (length, client) = socket.recv_from(&mut buffer).await.unwrap();
                requests.push(buffer[..length].to_vec());
                let now = clock::now();
                match respond(requests.len() - 1) {
                    Some(Some(n)) => {
                        let reply = ntp::server_reply(&requests[n], &S2C, now + 5 * SECOND, now + 5 * SECOND);
                        socket.send_to(&reply, client).await.unwrap();
                    }
                    Some(None) => drop(socket.send_to(b"garbage", client).await),
                    None => {}
                }
            }
        });
        port
    }

    fn localhost() -> Addresses<'static> {
        Addresses::known(vec![IpAddr::from([127, 0, 0, 1])])
    }

    #[tokio::test]
    async fn an_answered_request_gives_the_offset() {
        let port = server(|n| Some(Some(n))).await;
        let (_, sample) = ask_time(&session(8), localhost(), port).await.unwrap();
        assert!((sample.offset().unwrap() - 5 * SECOND).abs() < SECOND / 10);
    }

    #[tokio::test]
    async fn a_lost_request_is_sent_again_with_another_cookie() {
        let port = server(|n| (n == 1).then_some(Some(1))).await;
        let started = Instant::now();
        let (_, sample) = ask_time(&session(8), localhost(), port).await.unwrap();
        assert!(started.elapsed() >= Duration::from_secs(1), "the second request went out at once");
        assert!((sample.offset().unwrap() - 5 * SECOND).abs() < SECOND / 10);
    }

    #[tokio::test]
    async fn a_late_answer_to_an_earlier_request_counts_with_its_own_send_time() {
        // Request 0 is answered only once request 1 arrived, 1 s later: with request 0's send
        // time, the offset includes that second of delay halved; with request 1's it would not.
        let port = server(|n| (n == 1).then_some(Some(0))).await;
        let (_, sample) = ask_time(&session(8), localhost(), port).await.unwrap();
        let offset = sample.offset().unwrap();
        assert!(offset > 5 * SECOND + SECOND / 3 && offset < 6 * SECOND, "offset {offset}");
    }

    #[tokio::test]
    async fn an_answer_that_is_not_authentic_fails() {
        let port = server(|_| Some(None)).await;
        let error = ask_time(&session(8), localhost(), port).await.err().unwrap();
        assert!(error.contains("shorter than an NTP header"), "{error}");
    }

    #[tokio::test]
    async fn without_cookies_nothing_is_sent() {
        let port = server(|n| Some(Some(n))).await;
        let error = ask_time(&session(0), localhost(), port).await.err().unwrap();
        assert!(error.contains("no cookie left"), "{error}");
    }
}
