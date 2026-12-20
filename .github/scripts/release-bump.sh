#!/usr/bin/env bash
# Point a flake.nix input that tracks a release branch at the latest release,
# if it tracks an older one.
#
#   release-bump.sh nixpkgs|openwrt [flake.nix]
#
# Prints "<release before> <release after>" (e.g. "26.05 26.11"); the two are
# equal when there was nothing to bump. Only the input URL is edited; locking it
# is left to `nix flake update`.
#
# A release counts once its tag exists: both projects create the branch weeks
# before (NixOS for the beta, OpenWrt for the release candidates). The branch
# must exist too, as that is what the input points at.
#
#   nixpkgs  branch nixos-YY.MM    tag YY.MM      (YY.05 and YY.11 only)
#   openwrt  branch openwrt-YY.MM  tag vYY.MM.0   (spec/requirements.md)
set -euo pipefail

source=${1:?usage: release-bump.sh nixpkgs|openwrt [flake.nix]}
flake=${2:-flake.nix}

# Per source: the GitHub repository, the branch name before the release, the
# tag name before and after it (regexes), and the release itself (a regex).
case $source in
  nixpkgs)
    repo=NixOS/nixpkgs branch=nixos- tag_before='' tag_after=''
    release='[0-9]{2}\.(05|11)'
    ;;
  openwrt)
    repo=openwrt/openwrt branch=openwrt- tag_before='v' tag_after='\.0'
    release='[0-9]{2}\.[0-9]{2}'
    ;;
  *)
    echo "unknown source $source: expected nixpkgs or openwrt" >&2
    exit 1
    ;;
esac
input="github:${repo}/${branch}"

# `|| true`: no match is reported below, with a message, rather than by grep's status.
current=$({ grep -oE "${input}${release}" "$flake" || true; } | sed "s|${input}||" | sort -u)
if [ -z "$current" ] || [ "$(wc -l <<<"$current")" -ne 1 ]; then
  echo "expected exactly one ${input}YY.MM input in $flake, found: ${current:-none}" >&2
  exit 1
fi

# Assigned rather than piped from process substitutions, so a failed ls-remote
# fails the script instead of reading as "no releases".
tags=$(git ls-remote --tags --refs "https://github.com/${repo}" "refs/tags/${tag_before}[0-9][0-9].*")
branches=$(git ls-remote --heads "https://github.com/${repo}" "refs/heads/${branch}[0-9][0-9].*")
# `#`, not `|`, delimits the s command that holds $release: it can contain `|`.
tagged=$({ grep -oE "refs/tags/${tag_before}${release}${tag_after}\$" <<<"$tags" || true; } \
  | sed -E "s#refs/tags/${tag_before}(${release})${tag_after}\$#\1#" | sort)
branched=$({ grep -oE "refs/heads/${branch}${release}\$" <<<"$branches" || true; } \
  | sed "s|refs/heads/${branch}||" | sort)
latest=$(comm -12 <(echo "$tagged") <(echo "$branched") | sort -V | tail -n 1)
if [ -z "$latest" ]; then
  echo "found no released $source with a ${branch}YY.MM branch" >&2
  exit 1
fi

newest=$(printf '%s\n%s\n' "$current" "$latest" | sort -V | tail -n 1)
if [ "$newest" != "$current" ]; then
  sed -i "s|${input}${current}\"|${input}${latest}\"|" "$flake"
  grep -qF "\"${input}${latest}\"" "$flake" || { echo "failed to rewrite the input in $flake" >&2; exit 1; }
fi
echo "$current $newest"
