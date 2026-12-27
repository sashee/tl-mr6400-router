//! The repository the upgrade installs builds of (config::UPGRADE): the commit its branch
//! points at, over git's smart HTTP protocol, and the release file of a commit, which
//! .github/workflows/publish.yml publishes as `build-<commit>`.
//!
//! Each request resolves names with a DoH server chosen at random from the providers, and
//! checks certificates against the system clock.

use std::sync::Arc;

use hyper::StatusCode;
use hyper::header::{ACCEPT, CONTENT_LENGTH, CONTENT_TYPE, HeaderName, USER_AGENT};
use rustls::ClientConfig;

use crate::config::{DOH_SERVERS, UPGRADE};
use crate::http::{self, Fetched, Method, Outgoing, Url};
use crate::{doh, gitrefs, random};

/// The release of a commit (publish.yml).
pub const TAG_PREFIX: &str = "build-";
/// An ls-refs reply for one branch is a line or two.
const MAX_REFS: usize = 64 * 1024;
const AGENT: &str = "router-control";

pub fn refs_url() -> String {
    format!("https://{}/{}.git/git-upload-pack", UPGRADE.host, UPGRADE.repository)
}

pub fn branch() -> String {
    format!("refs/heads/{}", UPGRADE.branch)
}

pub fn release_url(commit: &str) -> String {
    format!(
        "https://{}/{}/releases/download/{TAG_PREFIX}{commit}/{}",
        UPGRADE.host, UPGRADE.repository, UPGRADE.file
    )
}

/// A connection to a DoH server chosen at random.
async fn resolver(tls: &Arc<ClientConfig>) -> Result<doh::Connection, String> {
    let server = &DOH_SERVERS[(random::u64()? % DOH_SERVERS.len() as u64) as usize];
    let resolver = doh::connect(server, tls).await?;
    eprintln!("upgrade: resolving with DoH {} at {}", resolver.host(), resolver.connection.peer);
    Ok(resolver)
}

fn ok(fetched: &Fetched) -> Result<(), String> {
    match fetched.response.status() {
        StatusCode::OK => Ok(()),
        status => Err(format!("{} answered HTTP {status}", fetched.url.shown())),
    }
}

/// The commit the configured branch points at.
pub async fn latest(tls: &Arc<ClientConfig>) -> Result<String, String> {
    let resolver = resolver(tls).await?;
    let request = Outgoing {
        method: Method::Post,
        url: Url::parse(&refs_url())?,
        headers: vec![
            (HeaderName::from_static("git-protocol"), gitrefs::PROTOCOL),
            (CONTENT_TYPE, gitrefs::REQUEST_TYPE),
            (ACCEPT, gitrefs::RESULT_TYPE),
            (USER_AGENT, AGENT),
        ],
        body: gitrefs::ls_refs(&branch()).into(),
    };
    let fetched = http::send(tls, &resolver, request).await?;
    ok(&fetched)?;
    let reply = http::read(fetched, MAX_REFS).await?;
    gitrefs::find(&reply, &branch())
}

/// The release file of `commit`, handed to `chunk` as it arrives; refused if it is larger
/// than `limit` bytes.
pub async fn download(
    tls: &Arc<ClientConfig>,
    commit: &str,
    limit: u64,
    chunk: impl FnMut(&[u8]) -> Result<(), String>,
) -> Result<(), String> {
    let resolver = resolver(tls).await?;
    let request = Outgoing {
        method: Method::Get,
        url: Url::parse(&release_url(commit))?,
        headers: vec![(USER_AGENT, AGENT)],
        body: Default::default(),
    };
    let fetched = http::send(tls, &resolver, request).await?;
    ok(&fetched)?;
    let length =
        fetched.response.headers().get(CONTENT_LENGTH).and_then(|v| v.to_str().ok()?.parse::<u64>().ok());
    if length.is_some_and(|length| length > limit) {
        return Err(format!("the file is larger than {limit} bytes ({} bytes)", length.unwrap_or_default()));
    }
    http::stream(fetched, chunk).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_urls_are_the_repositorys() {
        let base = format!("https://{}/{}", UPGRADE.host, UPGRADE.repository);
        assert_eq!(refs_url(), format!("{base}.git/git-upload-pack"));
        let commit = "44c0d07ceecdb1eb9cc425ee56f7274ed5ab0460";
        assert_eq!(release_url(commit), format!("{base}/releases/download/build-{commit}/{}", UPGRADE.file));
        for url in [refs_url(), release_url(commit)] {
            assert_eq!(Url::parse(&url).unwrap().to_string(), url);
        }
        assert_eq!(branch(), format!("refs/heads/{}", UPGRADE.branch));
    }
}
