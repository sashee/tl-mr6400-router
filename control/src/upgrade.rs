//! The upgrade process (spec/control-script.md): install the newest build of the repository
//! if the router does not run it.
//!
//! The steps, in order: lock against another run; the clock must count as synchronized; any
//! image a crashed run left behind is deleted; enough memory must be available; the newest
//! commit (git's ls-refs) is compared with the running one (/etc/build-info); that commit's
//! release file is saved to a new file of a fixed name; `sysupgrade -T` checks it; `sysupgrade`
//! installs it.
//!
//! Any failure aborts the run, and once the image file may exist, deletes it (it lives in RAM),
//! until `sysupgrade` is started. Everything up to then must finish within `TIMEOUT`.
//! `sysupgrade` is never interrupted, and its image is never deleted: the command hands the
//! image to procd and may return (its ubus call loses the connection) before procd, having
//! stopped every process, this one too, writes the image to the flash and reboots. Its exit
//! status does not tell that apart from procd refusing the image; if nothing was installed,
//! the next run deletes the image, and a reboot empties the RAM anyway.
//!
//! The network and sysupgrade are `Effects`, so that the steps can be tested without either.

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::Duration;

use rustls::ClientConfig;
use tokio::time::timeout;

use crate::{github, lock};

/// Everything before `sysupgrade` must take less than this.
pub const TIMEOUT: Duration = Duration::from_secs(10 * 60);
/// The run needs at least this much available memory: the image is stored in RAM.
pub const MIN_MEMORY: u64 = 8 * 1024 * 1024;
/// No image is larger than this (the router's firmware partition is 7808 KiB).
pub const MAX_IMAGE: u64 = 8 * 1024 * 1024;
const SYSUPGRADE: &str = "/sbin/sysupgrade";

/// The files the run uses.
pub struct Paths {
    pub lock: PathBuf,
    pub image: PathBuf,
    pub build_info: PathBuf,
    pub meminfo: PathBuf,
}

impl Paths {
    pub fn system() -> Self {
        Self {
            lock: "/tmp/control-script-sysupgrade.lock".into(),
            image: "/tmp/control-script-sysupgrade.bin".into(),
            build_info: "/etc/build-info".into(),
            meminfo: "/proc/meminfo".into(),
        }
    }
}

/// The image file, written up to `MAX_IMAGE` bytes.
pub struct Sink {
    file: File,
    written: u64,
}

impl Sink {
    pub fn write(&mut self, chunk: &[u8]) -> Result<(), String> {
        self.written += chunk.len() as u64;
        if self.written > MAX_IMAGE {
            return Err(format!("the file is larger than {MAX_IMAGE} bytes"));
        }
        self.file.write_all(chunk).map_err(|e| format!("cannot write the image: {e}"))
    }
}

/// What the run does beyond its own files.
pub trait Effects {
    /// The newest commit.
    async fn latest(&self) -> Result<String, String>;
    /// Save the release file of `commit` into `sink`.
    async fn download(&self, commit: &str, sink: &mut Sink) -> Result<(), String>;
    /// `sysupgrade -T`: whether the image may be installed.
    async fn check(&self, image: &Path) -> Result<(), String>;
    /// `sysupgrade`: hands the image over to be installed, which stops this program and
    /// reboots; what it said if it returns (which it also does after a handover).
    async fn install(&self, image: &Path) -> String;
}

/// The router already runs the newest commit.
#[derive(Debug, PartialEq)]
pub struct UpToDate(pub String);

/// Bytes of `MemAvailable` in /proc/meminfo.
pub fn memory_available(meminfo: &str) -> Result<u64, String> {
    meminfo
        .lines()
        .find_map(|line| line.strip_prefix("MemAvailable:"))
        .and_then(|value| value.trim().strip_suffix(" kB"))
        .and_then(|kib| kib.trim().parse::<u64>().ok())
        .map(|kib| kib * 1024)
        .ok_or_else(|| "no MemAvailable in /proc/meminfo".to_string())
}

