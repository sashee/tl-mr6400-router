# Pure helpers for producing UCI configuration.
#
# A section is { type, name ? null, options ? { } }. Option values are
# strings, integers, booleans or lists of those; lists become `list` entries.
{ lib }:

let
  toValue = v:
    if builtins.isBool v then (if v then "1" else "0")
    else toString v;

  checkValue = v:
    let s = toValue v; in
    assert lib.assertMsg (!lib.hasInfix "'" s) "UCI value must not contain a single quote: ${s}";
    assert lib.assertMsg (!lib.hasInfix "\n" s) "UCI value must not contain a newline: ${s}";
    s;

  quote = v: "'${checkValue v}'";

  optionLines = key: value:
    if builtins.isList value
    then map (v: "\tlist ${key} ${quote v}") value
    else [ "\toption ${key} ${quote value}" ];

  renderSection = { type, name ? null, options ? { } }:
    lib.concatStringsSep "\n" (
      [ "config ${type}${lib.optionalString (name != null) " ${quote name}"}" ]
      ++ lib.concatLists (lib.mapAttrsToList optionLines options)
    );

  setOption = path: key: value:
    if builtins.isList value
    then [ "uci -q delete ${path}.${key} || true" ]
      ++ map (v: "uci add_list ${path}.${key}=${quote v}") value
    else [ "uci set ${path}.${key}=${quote value}" ];
  normalizeOptions = lib.mapAttrs (_: v:
    if builtins.isList v then map toValue v else toValue v);
in
{
  inherit quote normalizeOptions;

  # Sections with every value as a string, the way `uci export` shows them.
  # Used to hand expected configuration to the tests.
  normalizeSections = map (s: {
    inherit (s) type;
    name = s.name or null;
    options = normalizeOptions (s.options or { });
  });

  # [ section ] -> contents of an /etc/config file
  renderConfig = sections:
    lib.concatMapStringsSep "\n\n" renderSection sections + "\n";

  # Shell commands that (re)create a named section from scratch.
  # config: "network"; section: { type, name, options }
  replaceSection = config: { type, name, options ? { } }:
    let path = "${config}.${name}"; in
    [
      "uci -q delete ${path} || true"
      "uci set ${path}=${type}"
    ] ++ lib.concatLists (lib.mapAttrsToList (setOption path) options);

  # Shell commands that set options on an existing section.
  setOptions = path: options:
    lib.concatLists (lib.mapAttrsToList (setOption path) options);
}
