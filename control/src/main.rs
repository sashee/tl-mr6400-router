//! The router's control program (spec/control-script.md). It runs until it is stopped; procd
//! restarts it a minute after it exits.
//!
//! Its one service is the time sync: right after starting, then an hour after every
//! successful run and a minute after every failed one.

mod anchors;
mod clock;
mod config;
mod crypto;
mod decide;
mod der;
mod dns;
mod doh;
mod eyeballs;
mod ntp;
mod nts;
mod ntske;
mod pick;
mod random;
mod schedule;
mod timesync;
mod tls;
mod verify;

#[cfg(test)]
mod testing;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use decide::seconds;
use pick::Set;
use timesync::Context;
use verify::Verifier;

const USAGE: &str = "\
usage: router-control [--ca FILE] [--once [--dry-run] [--set DOH/NTS --set DOH/NTS]]

Synchronizes the clock with DoH and NTS servers: right away, then an hour after every
successful run and a minute after every failed one, until it is stopped.

  --ca FILE      also trust the CA certificates in FILE (PEM)
  --once         run the time sync once; the exit code tells whether it succeeded
  --dry-run      with --once: do not step the clock
  --set DOH/NTS  with --once: ask these servers (by host name) instead of a random choice;
                 exactly two sets
";

#[derive(Debug, Default, PartialEq)]
struct Options {
    ca: Option<PathBuf>,
    once: bool,
    dry_run: bool,
    sets: Vec<(String, String)>,
}

#[derive(Debug, PartialEq)]
enum Action {
    Help,
    Run(Options),
}

fn parse(args: impl IntoIterator<Item = String>) -> Result<Action, String> {
    let mut options = Options::default();
    let mut args = args.into_iter();
    while let Some(arg) = args.next() {
        let mut value = || args.next().ok_or_else(|| format!("{arg} needs a value"));
        match arg.as_str() {
            "--help" | "-h" => return Ok(Action::Help),
            "--ca" => options.ca = Some(PathBuf::from(value()?)),
            "--once" => options.once = true,
            "--dry-run" => options.dry_run = true,
            "--set" => {
                let set = value()?;
                let (doh, nts) = set
                    .split_once('/')
                    .filter(|(d, n)| !d.is_empty() && !n.is_empty())
                    .ok_or_else(|| format!("--set {set:?} is not DOH/NTS"))?;
                options.sets.push((doh.to_string(), nts.to_string()));
            }
            _ => return Err(format!("unknown argument {arg:?}")),
        }
    }
    if !options.once && (options.dry_run || !options.sets.is_empty()) {
        return Err("--dry-run and --set need --once".to_string());
    }
    if !matches!(options.sets.len(), 0 | 2) {
        return Err(format!("give two --set, not {}", options.sets.len()));
    }
    Ok(Action::Run(options))
}

/// The configured servers named by `--set`, if they make two independent sets.
fn chosen_sets(names: &[(String, String)]) -> Result<Option<[Set; 2]>, String> {
    let find = |doh: &str, nts: &str| -> Result<Set, String> {
        Ok(Set {
            doh: config::DOH_SERVERS
                .iter()
                .position(|s| s.host == doh)
                .ok_or(format!("{doh} is not a DoH server"))?,
            nts: config::NTS_SERVERS
                .iter()
                .position(|s| s.host == nts)
                .ok_or(format!("{nts} is not an NTS server"))?,
        })
    };
    let sets = names.iter().map(|(doh, nts)| find(doh, nts)).collect::<Result<Vec<_>, _>>()?;
    match sets.as_slice() {
        [] => Ok(None),
        [first, second] if pick::distinct(&sets, &config::doh_operators(), &config::nts_operators()) => {
            Ok(Some([*first, *second]))
        }
        _ => Err("the sets would ask an operator more than once".to_string()),
    }
}

