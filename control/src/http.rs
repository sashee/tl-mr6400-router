//! HTTPS over HTTP/2: connections (shared with DoH), and requests that follow redirects with
//! every host resolved through one DoH server.

use std::net::SocketAddr;
use std::sync::Arc;

use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::Incoming;
use hyper::client::conn::http2::{self, SendRequest};
use hyper::header::{HeaderName, LOCATION};
use hyper::{Request, Response, StatusCode};
use hyper_util::rt::{TokioExecutor, TokioIo};
use rustls::ClientConfig;
use rustls::pki_types::CertificateDer;
use tokio::task::JoinHandle;

use crate::doh;
use crate::eyeballs::Addresses;
use crate::tls;

pub const ALPN: &[&[u8]] = &[b"h2"];
const PORT: u16 = 443;
/// How many redirects a request follows.
pub const MAX_REDIRECTS: usize = 10;

/// An error with its causes: hyper's own message alone is often just "http2 error".
pub fn detailed(error: &dyn std::error::Error) -> String {
    let mut message = error.to_string();
    let mut source = error.source();
    while let Some(cause) = source {
        message = format!("{message}: {cause}");
        source = cause.source();
    }
    message
}

/// An HTTP/2 connection over TLS.
pub struct Connection {
    pub sender: SendRequest<Full<Bytes>>,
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

/// A TLS connection to the first of `addresses` that answers (RFC 8305), then HTTP/2.
pub async fn connect(
    config: &Arc<ClientConfig>,
    host: &str,
    addresses: Addresses<'_>,
    port: u16,
) -> Result<Connection, String> {
    let (peer, stream) = tls::connect(config, host, addresses, port).await?;
    if stream.get_ref().1.alpn_protocol() != Some(b"h2") {
        return Err(format!("{host} at {peer} does not offer HTTP/2"));
    }
    let chain = tls::chain(&stream);
    let description = tls::describe(&stream);
    let (sender, connection) = http2::handshake(TokioExecutor::new(), TokioIo::new(stream))
        .await
        .map_err(|e| format!("HTTP/2 with {host} at {peer} failed: {}", detailed(&e)))?;
    let task = tokio::spawn(async move { drop(connection.await) });
    Ok(Connection { sender, task, peer, chain, description })
}

/// An https URL: the host, the port and the path with the query.
#[derive(Debug, Clone, PartialEq)]
pub struct Url {
    pub host: String,
    pub port: u16,
    pub path: String,
}

impl std::fmt::Display for Url {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.port {
            PORT => write!(f, "https://{}{}", self.host, self.path),
            port => write!(f, "https://{}:{port}{}", self.host, self.path),
        }
    }
}

impl Url {
    /// `https://host[:port][/path]`. Host names only: no addresses, no user information.
    pub fn parse(url: &str) -> Result<Url, String> {
        let rest = url.strip_prefix("https://").ok_or_else(|| format!("{url:?} is not an https URL"))?;
        let (authority, path) = rest.find(['/', '?']).map_or((rest, "/"), |at| rest.split_at(at));
        let (host, port) = match authority.rsplit_once(':') {
            Some((host, port)) => (
                host,
                port.parse::<u16>().ok().filter(|p| *p != 0).ok_or_else(|| format!("{url:?}: bad port"))?,
            ),
            None => (authority, PORT),
        };
        if host.is_empty() || host.contains(['@', '[', ']']) || host.parse::<std::net::IpAddr>().is_ok() {
            return Err(format!("{url:?}: the host is not a name"));
        }
        tls::server_name(host)?;
        let path = if path.starts_with('?') { format!("/{path}") } else { path.to_string() };
        if path.bytes().any(|b| b.is_ascii_control() || b == b' ' || b == b'#') {
            return Err(format!("{url:?}: the path has characters a URL may not"));
        }
        Ok(Url { host: host.to_ascii_lowercase(), port, path })
    }

    /// The URL without its query, for messages: a query may hold a signed token.
    pub fn shown(&self) -> String {
        let path = self.path.split('?').next().unwrap_or("");
        Url { path: path.to_string(), ..self.clone() }.to_string()
    }

