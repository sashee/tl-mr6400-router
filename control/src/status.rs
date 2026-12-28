//! The status LEDs (spec/control-script.md): signal1, signal2 and signal3 show the strength of
//! the LTE signal, read from the modem with uqmi, right after starting and then a minute after
//! every run.
//!
//! A run asks the modem whether it is registered with a network and, if it is, for the RSRP
//! (the received power of the cell's reference signal): below -110 dBm no LED is on, from -110
//! one, from -100 two, from -90 all three. A modem that is not registered, any error, and a run
//! that takes more than 30 seconds show the warning signal: signal1 blinks, the others are off.
//! A run that takes too long is stopped, and the uqmi it started is killed.
//!
//! uqmi's output is read without a JSON library. It is one flat object: a modem reporting
//! several radio types repeats keys such as `type`, and only LTE and 5G report `rsrp`. Its text
//! is not always UTF-8: the network's name comes as the modem sends it.

use std::future::Future;
use std::io::Read;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use tokio::time::{sleep, timeout};

/// A run starts this long after the previous one finished.
pub const PERIOD: Duration = Duration::from_secs(60);
/// A run that takes longer is stopped.
pub const TIMEOUT: Duration = Duration::from_secs(30);
/// Where the kernel shows the LEDs.
pub const LED_ROOT: &str = "/sys/class/leds";
/// signal1, signal2, signal3.
const LEDS: [&str; 3] = ["white:signal1", "white:signal2", "white:signal3"];
/// The warning signal's blink: on for this many milliseconds, then off for as long.
const BLINK_MS: &str = "500";
const UQMI: &str = "/sbin/uqmi";
/// uqmi's own limit for a call (milliseconds), its output on one line, and the modem.
const UQMI_OPTIONS: [&str; 5] = ["-t", "5000", "-s", "-d", "/dev/cdc-wdm0"];
/// How often a running uqmi is looked at.
const POLL: Duration = Duration::from_millis(10);

/// What the modem reported.
#[derive(Debug, Clone, PartialEq)]
pub enum Reading {
    /// Not registered with a network: uqmi's word for the state (`searching`, …).
    Unregistered(String),
    /// Registered; the RSRP in dBm.
    Rsrp(i64),
}

/// What the LEDs show.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Shown {
    Warning,
    /// This many LEDs, from signal1, are on.
    Bars(usize),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Led {
    Off,
    On,
    Blink,
}

/// How many LEDs show an RSRP (dBm).
pub fn bars(rsrp: i64) -> usize {
    match rsrp {
        ..-110 => 0,
        -110..-100 => 1,
        -100..-90 => 2,
        -90.. => 3,
    }
}

/// What the LEDs show after a run: the RSRP's bars, or the warning signal.
pub fn shown(reading: &Result<Reading, String>) -> Shown {
    match reading {
        Ok(Reading::Rsrp(rsrp)) => Shown::Bars(bars(*rsrp)),
        Ok(Reading::Unregistered(_)) | Err(_) => Shown::Warning,
    }
}

/// signal1, signal2, signal3.
fn leds(shown: Shown) -> [Led; 3] {
    match shown {
        Shown::Warning => [Led::Blink, Led::Off, Led::Off],
        Shown::Bars(on) => std::array::from_fn(|i| if i < on { Led::On } else { Led::Off }),
    }
}