/// One time sync: the providers, the measurement, the decision, the step.
async fn sync(context: &Context, sets: Option<[Set; 2]>, synced: bool, dry_run: bool) -> Result<(), String> {
    let sets = match sets {
        Some(sets) => sets,
        None => pick::choose(&config::doh_operators(), &config::nts_operators(), random::u64()?)
            .ok_or("the configuration has no two independent sets")?,
    };
    eprintln!(
        "time sync: asking {}; {}{}",
        context.describe(sets[0]),
        context.describe(sets[1]),
        if synced { " (the clock counts as synchronized)" } else { "" }
    );
    let step = timesync::run(sets, synced, |number, set| timesync::measure(context, number, set)).await?;
    if dry_run {
        eprintln!("time sync: would step the clock by {}", seconds(step));
    } else {
        clock::step(step)?;
        eprintln!("time sync: stepped the clock by {}", seconds(step));
    }
    Ok(())
}

fn start(options: Options) -> Result<ExitCode, String> {
    let sets = chosen_sets(&options.sets)?;
    let verifier = Verifier::new(anchors::roots(options.ca.as_deref())?, Arc::new(crypto::provider()))?;
    let context = Context {
        doh: config::DOH_SERVERS,
        nts: config::NTS_SERVERS,
        doh_tls: tls::client_config(verifier.clone(), doh::ALPN)?,
        nts_tls: tls::client_config(verifier.clone(), &[nts::ALPN])?,
        verifier,
        floor: config::FLOOR,
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|e| format!("cannot start the runtime: {e}"))?;
    let context = &context;
    if options.once {
        return Ok(match runtime.block_on(sync(context, sets, false, options.dry_run)) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                eprintln!("time sync failed: {e}");
                ExitCode::FAILURE
            }
        });
    }
    runtime.block_on(schedule::forever(move |synced| async move {
        sync(context, None, synced, false).await.map_err(|e| eprintln!("time sync failed: {e}")).is_ok()
    }))
}

fn main() -> ExitCode {
    match parse(std::env::args().skip(1)) {
        Ok(Action::Help) => {
            print!("{USAGE}");
            ExitCode::SUCCESS
        }
        Ok(Action::Run(options)) => start(options).unwrap_or_else(|e| {
            eprintln!("router-control: {e}");
            ExitCode::FAILURE
        }),
        Err(e) => {
            eprintln!("router-control: {e}\n\n{USAGE}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Result<Action, String> {
        parse(list.iter().map(|s| s.to_string()))
    }

    #[test]
    fn without_arguments_it_runs_forever_with_the_built_in_configuration() {
        assert_eq!(args(&[]), Ok(Action::Run(Options::default())));
        assert_eq!(args(&["--help"]), Ok(Action::Help));
    }

    #[test]
    fn options_are_parsed() {
        let parsed = args(&["--ca", "/tmp/ca.pem", "--once", "--dry-run", "--set", "a/b", "--set", "c/d"]);
        assert_eq!(
            parsed,
            Ok(Action::Run(Options {
                ca: Some(PathBuf::from("/tmp/ca.pem")),
                once: true,
                dry_run: true,
                sets: vec![("a".into(), "b".into()), ("c".into(), "d".into())],
            }))
        );
    }

    #[test]
    fn bad_arguments_are_refused() {
        for bad in [
            &["--set", "a/b", "--set", "c/d"][..],
            &["--dry-run"],
            &["--once", "--set", "a/b"],
            &["--once", "--set", "a/b", "--set", "c/d", "--set", "e/f"],
            &["--once", "--set", "ab", "--set", "c/d"],
            &["--once", "--set", "/b", "--set", "c/d"],
            &["--ca"],
            &["--nope"],
        ] {
            assert!(args(bad).is_err(), "{bad:?} was accepted");
        }
    }

    #[test]
    fn sets_are_named_by_host_and_must_be_independent() {
        let choice = pick::choices(&config::doh_operators(), &config::nts_operators())[0];
        let names = |sets: [Set; 2]| -> Vec<(String, String)> {
            sets.iter()
                .map(|s| {
                    (config::DOH_SERVERS[s.doh].host.to_string(), config::NTS_SERVERS[s.nts].host.to_string())
                })
                .collect()
        };
        assert_eq!(chosen_sets(&names(choice)), Ok(Some(choice)));
        assert_eq!(chosen_sets(&[]), Ok(None));
        let twice = [choice[0], choice[0]];
        assert!(chosen_sets(&names(twice)).unwrap_err().contains("more than once"));
        let mut unknown = names(choice);
        unknown[1].1 = "time.example".to_string();
        assert!(chosen_sets(&unknown).unwrap_err().contains("time.example is not an NTS server"));
    }
}