    /// Where a redirect from this URL to `location` (a Location header) goes: an https URL,
    /// or a path on the same server.
    pub fn join(&self, location: &str) -> Result<Url, String> {
        if location.starts_with("https://") {
            Url::parse(location)
        } else if location.starts_with('/') && !location.starts_with("//") {
            Url::parse(&format!("https://{}:{}{location}", self.host, self.port))
        } else {
            Err(format!("redirected to {location:?}, which is not an https URL or a path"))
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Method {
    Get,
    Post,
}

/// The method of the request a redirect with `status` calls for, if it is one: 307 and 308
/// keep the method (and the body), 301, 302 and 303 continue with GET (as browsers do).
pub fn redirect(method: Method, status: StatusCode) -> Option<Method> {
    match status.as_u16() {
        301..=303 => Some(Method::Get),
        307 | 308 => Some(method),
        _ => None,
    }
}

pub struct Outgoing {
    pub method: Method,
    pub url: Url,
    pub headers: Vec<(HeaderName, &'static str)>,
    pub body: Bytes,
}

/// A response, with the connection it is read from.
pub struct Fetched {
    pub response: Response<Incoming>,
    /// Where the response came from, after redirects.
    pub url: Url,
    _connection: Connection,
}

fn build(request: &Outgoing) -> Result<Request<Full<Bytes>>, String> {
    let mut builder = Request::builder()
        .method(match request.method {
            Method::Get => hyper::Method::GET,
            Method::Post => hyper::Method::POST,
        })
        .uri(request.url.to_string());
    for (name, value) in &request.headers {
        builder = builder.header(name, *value);
    }
    builder.body(Full::new(request.body.clone())).map_err(|e| format!("{}: {e}", request.url.shown()))
}

/// Send `request` and follow up to `MAX_REDIRECTS` redirects, resolving every host with
/// `resolver`. Any final status is returned; the caller decides what it accepts.
pub async fn send(
    config: &Arc<ClientConfig>,
    resolver: &doh::Connection,
    request: Outgoing,
) -> Result<Fetched, String> {
    let mut request = request;
    for _ in 0..=MAX_REDIRECTS {
        let url = request.url.clone();
        let addresses = resolver.resolve(&url.host).await?;
        let connection = connect(config, &url.host, addresses, url.port).await?;
        let shown = url.shown();
        let mut sender = connection.sender.clone();
        sender.ready().await.map_err(|e| format!("{shown}: {}", detailed(&e)))?;
        let response =
            sender.send_request(build(&request)?).await.map_err(|e| format!("{shown}: {}", detailed(&e)))?;
        let Some(method) = redirect(request.method, response.status()) else {
            return Ok(Fetched { response, url, _connection: connection });
        };
        let location = response
            .headers()
            .get(LOCATION)
            .and_then(|l| l.to_str().ok())
            .ok_or_else(|| format!("{shown} answered {} without a usable Location", response.status()))?;
        let next = url.join(location)?;
        eprintln!("{shown} redirects ({}) to {}", response.status().as_u16(), next.shown());
        let body = if method == request.method { request.body.clone() } else { Bytes::new() };
        request = Outgoing { method, url: next, headers: request.headers, body };
    }
    Err(format!("more than {MAX_REDIRECTS} redirects"))
}

/// The body of a response, refused if it is larger than `limit` bytes.
pub async fn read(fetched: Fetched, limit: usize) -> Result<Bytes, String> {
    let url = fetched.url.shown();
    Limited::new(fetched.response.into_body(), limit)
        .collect()
        .await
        .map(|body| body.to_bytes())
        .map_err(|e| format!("cannot read the answer of {url}: {e}"))
}

/// Hand the body of a response to `chunk`, piece by piece, as it arrives.
pub async fn stream(
    fetched: Fetched,
    mut chunk: impl FnMut(&[u8]) -> Result<(), String>,
) -> Result<(), String> {
    let url = fetched.url.shown();
    let mut body = fetched.response.into_body();
    while let Some(frame) = body.frame().await {
        let frame = frame.map_err(|e| format!("cannot read the answer of {url}: {}", detailed(&e)))?;
        if let Ok(data) = frame.into_data() {
            chunk(&data)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn url(s: &str) -> Url {
        Url::parse(s).unwrap()
    }

    #[test]
    fn urls_are_parsed() {
        assert_eq!(
            url("https://github.com/a/b.git/x"),
            Url { host: "github.com".into(), port: 443, path: "/a/b.git/x".into() }
        );
        assert_eq!(
            url("https://Example.COM"),
            Url { host: "example.com".into(), port: 443, path: "/".into() }
        );
        assert_eq!(
            url("https://a.example:8443/p?q=1&r=%2F"),
            Url { host: "a.example".into(), port: 8443, path: "/p?q=1&r=%2F".into() }
        );
        assert_eq!(url("https://a.example?x").path, "/?x");
        assert_eq!(url("https://a.example:8443/p").to_string(), "https://a.example:8443/p");
        assert_eq!(url("https://a.example/p?q").to_string(), "https://a.example/p?q");
    }

    #[test]
    fn urls_that_are_not_https_with_a_host_name_are_refused() {
        for bad in [
            "http://a.example/",
            "ftp://a.example/",
            "https://",
            "https:///path",
            "https://1.2.3.4/",
            "https://[::1]/",
            "https://user@a.example/",
            "https://a.example:0/",
            "https://a.example:99999/",
            "https://a.example:x/",
            "https://a.example/with space",
            "https://a.example/frag#ment",
            "https://bad_host!/",
        ] {
            assert!(Url::parse(bad).is_err(), "{bad} was accepted");
        }
    }

    #[test]
    fn redirects_go_to_https_urls_or_paths_on_the_same_server() {
        let base = url("https://github.com:444/a/b?x");
        assert_eq!(
            base.join("https://assets.example/f?sig=1").unwrap(),
            url("https://assets.example/f?sig=1")
        );
        assert_eq!(base.join("/c/d").unwrap(), url("https://github.com:444/c/d"));
        for bad in ["http://assets.example/f", "//assets.example/f", "relative/path", "", "javascript:x"] {
            assert!(base.join(bad).is_err(), "{bad:?} was followed");
        }
    }

    #[test]
    fn redirects_keep_or_change_the_method_like_browsers() {
        for status in [301, 302, 303] {
            let status = StatusCode::from_u16(status).unwrap();
            assert_eq!(redirect(Method::Post, status), Some(Method::Get));
            assert_eq!(redirect(Method::Get, status), Some(Method::Get));
        }
        for status in [307, 308] {
            let status = StatusCode::from_u16(status).unwrap();
            assert_eq!(redirect(Method::Post, status), Some(Method::Post));
            assert_eq!(redirect(Method::Get, status), Some(Method::Get));
        }
        for status in [200, 204, 304, 404, 500] {
            assert_eq!(redirect(Method::Get, StatusCode::from_u16(status).unwrap()), None);
        }
    }

    #[test]
    fn signed_queries_stay_out_of_messages() {
        assert_eq!(url("https://a.example/f/g?sig=secret").shown(), "https://a.example/f/g");
        assert_eq!(url("https://a.example:8443?sig=secret").shown(), "https://a.example:8443/");
        assert_eq!(url("https://a.example").shown(), "https://a.example/");
    }
}
