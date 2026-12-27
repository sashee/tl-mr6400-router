//! The commit a branch points at, from git's smart HTTP protocol, version 2 (gitprotocol-v2):
//! one `ls-refs` request, whose request and reply are pkt-lines (gitprotocol-common).
//!
//! Pure `&[u8] -> Result<_, String>`, so every malformed reply is a unit test.

/// The headers of the request (gitprotocol-http).
pub const PROTOCOL: &str = "version=2";
pub const REQUEST_TYPE: &str = "application/x-git-upload-pack-request";
pub const RESULT_TYPE: &str = "application/x-git-upload-pack-result";

fn pkt_line(payload: &str) -> String {
    format!("{:04x}{payload}", payload.len() + 4)
}

/// An `ls-refs` request for the refs whose names start with `prefix`.
pub fn ls_refs(prefix: &str) -> Vec<u8> {
    [
        pkt_line("command=ls-refs\n"),
        "0001".to_string(),
        pkt_line(&format!("ref-prefix {prefix}\n")),
        "0000".to_string(),
    ]
    .concat()
    .into_bytes()
}

/// The payloads of the data pkt-lines of `reply`, up to its end (flush-pkt or end of input).
fn pkt_lines(reply: &[u8]) -> Result<Vec<&[u8]>, String> {
    let mut lines = Vec::new();
    let mut rest = reply;
    while !rest.is_empty() {
        let length = rest
            .get(..4)
            .and_then(|l| std::str::from_utf8(l).ok())
            .filter(|l| l.bytes().all(|b| b.is_ascii_hexdigit()))
            .and_then(|l| usize::from_str_radix(l, 16).ok())
            .ok_or_else(|| format!("not a pkt-line at byte {}", reply.len() - rest.len()))?;
        match length {
            0 => break,
            1..=3 => return Err(format!("unexpected special packet {length:04x} in an ls-refs reply")),
            _ => {
                let payload = rest
                    .get(4..length)
                    .ok_or_else(|| format!("a pkt-line of {length} bytes runs past the reply"))?;
                lines.push(payload);
                rest = &rest[length..];
            }
        }
    }
    Ok(lines)
}

/// The object id `name` points at in an `ls-refs` reply ("obj-id SP refname *(SP attribute)").
/// Only an exact match counts: the request's prefix also matches longer names.
pub fn find(reply: &[u8], name: &str) -> Result<String, String> {
    for line in pkt_lines(reply)? {
        let line =
            std::str::from_utf8(line).map_err(|_| "a pkt-line of the reply is not text".to_string())?;
        let line = line.strip_suffix('\n').unwrap_or(line);
        if let Some(message) = line.strip_prefix("ERR ") {
            return Err(format!("the server refused: {message}"));
        }
        let mut fields = line.split(' ');
        let (Some(id), Some(refname)) = (fields.next(), fields.next()) else {
            return Err(format!("{line:?} is not an ls-refs line"));
        };
        if refname == name {
            if id.is_empty() || !id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
                return Err(format!("{name} points at {id:?}, which is not an object id"));
            }
            return Ok(id.to_string());
        }
    }
    Err(format!("{name} is not in the reply"))
}

#[cfg(test)]
mod tests {
    use super::*;

    const MAIN: &str = "refs/heads/main";
    const SHA1: &str = "dac70d89c6334819a47b36570bd599c83ba64819";

    fn reply(lines: &[&str]) -> Vec<u8> {
        let mut out: String = lines.iter().map(|l| pkt_line(&format!("{l}\n"))).collect();
        out.push_str("0000");
        out.into_bytes()
    }

    #[test]
    fn the_request_is_what_git_sends() {
        assert_eq!(ls_refs(MAIN), b"0014command=ls-refs\n0001001fref-prefix refs/heads/main\n0000");
    }

    #[test]
    fn githubs_reply_gives_the_commit() {
        // What github.com answered for this repository (2026-12-27).
        let real = format!("003d{SHA1} refs/heads/main\n0000");
        assert_eq!(find(real.as_bytes(), MAIN), Ok(SHA1.to_string()));
    }

    #[test]
    fn only_the_exact_name_counts() {
        let other = "1111111111111111111111111111111111111111";
        let lines =
            [&format!("{other} refs/heads/main2"), &format!("{SHA1} refs/heads/main symref-target:x")];
        assert_eq!(find(&reply(&lines.map(String::as_str)), MAIN), Ok(SHA1.to_string()));
        assert!(
            find(&reply(&[&format!("{other} refs/heads/maintenance")]), MAIN)
                .unwrap_err()
                .contains("not in the reply")
        );
        assert!(find(b"0000", MAIN).unwrap_err().contains("not in the reply"));
        assert!(find(b"", MAIN).unwrap_err().contains("not in the reply"));
    }

    #[test]
    fn the_hash_length_is_not_fixed() {
        let sha256 = "a".repeat(64);
        assert_eq!(find(&reply(&[&format!("{sha256} {MAIN}")]), MAIN), Ok(sha256));
    }

    #[test]
    fn what_is_not_an_object_id_is_refused() {
        for id in ["", "DAC70D89C6334819A47B36570BD599C83BA64819", "dac70d89/../x", "zz"] {
            let error = find(&reply(&[&format!("{id} {MAIN}")]), MAIN).unwrap_err();
            assert!(error.contains("not an object id"), "{id:?}: {error}");
        }
    }

    #[test]
    fn malformed_replies_are_refused() {
        let cut = format!("003d{SHA1} refs/heads/ma");
        for (bad, expected) in [
            (cut.as_bytes(), "runs past the reply"),
            (b"zzzz".as_slice(), "not a pkt-line"),
            (b"00", "not a pkt-line"),
            (b"0001", "special packet"),
            (b"0009\xff\xfe\xfd\xfc\xfb", "not text"),
            (b"0009only\n0000", "not an ls-refs line"),
            (b"0015ERR access denied0000", "the server refused: access denied"),
        ] {
            let error = find(bad, MAIN).unwrap_err();
            assert!(error.contains(expected), "{bad:?}: {error}");
        }
    }
}