/// What a run read from the modem. `uqmi` runs uqmi with one command and returns its output.
pub async fn read<U, Fut>(uqmi: U) -> Result<Reading, String>
where
    U: Fn(&'static str) -> Fut,
    Fut: Future<Output = Result<Vec<u8>, String>>,
{
    let serving = uqmi("--get-serving-system").await?;
    let registration = string(field(&serving, "registration")?)?;
    if registration != "registered" {
        return Ok(Reading::Unregistered(registration));
    }
    let signal = uqmi("--get-signal-info").await?;
    Ok(Reading::Rsrp(number(field(&signal, "rsrp")?)?))
}

/// The uqmi call of `command`.
pub fn uqmi_command(command: &str) -> Command {
    let mut uqmi = Command::new(UQMI);
    uqmi.args(UQMI_OPTIONS).arg(command);
    uqmi
}

/// Runs uqmi with `command`; its output, if it succeeds.
pub async fn uqmi(command: &'static str) -> Result<Vec<u8>, String> {
    output(&mut uqmi_command(command)).await.map_err(|e| format!("uqmi {command}: {e}"))
}

/// A child process, killed (and reaped) if dropped before it exited: when the run that
/// started it is stopped.
struct Running(Child);

impl Drop for Running {
    fn drop(&mut self) {
        if matches!(self.0.try_wait(), Ok(None)) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

/// Runs `command` to the end; its standard output, if it exits successfully. The output is
/// read once the process exited, so it must fit into the pipes (uqmi writes a few hundred
/// bytes); a process that filled them would wait until the run is stopped.
async fn output(command: &mut Command) -> Result<Vec<u8>, String> {
    let mut child = Running(
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("cannot start it: {e}"))?,
    );
    let status = loop {
        match child.0.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => sleep(POLL).await,
            Err(e) => return Err(format!("cannot wait for it: {e}")),
        }
    };
    let stdout = drain(child.0.stdout.take());
    if status.success() {
        return Ok(stdout);
    }
    let said = [stdout, drain(child.0.stderr.take())].concat();
    Err(format!("{status}: {}", String::from_utf8_lossy(&said).trim()))
}

/// What is left in a pipe.
fn drain(pipe: Option<impl Read>) -> Vec<u8> {
    let mut bytes = Vec::new();
    if let Some(mut pipe) = pipe {
        let _ = pipe.read_to_end(&mut bytes);
    }
    bytes
}

/// The raw value of `key` in the JSON object `json`, where it first appears at the object's
/// top level.
fn field<'a>(json: &'a [u8], key: &str) -> Result<&'a [u8], String> {
    let quoted = format!("\"{key}\"");
    let malformed = || format!("unexpected output: {}", String::from_utf8_lossy(json).trim());
    let mut rest = skip_space(json).strip_prefix(b"{").ok_or_else(malformed)?;
    loop {
        rest = skip_space(rest);
        if rest.starts_with(b"}") {
            return Err(format!("no {key} in {}", String::from_utf8_lossy(json).trim()));
        }
        let (name, after) =
            split_value(rest).filter(|(name, _)| name.starts_with(b"\"")).ok_or_else(malformed)?;
        let after = skip_space(after).strip_prefix(b":").ok_or_else(malformed)?;
        let (value, after) = split_value(skip_space(after)).ok_or_else(malformed)?;
        if name == quoted.as_bytes() {
            return Ok(value);
        }
        rest = match skip_space(after) {
            [b',', tail @ ..] => tail,
            end @ [b'}', ..] => end,
            _ => return Err(malformed()),
        };
    }
}

fn skip_space(text: &[u8]) -> &[u8] {
    text.trim_ascii_start()
}

/// The JSON value at the start of `text`, and what follows it.
fn split_value(text: &[u8]) -> Option<(&[u8], &[u8])> {
    value_end(text).map(|end| text.split_at(end))
}

/// Where the JSON value at the start of `text` ends: a string, an object or an array with
/// everything in it, or a number, `true`, `false` or `null`.
fn value_end(text: &[u8]) -> Option<usize> {
    let (mut depth, mut in_string, mut escaped) = (0usize, false, false);
    for (i, &byte) in text.iter().enumerate() {
        if in_string {
            match byte {
                _ if escaped => escaped = false,
                b'\\' => escaped = true,
                b'"' => {
                    in_string = false;
                    if depth == 0 {
                        return Some(i + 1);
                    }
                }
                _ => {}
            }
            continue;
        }
        match byte {
            b'"' => in_string = true,
            b'{' | b'[' => depth += 1,
            b'}' | b']' if depth > 0 => {
                depth -= 1;
                if depth == 0 {
                    return Some(i + 1);
                }
            }
            b',' | b'}' | b']' if depth == 0 => return (i > 0).then_some(i),
            _ if byte.is_ascii_whitespace() && depth == 0 => return (i > 0).then_some(i),
            _ => {}
        }
    }
    (depth == 0 && !in_string && !text.is_empty()).then_some(text.len())
}

