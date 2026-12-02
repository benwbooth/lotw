{
  description = "Legacy of the Wizard — native Rust playable port";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = inputs@{ self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f:
        nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      # SDL3 from git main: nixpkgs' release predates the new Steam Controller
      # (2026, VID:PID 28DE:1302 "Triton") support merged 2026-05-14. Build from
      # source so the HIDAPI driver decodes the controller (works without Steam).
      sdl3gitFor = pkgs: pkgs.sdl3.overrideAttrs (old: {
        version = "git-20260531";
        src = pkgs.fetchFromGitHub {
          owner = "libsdl-org";
          repo = "SDL";
          rev = "96c03dc66e89765d5f81123c2056706dd6f28ea7";
          hash = "sha256-Fv22zkiAgI75TTiEfwTTUNg/jEtN+SxTvI3wr2kGAqM=";
        };
        patches = [ ];   # nixpkgs' release patches don't apply to git main
        # nixpkgs' test tweaks don't match git main either (and its tests
        # aren't needed here).
        postPatch = "";
        doCheck = false;
      });
      # nixpkgs splits Qt across outputs (qmltyperegistrar/qmlcachegen live in
      # qtdeclarative, not qtbase), but cxx-qt's qt-build-utils only looks in the
      # libexec qmake reports (qtbase). Merge the host tools and wrap qmake to
      # report the merged dir for *_LIBEXECS queries.
      qtMergedLibexecFor = pkgs: pkgs.runCommand "qt-merged-libexec" { } ''
        mkdir -p $out
        for d in ${pkgs.qt6.qtbase}/libexec ${pkgs.qt6.qtdeclarative}/libexec; do
          for f in "$d"/*; do ln -sf "$f" "$out/" 2>/dev/null || true; done
        done
        true
      '';
      qmakeWrapperFor = pkgs:
        let libexec = qtMergedLibexecFor pkgs;
        in pkgs.writeShellScriptBin "qmake" ''
          if [ "$1" = "-query" ]; then
            case "$2" in
              QT_HOST_LIBEXECS*|QT_INSTALL_LIBEXECS*) echo "${libexec}"; exit 0 ;;
            esac
          fi
          exec ${pkgs.qt6.qtbase}/bin/qmake "$@"
        '';
    in
    {
      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          FLAKE_INPUTS = builtins.concatStringsSep ":" (
            map (input: input.outPath) (
              builtins.attrValues (builtins.removeAttrs inputs [ "self" ])
            )
          );

          packages = with pkgs; [
            pkg-config
            (sdl3gitFor pkgs)
            cargo
            clippy
            rustc
            rustfmt
            # Python toolchain for the agent RL env. uv manages the Python deps
            # (numpy, gymnasium, …) via the top-level pyproject.toml + .venv; the
            # flake just provides the interpreter, uv, and maturin (which builds
            # the lotw-env PyO3 module). Torch (ROCm) runs from the rocm/pytorch
            # container, not here.
            python3
            uv
            maturin
            # Fast linker for the live-edit music JIT rebuild (see music-jit/bench.sh)
            mold
            # Utilities
            p7zip
            xxd
            xvfb-run
            # Emulator for lockstep byte-exact verification against the real ROM
            fceux
            # egui/winit runtime libs for the native asset editor (lotw-editor)
            libxkbcommon
            libGL
            wayland
            libx11
            libxcursor
            libxi
            libxrandr
            # Qt6 toolchain for the cxx-qt editor (qmake/moc, QML/QtQuick, native
            # Wayland platform plugin so touchpad pinch gestures are delivered)
            qt6.qtbase
            qt6.qtdeclarative
            qt6.qtwayland
            qt6.qtshadertools
            # KDE/Plasma integration so QtQuick Controls use the system theme:
            # qqc2-desktop-style provides the `org.kde.desktop` style, breeze the
            # widget style/colours, plasma-integration the KDE platform theme
            # plugin, kio the helpers org.kde.desktop expects.
            kdePackages.qqc2-desktop-style
            kdePackages.breeze
            kdePackages.plasma-integration
            kdePackages.kio
            cmake
            ninja
            watchexec # auto-rebuild/restart the Qt editor on change
          ];
          # winit/glow dlopen the windowing + GL libs at runtime, so they must be
          # on LD_LIBRARY_PATH (being build inputs alone is not enough). Qt needs
          # QMAKE for cxx-qt-build plus QML/plugin paths at runtime.
          shellHook = ''
            export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath [
              pkgs.libxkbcommon
              pkgs.libGL
              pkgs.wayland
              pkgs.libx11
              pkgs.libxcursor
              pkgs.libxi
              pkgs.libxrandr
              pkgs.qt6.qtbase
              pkgs.qt6.qtdeclarative
              # so uv-installed manylinux wheels (numpy, later torch) load on NixOS
              pkgs.stdenv.cc.cc.lib
              pkgs.zlib
            ]}:''${LD_LIBRARY_PATH:-}"
            # uv: never download a standalone interpreter — use the nix python3
            # from PATH when creating the venv, and the active venv otherwise.
            # (Do NOT set UV_PYTHON: it would override the active venv and push
            # uv/maturin onto the externally-managed nix python.)
            export UV_PYTHON_DOWNLOADS=never
            export RUST_SRC_PATH="${pkgs.rustPlatform.rustLibSrc}/lib/rustlib/src/rust/library"
            export QMAKE="${qmakeWrapperFor pkgs}/bin/qmake"
            export QT_QPA_PLATFORM=wayland
            # QML import + plugin paths. Include qqc2-desktop-style (org.kde.desktop
            # QML style) and the KDE/breeze widget styles + plasma-integration
            # platform-theme plugin so the controls follow the system KDE theme,
            # not the flat "Basic" fallback.
            export QML2_IMPORT_PATH="${pkgs.qt6.qtdeclarative}/lib/qt-6/qml:${pkgs.kdePackages.qqc2-desktop-style}/lib/qt-6/qml:${pkgs.kdePackages.breeze}/lib/qt-6/qml"
            export QML_IMPORT_PATH="$QML2_IMPORT_PATH"
            export QT_PLUGIN_PATH="${pkgs.qt6.qtbase}/lib/qt-6/plugins:${pkgs.qt6.qtwayland}/lib/qt-6/plugins:${pkgs.qt6.qtdeclarative}/lib/qt-6/plugins:${pkgs.kdePackages.plasma-integration}/lib/qt-6/plugins:${pkgs.kdePackages.breeze}/lib/qt-6/plugins:${pkgs.kdePackages.kio}/lib/qt-6/plugins"
            # Default to the KDE desktop style + platform theme (matches the rest
            # of the Plasma session); both overridable. QT_QPA_PLATFORMTHEME is
            # left to KDE auto-detection (XDG_CURRENT_DESKTOP) unless preset.
            export QT_QUICK_CONTROLS_STYLE="''${QT_QUICK_CONTROLS_STYLE:-org.kde.desktop}"
          '';
        };
      });

      # `nix build .#play` / `nix run .#play -- rom/lotw.nes`
      # The (gitignored) ROM never enters the Nix store: it's supplied at
      # runtime as an argument.
      packages = forAllSystems (pkgs:
        let
          cargoDeps = pkgs.rustPlatform.importCargoLock { lockFile = ./Cargo.lock; };
          src = pkgs.lib.cleanSourceWith {
            src = ./.;
            filter = path: type: !(type == "directory" && baseNameOf path == "target") && baseNameOf path != "result";
          };
          persistentCargo = name: cargoArgs: ''
            runHook preBuild
            workDir=$TMPDIR/cargo-nix
            if [ -w /var/tmp/cargo-nix ]; then
              workDir=/var/tmp/cargo-nix/${name}
            fi
            # The store vendor copy only changes with Cargo.lock; the per-build
            # copy gets new mtimes, which would rebuild every dependency.
            # A fixed path for the vendored crates (a symlink, set under the lock
            # below): cargo fingerprints each dependency by its path, so a new
            # vendor folder in the store (any Cargo.lock change) rebuilt them all.
            sed -i "s|^directory = .*|directory = \"$workDir/vendor\"|" "$NIX_BUILD_TOP/.cargo/config.toml"
            (
              # Writable by everyone: each build may run as a different nixbld
              # user. Kept to this subshell so the outputs get normal modes.
              umask 000
              mkdir -p "$workDir/src" "$workDir/target"
              touch "$workDir"
              # One build at a time in this directory: devloop's builds of the
              # working tree (home-services devloop/nix-dev-build) run these
              # same steps, and two syncs into src/ would mix their files.
              exec {lock}>>"$workDir/.lock"
              flock "$lock"
              ln -sfn ${cargoDeps} "$workDir/vendor.new" && mv -fT "$workDir/vendor.new" "$workDir/vendor"
              # Nix seeds GCC with the output's hash (-frandom-seed), which
              # differs per commit and in devloop's builds; bindgen reruns on
              # any change to its clang flags, and everything above it with
              # it. A fixed seed keeps builds deterministic and reusable.
              for v in $(env | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*-frandom-seed=.*/\1/p'); do
                case ''${!v} in *-frandom-seed=*)
                  export "$v=$(sed 's/-frandom-seed=[^ ]*/-frandom-seed=${name}/g' <<<"''${!v}")" ;;
                esac
              done
              # Only rewrite files whose content changed (cargo checks mtimes).
              rsync -rc --no-times --no-perms --chmod=a+rwX --delete ./ "$workDir/src/"
              # mold links several times faster than the default linker.
              export RUSTFLAGS="''${RUSTFLAGS:-} -C link-arg=-fuse-ld=mold"
              # The linker wrapper rejects output paths outside the build dir.
              export NIX_ENFORCE_PURITY=0
              cd "$workDir/src"
              # cxx-qt copies its QML exports with fs::copy, which also
              # chmods the destination: that fails on a file left by another
              # nixbld user. The exports are regenerated every build anyway.
              rm -rf "$workDir/target/cxxqt"
              # Build scripts that copy files out of the read-only store
              # (fs::copy keeps the mode): libsqlite3-sys its bindings,
              # libssh2-sys and lzfse-sys their headers. A copy left by
              # another nixbld user is read-only to this one and the script
              # panics (lzfse.h, 2026-11-25). Any build-script run whose out/
              # holds a file this user can't write goes, fingerprint
              # included: with only out/ removed cargo still thinks the
              # script ran and the crate then fails to find its outputs.
              for d in "$workDir"/target/*/build/*; do
                [ -d "$d/out" ] || continue
                if [ -n "$(find "$d/out" -type f ! -writable -print -quit 2>/dev/null)" ]; then
                  rm -rf "$d" "$(dirname "$(dirname "$d")")/.fingerprint/$(basename "$d")"
                  continue
                fi
              done
              # fs::copy also chmods its destination, which only the owner
              # may: a writable file another nixbld user left in a build
              # script's out/ still fails (tree-sitter's stdlib-symbols.txt,
              # 2026-11-30). Copy such files over themselves (mode and times
              # kept) so this user owns them; cheaper than rerunning scripts.
              find "$workDir"/target -path '*/build/*/out/*' -type f ! -user "$(id -u)" -print0 2>/dev/null |
                while IFS= read -r -d "" f; do
                  cp -p "$f" "$f.own" 2>/dev/null && mv -f "$f.own" "$f" || rm -f "$f.own"
                done
              # A build script that copies a read-only file out of the store
              # (libsqlite3-sys's bindgen.rs) leaves a read-only copy, and its next
              # run can't copy over it: make such files writable first.
              find "$workDir"/target -path '*/build/*/out/*' -type f -user "$(id -u)" ! -perm -u+w \
                -exec chmod a+rwX {} + 2>/dev/null || true
              # The dev profile for incremental builds, but optimized as for
              # everyday use (it's the installed app): -O3, no debug info, no
              # debug assertions or overflow checks, whatever Cargo.toml's
              # dev profile says (it's for quick test builds).
              CARGO_PROFILE_DEV_OPT_LEVEL=3 CARGO_PROFILE_DEV_DEBUG=false \
              CARGO_PROFILE_DEV_DEBUG_ASSERTIONS=false CARGO_PROFILE_DEV_OVERFLOW_CHECKS=false \
              CARGO_HOME="$NIX_BUILD_TOP/.cargo" CARGO_TARGET_DIR="$workDir/target" \
                cargo build ${cargoArgs} --offline --locked -j "$NIX_BUILD_CORES"
              find "$workDir/target" -mindepth 1 -user "$(id -u)" ! -perm -o+w -exec chmod a+rwX {} + 2>/dev/null || true
            )
            ln -sfn "$workDir/target" target
            runHook postBuild
          '';
        in rec {
        play = pkgs.rustPlatform.buildRustPackage {
          pname = "lotw-play";
          version = "0.1.0";
          inherit src cargoDeps;
          nativeBuildInputs = [ pkgs.pkg-config pkgs.rsync pkgs.mold pkgs.flock ];
          buildInputs = [ (sdl3gitFor pkgs) ];
          # The dev profile (optimized, incremental). devloop runs these
          # same steps on the working tree at every save, in the same
          # directory, so the system's build of a commit compiles nothing.
          buildPhase = persistentCargo "lotw" "--profile dev --features sdl --bin play";
          installPhase = ''
            runHook preInstall
            install -Dm755 target/debug/play $out/bin/play
            runHook postInstall
          '';
          doCheck = false;
          meta.mainProgram = "play";
        };
        default = play;
      });

      apps = forAllSystems (pkgs: rec {
        play = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.play}/bin/play";
        };
        default = play;
      });
    };
}
