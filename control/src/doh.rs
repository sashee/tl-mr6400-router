//! DNS over HTTPS (RFC 8484) over HTTP/2: POST queries to one server over one connection.

use std::future::Future;
use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;

use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::Incoming;
use hyper::client::conn::http2::{self, SendRequest};
use hyper::header::{ACCEPT, CONTENT_TYPE};
use hyper::{Request, Response, StatusCode};
use hyper_util::rt::{TokioExecutor, TokioIo};
use rustls::ClientConfig;
use rustls::pki_types::CertificateDer;
use tokio::task::JoinHandle;

use crate::config::DohServer;
use crate::eyeballs::{self, Addresses};
use crate::{dns, random, tls};

pub const ALPN: &[&[u8]] = &[b"h2"];
const DNS_MESSAGE: &str = "application/dns-message";
const MAX_ANSWER: usize = 65_535;
/// How often a query the server refused to process is sent again.
const REFUSED_RETRIES: usize = 3;

/// A connection to a DoH server.
pub struct Connection {
    server: &'static DohServer,
    sender: SendRequest<Full<Bytes>>,
    /// Drives the connection; aborted when the connection is dropped.
    task: JoinHandle<()>,
    pub peer: SocketAddr,
    pub chain: Vec<CertificateDer<'static>>,
    pub description: String,
}

impl Drop for Connection {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// An error with its causes: hyper's own message alone is often just "http2 error".
fn detailed(error: &dyn std::error::Error) -> String {
    let mut message = error.to_string();
    let mut source = error.source();
    while let Some(cause) = source {
        message = format!("{message}: {cause}");
        source = cause.source();
    }
    message
}

/// Whether the server refused the stream before processing it (RFC 9113 §8.7): some servers
/// refuse a second stream on a new connection, and the request may be sent again.
fn refused(error: &hyper::Error) -> bool {
    std::error::Error::source(error)
        .and_then(|cause| cause.downcast_ref::<h2::Error>())
        .is_some_and(|e| e.reason() == Some(h2::Reason::REFUSED_STREAM))
}

pub async fn connect(server: &'static DohServer, config: &Arc<ClientConfig>) -> Result<Connection, String> {
    let addresses = Addresses::known(server.addresses()?);
    let (peer, stream) = tls::connect(config, server.host, addresses, 443).await?;
    if stream.get_ref().1.alpn_protocol() != Some(b"h2") {
        return Err(format!("{} at {peer} does not offer HTTP/2", server.host));
    }
    let chain = tls::chain(&stream);
    let description = tls::describe(&stream);
    let (sender, connection) = http2::handshake(TokioExecutor::new(), TokioIo::new(stream))
        .await
        .map_err(|e| format!("HTTP/2 with {} at {peer} failed: {}", server.host, detailed(&e)))?;
    let task = tokio::spawn(async move { drop(connection.await) });
    Ok(Connection { server, sender, task, peer, chain, description })
}

/// The addresses of type `qtype` in a DoH answer.
async fn answer(response: Response<Incoming>, id: u16, qtype: u16) -> Result<Vec<IpAddr>, String> {
    if response.status() != StatusCode::OK {
        return Err(format!("the server answered HTTP {}", response.status()));
    }
    let content_type = response.headers().get(CONTENT_TYPE).and_then(|v| v.to_str().ok()).unwrap_or("");
    if !content_type.starts_with(DNS_MESSAGE) {
        return Err(format!("the answer is {content_type:?}, not {DNS_MESSAGE}"));
    }
    let body = Limited::new(response.into_body(), MAX_ANSWER)
        .collect()
        .await
        .map_err(|e| format!("cannot read the answer: {e}"))?
        .to_bytes();
    dns::parse_response(&body, id, qtype)
}

impl Connection {
    fn request(&self, name: &str, qtype: u16) -> Result<(Request<Full<Bytes>>, u16), String> {
        let id = random::u16()?;
        let request = Request::post(format!("https://{}{}", self.server.host, self.server.path))
            .header(CONTENT_TYPE, DNS_MESSAGE)
            .header(ACCEPT, DNS_MESSAGE)
            .body(Full::new(Bytes::from(dns::encode_query(id, name, qtype)?)))
            .map_err(|e| e.to_string())?;
        Ok((request, id))
    }

    /// One query, on a stream of its own.
    fn query(&self, name: &str, qtype: u16) -> impl Future<Output = Result<Vec<IpAddr>, String>> + use<> {
        let mut sender = self.sender.clone();
        let requests: Result<Vec<_>, String> =
            (0..=REFUSED_RETRIES).map(|_| self.request(name, qtype)).collect();
        async move {
            let mut requests = requests?.into_iter();
            loop {
                let (request, id) = requests.next().ok_or("the server refused the query every time")?;
                sender.ready().await.map_err(|e| detailed(&e))?;
                match sender.send_request(request).await {
                    Ok(response) => return answer(response, id, qtype).await,
                    Err(e) if refused(&e) && requests.len() > 0 => continue,
                    Err(e) => return Err(detailed(&e)),
                }
            }
        }
    }

    /// The IPv6 and IPv4 addresses of `name`: AAAA and A asked at once, and the A answer may
    /// still be coming (RFC 8305 §3).
    pub async fn resolve(&self, name: &str) -> Result<Addresses<'static>, String> {
        eyeballs::resolve(self.query(name, dns::TYPE_AAAA), self.query(name, dns::TYPE_A))
            .await
            .map_err(|e| format!("cannot resolve {name} with {}: {e}", self.server.host))
    }
}
