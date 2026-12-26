//! Random bytes from the kernel, through aws-lc.

pub fn bytes<const N: usize>() -> Result<[u8; N], String> {
    let mut out = [0u8; N];
    aws_lc_rs::rand::fill(&mut out).map_err(|_| "cannot get random bytes".to_string())?;
    Ok(out)
}

pub fn u64() -> Result<u64, String> {
    bytes().map(u64::from_ne_bytes)
}

pub fn u16() -> Result<u16, String> {
    bytes().map(u16::from_ne_bytes)
}
