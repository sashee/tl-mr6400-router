# mcp-register (github.com/sashee/dotfiles) for the router, and the
# laptop-side programs the VM test drives it with, all from the flake input
# `dotfiles`.
#
# The router's build (cross-compiled, optimized for size) is nix/rust-router.nix.
{ pkgs, lib, dotfiles, rustRouter }:

let
  hostTools = "${dotfiles}/nix-utils/host-tools-mcp";
  crate = "${hostTools}/crate/mcp-register";

  binary = rustRouter.build {
    pname = "mcp-register";
    version = dotfiles.shortRev or "dirty";
    src = crate;
    bin = "mcp-register";
  };
in
{
  inherit binary;

  # The laptop side, from the same dotfiles commit as the router's binary,
  # for the VM test: the MCP server and broker (host-tools-mcp, whose own
  # tests run in the dotfiles repository) and ssh-mcp, built the way
  # nix-utils/host-tools-mcp/default.nix builds it.
  laptop = {
    hostToolsMcp = (import hostTools { inherit pkgs; }).hostToolsMcp.overrideAttrs { doCheck = false; };
    sshMcp = pkgs.writeShellScriptBin "ssh-mcp" ''
      setup_script=${hostTools}/ssh-mcp-setup.sh
      ${builtins.readFile "${hostTools}/ssh-mcp.sh"}
    '';
  };
}