/// The commit the router runs: the first line of /etc/build-info.
pub fn running(build_info: &str) -> Result<&str, String> {
    build_info
        .lines()
        .next()
        .filter(|line| !line.is_empty())
        .ok_or_else(|| "/etc/build-info is empty".to_string())
}

fn read(path: &Path) -> Result<String, String> {
    std::fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))
}

/// Delete `path` if it exists.
fn remove(path: &Path) -> Result<(), String> {
    match std::fs::remove_file(path) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
            Err(format!("cannot delete {}: {e}", path.display()))
        }
        _ => Ok(()),
    }
}

enum Prepared {
    UpToDate(String),
    /// The image of this commit is saved and checked.
    Ready(String),
}

/// The steps that must finish within `TIMEOUT`.
async fn prepare(paths: &Paths, effects: &impl Effects) -> Result<Prepared, String> {
    let available = memory_available(&read(&paths.meminfo)?)?;
    if available < MIN_MEMORY {
        return Err(format!(
            "only {} KiB of memory is available, {} KiB are needed",
            available / 1024,
            MIN_MEMORY / 1024
        ));
    }
    let latest = effects.latest().await?;
    let build_info = read(&paths.build_info)?;
    let current = running(&build_info)?;
    eprintln!("upgrade: running {current}, the newest is {latest}");
    if latest == current {
        return Ok(Prepared::UpToDate(latest));
    }
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(nix::libc::O_NOFOLLOW)
        .open(&paths.image)
        .map_err(|e| format!("cannot create {}: {e}", paths.image.display()))?;
    let mut sink = Sink { file, written: 0 };
    effects.download(&latest, &mut sink).await?;
    eprintln!("upgrade: saved {} bytes to {}", sink.written, paths.image.display());
    effects.check(&paths.image).await?;
    Ok(Prepared::Ready(latest))
}

/// One run. `synced`: whether the clock counts as synchronized.
pub async fn run(paths: &Paths, synced: bool, effects: &impl Effects) -> Result<UpToDate, String> {
    let _lock = lock::try_lock(&paths.lock)?;
    if !synced {
        return Err("the system clock is not synchronized".to_string());
    }
    remove(&paths.image)?;
    let prepared = timeout(TIMEOUT, prepare(paths, effects))
        .await
        .unwrap_or_else(|_| Err(format!("took more than {} minutes", TIMEOUT.as_secs() / 60)));
    let commit = match prepared {
        Ok(Prepared::UpToDate(commit)) => return Ok(UpToDate(commit)),
        Ok(Prepared::Ready(commit)) => commit,
        Err(e) => {
            let _ = remove(&paths.image);
            return Err(e);
        }
    };
    eprintln!("upgrade: installing {commit}");
    Err(effects.install(&paths.image).await)
}

/// The real effects: the repository of the built-in configuration (`github.rs`) and OpenWrt's
/// sysupgrade, whose output goes where this program's goes.
pub struct Live {
    /// Certificates checked against the system clock, HTTP/2.
    pub tls: Arc<ClientConfig>,
}

async fn sysupgrade(arguments: Vec<std::ffi::OsString>) -> Result<std::process::ExitStatus, String> {
    tokio::task::spawn_blocking(move || Command::new(SYSUPGRADE).args(arguments).status())
        .await
        .map_err(|e| format!("{SYSUPGRADE}: {e}"))?
        .map_err(|e| format!("cannot run {SYSUPGRADE}: {e}"))
}

impl Effects for Live {
    async fn latest(&self) -> Result<String, String> {
        github::latest(&self.tls).await
    }

    async fn download(&self, commit: &str, sink: &mut Sink) -> Result<(), String> {
        github::download(&self.tls, commit, MAX_IMAGE, |chunk| sink.write(chunk)).await
    }

    async fn check(&self, image: &Path) -> Result<(), String> {
        match sysupgrade(vec!["-T".into(), image.into()]).await? {
            status if status.success() => Ok(()),
            status => Err(format!("sysupgrade -T refused the image ({status})")),
        }
    }