/// A JSON string value without its quotes (uqmi's words need no unescaping).
fn string(value: &[u8]) -> Result<String, String> {
    value
        .strip_prefix(b"\"")
        .and_then(|v| v.strip_suffix(b"\""))
        .map(|v| String::from_utf8_lossy(v).into_owned())
        .ok_or_else(|| format!("{} is not a string", String::from_utf8_lossy(value)))
}

/// A whole number.
fn number(value: &[u8]) -> Result<i64, String> {
    std::str::from_utf8(value)
        .ok()
        .and_then(|v| v.parse().ok())
        .ok_or_else(|| format!("{} is not a whole number", String::from_utf8_lossy(value)))
}

/// Shows `shown` on the signal LEDs, found under `root` (`LED_ROOT`).
pub fn show(root: &Path, shown: Shown) -> Result<(), String> {
    LEDS.iter().zip(leds(shown)).try_for_each(|(name, led)| set(&root.join(name), led))
}

/// Sets one LED (its directory under `LED_ROOT`). The trigger is written only to change it:
/// choosing the timer again would restart the blink.
fn set(led: &Path, state: Led) -> Result<(), String> {
    let write = |file: &str, value: &str| {
        let path = led.join(file);
        std::fs::write(&path, value).map_err(|e| format!("cannot write {}: {e}", path.display()))
    };
    let path = led.join("trigger");
    let triggers =
        std::fs::read_to_string(&path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let wanted = if state == Led::Blink { "timer" } else { "none" };
    if active_trigger(&triggers) != wanted {
        write("trigger", wanted)?;
        if state == Led::Blink {
            write("delay_on", BLINK_MS)?;
            write("delay_off", BLINK_MS)?;
        }
    }
    match state {
        Led::Blink => Ok(()),
        Led::On => write("brightness", "1"),
        Led::Off => write("brightness", "0"),
    }
}

/// The chosen trigger in the contents of an LED's `trigger` file, which lists every trigger
/// with the chosen one in brackets.
fn active_trigger(triggers: &str) -> &str {
    triggers
        .split_whitespace()
        .find_map(|t| t.strip_prefix('[')?.strip_suffix(']'))
        .unwrap_or_else(|| triggers.trim())
}

/// The log line for a run: what it read, what the LEDs show, and why they may not.
fn describe(reading: &Result<Reading, String>, shown: Shown, applied: &Result<(), String>) -> String {
    let what = match (reading, shown) {
        (Ok(Reading::Rsrp(rsrp)), Shown::Bars(on)) => format!("{on} of 3 (RSRP {rsrp} dBm)"),
        (Ok(Reading::Unregistered(state)), _) => format!("warning (the modem is not registered: {state})"),
        (Err(e), _) => format!("warning ({e})"),
        (Ok(Reading::Rsrp(rsrp)), Shown::Warning) => format!("warning (RSRP {rsrp} dBm)"),
    };
    match applied {
        Ok(()) => format!("signal LEDs: {what}"),
        Err(e) => format!("signal LEDs: {what}, not shown: {e}"),
    }
}

/// Runs `run` right away and then forever, each run `PERIOD` after the previous one finished,
/// and shows its result with `show`. A run is stopped after `TIMEOUT` (which drops it). What a
/// run shows is logged with `log` when it differs from the previous run's, so that the log
/// does not fill up with a line a minute.
pub async fn forever<R, Fut, S, L>(mut run: R, show: S, mut log: L) -> !
where
    R: FnMut() -> Fut,
    Fut: Future<Output = Result<Reading, String>>,
    S: Fn(Shown) -> Result<(), String>,
    L: FnMut(String),
{
    let mut previous = None;
    loop {
        let reading = timeout(TIMEOUT, run())
            .await
            .unwrap_or_else(|_| Err(format!("the run took more than {} s", TIMEOUT.as_secs())));
        let shown = shown(&reading);
        let applied = show(shown);
        let outcome = (shown, applied.clone().err());
        if previous.as_ref() != Some(&outcome) {
            log(describe(&reading, shown, &applied));
        }
        previous = Some(outcome);
        sleep(PERIOD).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use std::path::PathBuf;
    use std::rc::Rc;
    use tokio::time::Instant;

    /// What the real modem's uqmi printed (its network name is not UTF-8).
    const SERVING: &[u8] =
        b"{\"registration\":\"registered\",\"radio_interface\":[\"lte\"],\"plmn_mcc\":216,\
\"plmn_mnc\":1,\"plmn_description\":\"\xd9\x32\x9d\x5e\x66\x83\x90\x55\",\"roaming\":false}\n";
    const SIGNAL: &[u8] =
        b"{\"type\":\"lte\",\"rssi\":-70,\"rsrq\":-20,\"rsrp\":-109,\"snr\":-2.4000000000000004}\n";

    #[test]
    fn the_rsrp_is_shown_in_10_db_steps() {
        let cases = [(-140, 0), (-111, 0), (-110, 1), (-101, 1), (-100, 2), (-91, 2), (-90, 3), (-44, 3)];
        for (rsrp, on) in cases {
            assert_eq!(bars(rsrp), on, "RSRP {rsrp}");
        }
    }

    #[test]
    fn the_leds_show_the_bars_from_signal1_or_the_warning() {
        use Led::*;
        assert_eq!(leds(Shown::Bars(0)), [Off, Off, Off]);
        assert_eq!(leds(Shown::Bars(1)), [On, Off, Off]);
        assert_eq!(leds(Shown::Bars(3)), [On, On, On]);
        assert_eq!(leds(Shown::Warning), [Blink, Off, Off]);
        assert_eq!(shown(&Ok(Reading::Rsrp(-95))), Shown::Bars(2));
        assert_eq!(shown(&Ok(Reading::Unregistered("searching".into()))), Shown::Warning);
        assert_eq!(shown(&Err("no modem".into())), Shown::Warning);
    }

    #[test]
    fn fields_are_found_at_the_top_level_of_the_object() {
        assert_eq!(field(SERVING, "registration"), Ok(&b"\"registered\""[..]));
        assert_eq!(field(SERVING, "roaming"), Ok(&b"false"[..]));
        assert_eq!(field(SIGNAL, "rsrp"), Ok(&b"-109"[..]));
        assert_eq!(field(SIGNAL, "snr"), Ok(&b"-2.4000000000000004"[..]));
        // Several radio types repeat keys; only LTE has an RSRP.
        let both =
            br#"{"type":"wcdma","rssi":-80,"ecio":-10,"type":"lte","rssi":-70,"rsrq":-20,"rsrp":-109}"#;
        assert_eq!(field(both, "type"), Ok(&b"\"wcdma\""[..]));
        assert_eq!(field(both, "rsrp"), Ok(&b"-109"[..]));
        // Nested values and strings with JSON's own characters in them are skipped.
        let tricky = br#" { "a" : {"rsrp": 1, "b": [2, {"c": "}"}]}, "s": "x\"},{[", "rsrp" : -95 } "#;
        assert_eq!(field(tricky, "rsrp"), Ok(&b"-95"[..]));
    }

    #[test]
    fn missing_fields_and_other_output_are_errors() {
        let wcdma = br#"{"type":"wcdma","rssi":-80,"ecio":-10}"#;
        assert!(field(wcdma, "rsrp").unwrap_err().starts_with("no rsrp in"));
        assert!(field(br#"{"a":{"rsrp":-90}}"#, "rsrp").unwrap_err().starts_with("no rsrp"));
        // uqmi's errors are JSON strings.
        for bad in [&b"\"Invalid QMI command\"\n"[..], b"", b"{", b"{\"rsrp\"", b"{\"rsrp\":}", b"{rsrp:1}"] {
            assert!(field(bad, "rsrp").is_err(), "{:?} was read", String::from_utf8_lossy(bad));
        }
        assert!(field(b"{\"rsrp\":-90 \"x\":1}", "x").unwrap_err().starts_with("unexpected output"));
        assert_eq!(number(b"-109"), Ok(-109));
        assert!(number(b"-106.8").is_err());
        assert!(number(b"\"-90\"").is_err());
        assert_eq!(string(b"\"searching\""), Ok("searching".into()));
        assert!(string(b"1").is_err());
    }

    /// `read` with uqmi answering from `answers` (command, output); returns the reading and
    /// the commands asked.
    async fn reading(
        answers: &[(&'static str, Result<&'static [u8], &'static str>)],
    ) -> (Result<Reading, String>, Vec<&'static str>) {
        let asked = RefCell::new(Vec::new());
        let uqmi = |command: &'static str| {
            asked.borrow_mut().push(command);
            let answer = answers.iter().find(|(c, _)| *c == command).map(|(_, a)| *a);
            async move {
                match answer {
                    Some(Ok(output)) => Ok(output.to_vec()),
                    Some(Err(e)) => Err(e.to_string()),
                    None => panic!("asked {command}"),
                }
            }
        };
        let result = read(uqmi).await;
        (result, asked.into_inner())
    }

    #[tokio::test]
    async fn a_registered_modem_is_asked_for_the_rsrp() {
        let (result, asked) =
            reading(&[("--get-serving-system", Ok(SERVING)), ("--get-signal-info", Ok(SIGNAL))]).await;
        assert_eq!(result, Ok(Reading::Rsrp(-109)));
        assert_eq!(asked, ["--get-serving-system", "--get-signal-info"]);
    }

    #[tokio::test]
    async fn a_modem_that_is_not_registered_is_not_asked_further() {
        let searching = b"{\"registration\":\"searching\",\"radio_interface\":[],\"roaming\":false}\n";
        let (result, asked) = reading(&[("--get-serving-system", Ok(searching))]).await;
        assert_eq!(result, Ok(Reading::Unregistered("searching".into())));
        assert_eq!(asked, ["--get-serving-system"]);
    }

    #[tokio::test]
    async fn every_failure_is_an_error() {
        let failed = Err("uqmi --get-serving-system: exit status: 255: \"Failed to connect to service\"");
        assert!(reading(&[("--get-serving-system", failed)]).await.0.is_err());
        assert!(
            reading(&[("--get-serving-system", Ok(b"{}"))]).await.0.unwrap_err().contains("no registration")
        );
        let wcdma = br#"{"type":"wcdma","rssi":-80,"ecio":-10}"#;
        let (result, _) =
            reading(&[("--get-serving-system", Ok(SERVING)), ("--get-signal-info", Ok(wcdma))]).await;
        assert!(result.unwrap_err().contains("no rsrp"));
        let failed = Err("uqmi --get-signal-info: exit status: 255: Request timed out");
        let (result, _) =
            reading(&[("--get-serving-system", Ok(SERVING)), ("--get-signal-info", failed)]).await;
        assert!(result.unwrap_err().contains("Request timed out"));
    }

    #[test]
    fn uqmi_is_called_with_its_limit_on_the_modem() {
        let command = uqmi_command("--get-signal-info");
        assert_eq!(command.get_program(), "/sbin/uqmi");
        let args: Vec<_> = command.get_args().collect();
        assert_eq!(args, ["-t", "5000", "-s", "-d", "/dev/cdc-wdm0", "--get-signal-info"]);
    }

    fn directory(name: &str) -> PathBuf {
        let directory = std::env::temp_dir().join(format!("status-test-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).unwrap();
        directory
    }

    fn sh(script: &str) -> Command {
        let mut command = Command::new("/bin/sh");
        command.args(["-c", script]);
        command
    }

    #[tokio::test]
    async fn the_output_of_a_successful_process_is_returned() {
        assert_eq!(output(&mut sh("echo '{\"a\":1}'; echo noise >&2")).await, Ok(b"{\"a\":1}\n".to_vec()));
    }

    #[tokio::test]
    async fn a_failed_process_is_an_error_with_what_it_said() {
        let error =
            output(&mut sh("echo '\"Invalid QMI command\"'; echo oops >&2; exit 255")).await.unwrap_err();
        assert!(
            error.contains("255") && error.contains("Invalid QMI command") && error.contains("oops"),
            "{error}"
        );
        assert!(
            output(&mut Command::new("/nonexistent/uqmi")).await.unwrap_err().starts_with("cannot start it")
        );
    }

    #[tokio::test]
    async fn a_stopped_run_kills_its_process() {
        let pid_file = directory("kill").join("pid");
        let mut command = sh(&format!("echo $$ > {}; exec sleep 30", pid_file.display()));
        let started = Instant::now();
        assert!(timeout(Duration::from_secs(2), output(&mut command)).await.is_err());
        assert!(started.elapsed() < Duration::from_secs(10), "the process was waited for");
        let pid = std::fs::read_to_string(&pid_file).unwrap();
        // Killed and reaped: no zombie is left either.
        assert!(!Path::new(&format!("/proc/{}", pid.trim())).exists(), "process {pid} still exists");
    }

    /// Fake LEDs under a new directory: every file `set` touches, with every LED on `trigger`.
    fn fake_leds(name: &str, trigger: &str) -> PathBuf {
        let root = directory(name);
        for led in LEDS {
            std::fs::create_dir(root.join(led)).unwrap();
            for (file, value) in
                [("trigger", trigger), ("brightness", "0"), ("delay_on", ""), ("delay_off", "")]
            {
                std::fs::write(root.join(led).join(file), value).unwrap();
            }
        }
        root
    }

    /// (trigger, brightness, delay_on) of every signal LED.
    fn state(root: &Path) -> Vec<(String, String, String)> {
        let read = |led: &str, file: &str| std::fs::read_to_string(root.join(led).join(file)).unwrap();
        LEDS.iter()
            .map(|led| (read(led, "trigger"), read(led, "brightness"), read(led, "delay_on")))
            .collect()
    }

    fn led(trigger: &str, brightness: &str, delay_on: &str) -> (String, String, String) {
        (trigger.into(), brightness.into(), delay_on.into())
    }

    #[test]
    fn bars_turn_the_leds_on_and_off_without_a_trigger() {
        let root = fake_leds("bars", "none [phy0tpt] timer");
        show(&root, Shown::Bars(2)).unwrap();
        assert_eq!(state(&root), [led("none", "1", ""), led("none", "1", ""), led("none", "0", "")]);
        show(&root, Shown::Bars(0)).unwrap();
        assert_eq!(state(&root), [led("none", "0", ""), led("none", "0", ""), led("none", "0", "")]);
    }

    #[test]
    fn the_warning_blinks_signal1_and_its_blink_is_not_restarted() {
        let root = fake_leds("warning", "[none] timer");
        show(&root, Shown::Warning).unwrap();
        let untouched = led("[none] timer", "0", "");
        assert_eq!(state(&root), [led("timer", "0", "500"), untouched.clone(), untouched]);
        assert_eq!(std::fs::read_to_string(root.join(LEDS[0]).join("delay_off")).unwrap(), "500");
        // As the kernel shows it: the timer chosen, its delays kept.
        std::fs::write(root.join(LEDS[0]).join("trigger"), "none [timer] heartbeat").unwrap();
        std::fs::write(root.join(LEDS[0]).join("delay_on"), "kept").unwrap();
        show(&root, Shown::Warning).unwrap();
        assert_eq!(state(&root)[0], led("none [timer] heartbeat", "0", "kept"));
        show(&root, Shown::Bars(1)).unwrap();
        assert_eq!(state(&root)[0], led("none", "1", "kept"));
    }

    #[test]
    fn missing_leds_are_an_error() {
        let error = show(&directory("missing"), Shown::Bars(1)).unwrap_err();
        assert!(error.starts_with("cannot read") && error.contains("white:signal1/trigger"), "{error}");
    }

    #[test]
    fn the_chosen_trigger_is_the_one_in_brackets() {
        assert_eq!(active_trigger("none timer [phy0tpt] netdev\n"), "phy0tpt");
        assert_eq!(active_trigger("[none] timer"), "none");
        assert_eq!(active_trigger("timer\n"), "timer");
    }

    /// Runs `forever` for `seconds` of virtual time with runs that take as long as and read
    /// what `runs` says (by run number, the last one repeating); returns (second, shown) of
    /// every time the LEDs were set, and the log.
    async fn timeline(
        seconds: u64,
        runs: Vec<(u64, Result<Reading, String>)>,
        show_fails: bool,
    ) -> (Vec<(u64, Shown)>, Vec<String>) {
        let start = Instant::now();
        let runs = Rc::new(runs);
        let number = Rc::new(RefCell::new(0));
        let run = || {
            let (runs, number) = (runs.clone(), number.clone());
            async move {
                let n = number.replace_with(|n| *n + 1).min(runs.len() - 1);
                let (took, reading) = &runs[n];
                sleep(Duration::from_secs(*took)).await;
                reading.clone()
            }
        };
        let shows = RefCell::new(Vec::new());
        let show = |shown| {
            shows.borrow_mut().push((start.elapsed().as_secs(), shown));
            if show_fails { Err("no LEDs".to_string()) } else { Ok(()) }
        };
        let log = RefCell::new(Vec::new());
        let _ = timeout(Duration::from_secs(seconds), forever(run, show, |line| log.borrow_mut().push(line)))
            .await;
        (shows.into_inner(), log.into_inner())
    }

    #[tokio::test(start_paused = true)]
    async fn runs_at_start_then_a_minute_after_each_finished_run() {
        let (shows, _) = timeline(210, vec![(5, Ok(Reading::Rsrp(-95)))], false).await;
        assert_eq!(
            shows,
            [(5, Shown::Bars(2)), (70, Shown::Bars(2)), (135, Shown::Bars(2)), (200, Shown::Bars(2))]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn a_run_over_30_seconds_shows_the_warning() {
        let runs = vec![(31, Ok(Reading::Rsrp(-95))), (1, Ok(Reading::Rsrp(-95)))];
        let (shows, log) = timeline(100, runs, false).await;
        assert_eq!(shows, [(30, Shown::Warning), (91, Shown::Bars(2))]);
        assert_eq!(
            log,
            ["signal LEDs: warning (the run took more than 30 s)", "signal LEDs: 2 of 3 (RSRP -95 dBm)"]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn only_changes_are_logged() {
        let runs = vec![
            (0, Ok(Reading::Rsrp(-105))),
            (0, Ok(Reading::Rsrp(-101))),
            (0, Ok(Reading::Rsrp(-99))),
            (0, Ok(Reading::Unregistered("searching".into()))),
            (0, Err("uqmi --get-serving-system: exit status: 255: Request timed out".into())),
        ];
        let (shows, log) = timeline(270, runs, false).await;
        assert_eq!(shows.len(), 5);
        assert_eq!(
            log,
            [
                "signal LEDs: 1 of 3 (RSRP -105 dBm)",
                "signal LEDs: 2 of 3 (RSRP -99 dBm)",
                "signal LEDs: warning (the modem is not registered: searching)",
            ]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn leds_that_cannot_be_set_are_logged_once() {
        let (shows, log) = timeline(130, vec![(0, Ok(Reading::Rsrp(-80)))], true).await;
        assert_eq!(shows.len(), 3);
        assert_eq!(log, ["signal LEDs: 3 of 3 (RSRP -80 dBm), not shown: no LEDs"]);
    }
}
