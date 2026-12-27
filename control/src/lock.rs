//! Runs that must not overlap, across processes (the service and a command run over SSH):
//! an exclusive, non-blocking `flock` on a file opened without following symlinks.
//!
//! The kernel releases the lock when the file is closed, also when the process dies, so a
//! lock is never left behind. The lock file itself is never deleted: a run that deleted it
//! would let the next one lock a new file at the same path while another still holds the old.

use std::fs::{File, OpenOptions, TryLockError};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

/// Held until dropped.
#[derive(Debug)]
pub struct Lock {
    _file: File,
}

pub fn try_lock(path: &Path) -> Result<Lock, String> {
    let what = path.display();
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(nix::libc::O_NOFOLLOW)
        .open(path)
        .map_err(|e| format!("cannot open the lock {what}: {e}"))?;
    match file.try_lock() {
        Ok(()) => Ok(Lock { _file: file }),
        Err(TryLockError::WouldBlock) => Err(format!("{what} is locked: another run is in progress")),
        Err(TryLockError::Error(e)) => Err(format!("cannot lock {what}: {e}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn directory(name: &str) -> std::path::PathBuf {
        let directory = std::env::temp_dir().join(format!("lock-test-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).unwrap();
        directory
    }

    #[test]
    fn a_second_lock_fails_until_the_first_is_released() {
        let path = directory("twice").join("run.lock");
        let first = try_lock(&path).unwrap();
        // A lock belongs to the open file, so even this process cannot take it twice.
        assert!(try_lock(&path).unwrap_err().contains("another run is in progress"));
        drop(first);
        let again = try_lock(&path).unwrap();
        drop(again);
        assert!(path.exists(), "the lock file is kept");
    }

    #[test]
    fn a_symlink_is_not_followed() {
        let directory = directory("symlink");
        let target = directory.join("target");
        let link = directory.join("run.lock");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(try_lock(&link).unwrap_err().starts_with("cannot open the lock"));
        assert!(!target.exists(), "the lock was created through the symlink");
    }
}
