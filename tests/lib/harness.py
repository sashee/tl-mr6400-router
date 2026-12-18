"""Small helpers shared by the test programs: a test runner and parsers."""

import shlex
import sys
import time
import traceback


def run_tests(tests):
    """Run test functions in order, report every failure, exit non-zero on any."""
    failures = []
    for test in tests:
        name = test.__name__
        print(f"=== RUN  {name}", flush=True)
        started = time.monotonic()
        try:
            test()
        except Exception:  # noqa: BLE001 - report every kind of failure
            traceback.print_exc()
            failures.append(name)
            status = "FAIL"
        else:
            status = "PASS"
        print(f"--- {status} {name} ({time.monotonic() - started:.1f}s)", flush=True)
    print(f"{len(tests) - len(failures)}/{len(tests)} passed", flush=True)
    if failures:
        print("failed: " + ", ".join(failures), flush=True)
        sys.exit(1)


def parse_uci_export(text):
    """Parse `uci export` output into [{type, name, options}].

    Anonymous sections have name None. List options become lists.
    """
    sections = []
    for line in text.splitlines():
        tokens = shlex.split(line)
        if not tokens or tokens[0] == "package":
            continue
        kind = tokens[0]
        if kind == "config":
            sections.append({
                "type": tokens[1],
                "name": tokens[2] if len(tokens) > 2 else None,
                "options": {},
            })
        elif kind == "option":
            sections[-1]["options"][tokens[1]] = tokens[2]
        elif kind == "list":
            sections[-1]["options"].setdefault(tokens[1], []).append(tokens[2])
        else:
            raise ValueError(f"unexpected line in uci export: {line!r}")
    return sections


def sections_of_type(sections, section_type):
    return [s for s in sections if s["type"] == section_type]


def named_section(sections, name):
    matches = [s for s in sections if s["name"] == name]
    assert len(matches) == 1, f"expected exactly one section named {name!r}, got {matches}"
    return matches[0]


def parse_manifest(text):
    """OpenWrt image manifest ("name - version" lines) -> {name: version}."""
    return dict(line.split(" - ", 1) for line in text.splitlines() if " - " in line)


def assert_equal(actual, expected, what):
    assert actual == expected, f"{what}: expected {expected!r}, got {actual!r}"


def assert_options(section, expected, what):
    """Every expected option is set to exactly the expected value."""
    for key, value in expected.items():
        assert_equal(section["options"].get(key), value, f"{what} option {key}")
