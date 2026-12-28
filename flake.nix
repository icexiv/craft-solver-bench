{
  description = "FFXIV 2.0-7.55 crafting solver benchmark environment";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
    rust-overlay = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      nixpkgs,
      rust-overlay,
      flake-utils,
      ...
    }:
    # bench-runner process-tree RSS/CPU sampling reads Linux /proc directly.
    # Rust crates in this repo use edition 2024 (MSRV >= 1.85; upstream raphael-rs >= 1.92).
    flake-utils.lib.eachSystem
      [
        "x86_64-linux"
        "aarch64-linux"
      ]
      (
        system:
        let
          overlays = [ (import rust-overlay) ];
          pkgs = import nixpkgs { inherit system overlays; };
          rustToolchain = pkgs.rust-bin.stable.latest.default.override {
            extensions = [
              "rust-src"
              "rustfmt"
              "clippy"
            ];
          };
          basePackages = with pkgs; [
            rustToolchain
            pkg-config
            python3
            librsvg
            git
            curl
            jq
            time
          ];
        in
        {
          devShells = {
            default = pkgs.mkShell {
              packages = basePackages;
            };

            # Full solver build environment (adds .NET 10, Bun, and GCC for C#/TS/C++ adapters).
            full = pkgs.mkShell {
              packages =
                basePackages
                ++ (with pkgs; [
                  dotnet-sdk_10
                  bun
                  gcc
                ]);
            };
          };
        }
      );
}
