//! Which providers a time sync asks: two sets of a DoH server and an NTS server, with no
//! operator chosen more than once across all picks.

/// One DoH server and one NTS server, as indexes into the configured lists.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Set {
    pub doh: usize,
    pub nts: usize,
}

/// Whether no operator appears twice among the sets' servers. `doh` and `nts` are the
/// operators of the configured servers.
pub fn distinct(sets: &[Set], doh: &[&str], nts: &[&str]) -> bool {
    let operators: Vec<&str> = sets.iter().flat_map(|s| [doh[s.doh], nts[s.nts]]).collect();
    operators.iter().enumerate().all(|(i, operator)| !operators[..i].contains(operator))
}

/// Every pair of sets that `distinct` allows.
pub fn choices(doh: &[&str], nts: &[&str]) -> Vec<[Set; 2]> {
    let sets: Vec<Set> =
        (0..doh.len()).flat_map(|d| (0..nts.len()).map(move |n| Set { doh: d, nts: n })).collect();
    sets.iter()
        .flat_map(|first| sets.iter().map(move |second| [*first, *second]))
        .filter(|pair| distinct(pair, doh, nts))
        .collect()
}

/// One of `choices`, picked by `random`; `None` if the configuration allows none.
pub fn choose(doh: &[&str], nts: &[&str], random: u64) -> Option<[Set; 2]> {
    let all = choices(doh, nts);
    let count = all.len() as u64;
    (count > 0).then(|| all[(random % count) as usize])
}

#[cfg(test)]
mod tests {
    use super::*;

    const DOH: [&str; 4] = ["cloudflare", "quad9", "google", "dns4eu"];
    const NTS: [&str; 5] = ["cloudflare", "netnod", "ptb", "ptb", "timenl"];

    #[test]
    fn no_operator_is_chosen_twice() {
        let all = choices(&DOH, &NTS);
        assert!(!all.is_empty());
        for pair in &all {
            let operators = [DOH[pair[0].doh], NTS[pair[0].nts], DOH[pair[1].doh], NTS[pair[1].nts]];
            for (i, operator) in operators.iter().enumerate() {
                assert!(!operators[..i].contains(operator), "{operators:?}");
            }
        }
    }

    #[test]
    fn the_rule_spans_both_lists_and_both_sets() {
        let set = |doh, nts| Set { doh, nts };
        // cloudflare's DoH server with cloudflare's NTS server.
        assert!(!distinct(&[set(0, 0)], &DOH, &NTS));
        // cloudflare in one set, cloudflare in the other.
        assert!(!distinct(&[set(0, 1), set(1, 0)], &DOH, &NTS));
        // Two PTB servers, one in each set.
        assert!(!distinct(&[set(0, 2), set(1, 3)], &DOH, &NTS));
        // The same DoH server twice.
        assert!(!distinct(&[set(1, 1), set(1, 4)], &DOH, &NTS));
        assert!(distinct(&[set(0, 1), set(1, 2)], &DOH, &NTS));
    }

    #[test]
    fn every_server_can_be_chosen() {
        let all = choices(&DOH, &NTS);
        for doh in 0..DOH.len() {
            assert!(all.iter().any(|p| p.iter().any(|s| s.doh == doh)), "DoH {doh} is never chosen");
        }
        for nts in 0..NTS.len() {
            assert!(all.iter().any(|p| p.iter().any(|s| s.nts == nts)), "NTS {nts} is never chosen");
        }
    }

    #[test]
    fn choose_covers_the_choices() {
        let all = choices(&DOH, &NTS);
        for random in 0..all.len() as u64 * 2 {
            assert_eq!(choose(&DOH, &NTS, random), Some(all[(random % all.len() as u64) as usize]));
        }
        assert!(choose(&DOH, &NTS, u64::MAX).is_some());
    }

    #[test]
    fn a_configuration_without_two_independent_sets_chooses_nothing() {
        assert_eq!(choose(&["a", "b"], &["a", "b"], 0), None);
        assert_eq!(choose(&["a"], &["b", "c", "d"], 0), None);
        assert_eq!(choose(&[], &[], 0), None);
        assert!(choose(&["a", "b"], &["c", "d"], 0).is_some());
    }
}