    async fn install(&self, image: &Path) -> String {
        match sysupgrade(vec![image.into()]).await {
            Ok(status) => {
                format!("sysupgrade returned ({status}); the image stays, in case it is being installed")
            }
            Err(e) => e,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use tokio::time::sleep;

    const RUNNING: &str = "dac70d89c6334819a47b36570bd599c83ba64819";
    const NEWEST: &str = "44c0d07ceecdb1eb9cc425ee56f7274ed5ab0460";
    const MEMINFO: &str =
        "MemTotal:          59392 kB\nMemFree:            4096 kB\nMemAvailable:      17408 kB\n";

    fn paths(name: &str) -> Paths {
        let directory = std::env::temp_dir().join(format!("upgrade-test-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).unwrap();
        let paths = Paths {
            lock: directory.join("sysupgrade.lock"),
            image: directory.join("sysupgrade.bin"),
            build_info: directory.join("build-info"),
            meminfo: directory.join("meminfo"),
        };
        std::fs::write(&paths.build_info, format!("{RUNNING}\n")).unwrap();
        std::fs::write(&paths.meminfo, MEMINFO).unwrap();
        paths
    }

    /// Effects that answer as told and record what was asked of them.
    struct Fake {
        latest: Result<String, String>,
        image: Result<Vec<u8>, String>,
        download_time: Duration,
        check: Result<(), String>,
        install_time: Duration,
        calls: RefCell<Vec<String>>,
        /// The image file's content when `check` and `install` were called.
        seen: RefCell<Vec<Option<Vec<u8>>>>,
    }

    impl Fake {
        fn new() -> Self {
            Fake {
                latest: Ok(NEWEST.to_string()),
                image: Ok(b"image".to_vec()),
                download_time: Duration::ZERO,
                check: Ok(()),
                install_time: Duration::ZERO,
                calls: RefCell::new(Vec::new()),
                seen: RefCell::new(Vec::new()),
            }
        }

        fn calls(&self) -> Vec<String> {
            self.calls.borrow().clone()
        }

        fn look(&self, image: &Path) {
            self.seen.borrow_mut().push(std::fs::read(image).ok());
        }
    }

    impl Effects for Fake {
        async fn latest(&self) -> Result<String, String> {
            self.calls.borrow_mut().push("latest".to_string());
            self.latest.clone()
        }

        async fn download(&self, commit: &str, sink: &mut Sink) -> Result<(), String> {
            self.calls.borrow_mut().push(format!("download {commit}"));
            sleep(self.download_time).await;
            sink.write(self.image.as_ref().map_err(String::clone)?)
        }

        async fn check(&self, image: &Path) -> Result<(), String> {
            self.calls.borrow_mut().push("check".to_string());
            self.look(image);
            self.check.clone()
        }

        async fn install(&self, image: &Path) -> String {
            self.calls.borrow_mut().push("install".to_string());
            self.look(image);
            sleep(self.install_time).await;
            "sysupgrade returned".to_string()
        }
    }

    #[test]
    fn memory_is_read_from_meminfo() {
        assert_eq!(memory_available(MEMINFO), Ok(17408 * 1024));
        assert!(memory_available("MemTotal: 1 kB\n").is_err());
        assert!(memory_available("MemAvailable: lots\n").is_err());
    }

    #[test]
    fn the_running_commit_is_the_first_line() {
        assert_eq!(running(&format!("{RUNNING}\n")), Ok(RUNNING));
        assert_eq!(running(&format!("{RUNNING}-dirty\nmore\n")), Ok(&*format!("{RUNNING}-dirty")));
        assert!(running("").is_err());
        assert!(running("\n").is_err());
    }

    #[tokio::test]
    async fn the_newest_build_is_saved_checked_and_installed() {
        let paths = paths("install");
        let fake = Fake::new();
        let result = run(&paths, true, &fake).await;
        assert_eq!(result, Err("sysupgrade returned".to_string()));
        assert_eq!(fake.calls(), ["latest", &format!("download {NEWEST}"), "check", "install"]);
        assert_eq!(*fake.seen.borrow(), [Some(b"image".to_vec()), Some(b"image".to_vec())]);
        // sysupgrade may have handed it over, to be written after this program is stopped.
        assert_eq!(std::fs::read(&paths.image).unwrap(), b"image", "the image was deleted");
        // The lock was released, and its file kept.
        assert!(paths.lock.exists());
        drop(lock::try_lock(&paths.lock).unwrap());
    }

    #[tokio::test]
    async fn nothing_is_downloaded_when_the_router_runs_the_newest_commit() {
        let paths = paths("current");
        let fake = Fake { latest: Ok(RUNNING.to_string()), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Ok(UpToDate(RUNNING.to_string())));
        assert_eq!(fake.calls(), ["latest"]);
        assert!(!paths.image.exists());
    }

    #[tokio::test]
    async fn a_build_with_uncommitted_changes_is_replaced() {
        let paths = paths("dirty");
        std::fs::write(&paths.build_info, format!("{NEWEST}-dirty\n")).unwrap();
        let fake = Fake::new();
        assert_eq!(run(&paths, true, &fake).await, Err("sysupgrade returned".to_string()));
        assert!(fake.calls().contains(&"install".to_string()), "{:?}", fake.calls());
    }

    #[tokio::test]
    async fn an_unsynchronized_clock_aborts_before_anything_else() {
        let paths = paths("unsynced");
        std::fs::write(&paths.image, "left behind").unwrap();
        let fake = Fake::new();
        assert_eq!(run(&paths, false, &fake).await, Err("the system clock is not synchronized".to_string()));
        assert!(fake.calls().is_empty());
        assert!(paths.image.exists(), "a step after the clock check ran");
    }

    #[tokio::test]
    async fn another_run_holding_the_lock_aborts_this_one() {
        let paths = paths("locked");
        std::fs::write(&paths.image, "the other run's").unwrap();
        let other = lock::try_lock(&paths.lock).unwrap();
        let fake = Fake::new();
        assert!(run(&paths, true, &fake).await.unwrap_err().contains("another run is in progress"));
        assert!(fake.calls().is_empty());
        assert_eq!(std::fs::read_to_string(&paths.image).unwrap(), "the other run's");
        drop(other);
    }

    #[tokio::test]
    async fn an_image_left_behind_is_deleted_first() {
        let paths = paths("leftover");
        std::fs::write(&paths.image, "left behind").unwrap();
        let fake = Fake { latest: Ok(RUNNING.to_string()), ..Fake::new() };
        assert!(run(&paths, true, &fake).await.is_ok());
        assert!(!paths.image.exists());
        // Also before the memory is measured: the leftover takes memory.
        std::fs::write(&paths.image, "left behind").unwrap();
        std::fs::write(&paths.meminfo, "MemAvailable: 1024 kB\n").unwrap();
        assert!(run(&paths, true, &Fake::new()).await.is_err());
        assert!(!paths.image.exists());
    }

    #[tokio::test]
    async fn too_little_memory_aborts_before_the_network() {
        let paths = paths("memory");
        std::fs::write(&paths.meminfo, "MemAvailable:       8191 kB\n").unwrap();
        let fake = Fake::new();
        let error = run(&paths, true, &fake).await.unwrap_err();
        assert_eq!(error, "only 8191 KiB of memory is available, 8192 KiB are needed");
        assert!(fake.calls().is_empty());
        std::fs::write(&paths.meminfo, "MemAvailable:       8192 kB\n").unwrap();
        let fake = Fake::new();
        let _ = run(&paths, true, &fake).await;
        assert_eq!(fake.calls().len(), 4);
    }

    #[tokio::test]
    async fn without_build_info_nothing_is_downloaded() {
        let paths = paths("no-build-info");
        std::fs::remove_file(&paths.build_info).unwrap();
        let fake = Fake::new();
        assert!(run(&paths, true, &fake).await.unwrap_err().starts_with("cannot read"));
        assert_eq!(fake.calls(), ["latest"]);
    }

    #[tokio::test]
    async fn a_failed_download_deletes_the_image() {
        let paths = paths("download");
        let fake = Fake { image: Err("HTTP 404".to_string()), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Err("HTTP 404".to_string()));
        assert!(!paths.image.exists());
        assert!(!fake.calls().contains(&"check".to_string()));
    }

    #[tokio::test]
    async fn an_image_larger_than_8_mib_is_refused() {
        let paths = paths("large");
        let fake = Fake { image: Ok(vec![0; MAX_IMAGE as usize + 1]), ..Fake::new() };
        assert!(run(&paths, true, &fake).await.unwrap_err().contains("larger than 8388608 bytes"));
        assert!(!paths.image.exists());
        let fake = Fake { image: Ok(vec![0; MAX_IMAGE as usize]), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Err("sysupgrade returned".to_string()));
    }

    #[tokio::test]
    async fn an_image_sysupgrade_refuses_is_deleted_and_not_installed() {
        let paths = paths("refused");
        let fake = Fake { check: Err("sysupgrade -T refused the image".to_string()), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Err("sysupgrade -T refused the image".to_string()));
        assert!(!fake.calls().contains(&"install".to_string()));
        assert!(!paths.image.exists());
    }

    #[tokio::test]
    async fn an_existing_file_where_the_image_goes_aborts_the_run() {
        let paths = paths("exists");
        /// Puts a symlink where the image goes when asked for the newest commit.
        struct Planting(Fake, PathBuf);
        impl Effects for Planting {
            async fn latest(&self) -> Result<String, String> {
                std::os::unix::fs::symlink("/nonexistent/target", &self.1).unwrap();
                self.0.latest().await
            }
            async fn download(&self, commit: &str, sink: &mut Sink) -> Result<(), String> {
                self.0.download(commit, sink).await
            }
            async fn check(&self, image: &Path) -> Result<(), String> {
                self.0.check(image).await
            }
            async fn install(&self, image: &Path) -> String {
                self.0.install(image).await
            }
        }
        let planting = Planting(Fake::new(), paths.image.clone());
        let error = run(&paths, true, &planting).await.unwrap_err();
        assert!(error.starts_with("cannot create"), "{error}");
        assert_eq!(planting.0.calls(), ["latest"]);
        assert!(paths.image.symlink_metadata().is_err(), "the file was not deleted");
    }

    #[tokio::test(start_paused = true)]
    async fn everything_before_sysupgrade_must_finish_within_10_minutes() {
        let paths = paths("slow-download");
        let fake = Fake { download_time: TIMEOUT + Duration::from_millis(1), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Err("took more than 10 minutes".to_string()));
        assert!(!paths.image.exists());
        assert!(!fake.calls().contains(&"check".to_string()));
        let fake = Fake { download_time: TIMEOUT - Duration::from_secs(1), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Err("sysupgrade returned".to_string()));
    }

    #[tokio::test(start_paused = true)]
    async fn sysupgrade_is_not_interrupted() {
        let paths = paths("slow-install");
        let fake = Fake {
            download_time: TIMEOUT - Duration::from_secs(1),
            install_time: Duration::from_secs(3600),
            ..Fake::new()
        };
        let started = tokio::time::Instant::now();
        assert_eq!(run(&paths, true, &fake).await, Err("sysupgrade returned".to_string()));
        assert!(started.elapsed() > TIMEOUT + Duration::from_secs(3000));
        assert!(paths.image.exists(), "the image was deleted");
    }

    #[tokio::test]
    async fn an_image_sysupgrade_returned_from_is_deleted_by_the_next_run() {
        let paths = paths("next-run");
        let _ = run(&paths, true, &Fake::new()).await;
        assert!(paths.image.exists());
        let fake = Fake { latest: Ok(RUNNING.to_string()), ..Fake::new() };
        assert_eq!(run(&paths, true, &fake).await, Ok(UpToDate(RUNNING.to_string())));
        assert!(!paths.image.exists());
    }
}
