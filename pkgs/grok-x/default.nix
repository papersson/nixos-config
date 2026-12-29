# Two private Grok Build clients on z840. Standalone exposes hosted X search.
# Unified reports the shared weekly limit as JSON, but its XSearch call failed
# on this plan. Keep them out of PATH and pin both interfaces separately.
{ lib, fetchurl, runCommandLocal, python3 }:
let
  grok = version: object: hash:
    let
      src = fetchurl {
        inherit hash;
        urls = [
          "https://x.ai/cli/${object}"
          "https://storage.googleapis.com/grok-build-public-artifacts/cli/${object}"
        ];
      };
    in runCommandLocal "grok-build-${version}" { } ''
      install -Dm755 ${src} "$out/bin/grok"
      export HOME="$TMPDIR"
      "$out/bin/grok" --version | grep -F 'grok ${version} ('
    '';
  standalone = grok "1.0.122" "grok-1.0.122-linux-x86_64"
    "sha256-oTz3iSVWK/2YUX8nJnXXNfaIG0mDykCGK8id7o+eh/M=";
  unified = grok "2.0.31" "unified/agent-host-2.0.31-linux-x86_64"
    "sha256-CW3MJsYlx0XcBFdhtcowJcLJW5VPBJrx3ktK9uxih/w=";
in
runCommandLocal "grok-x" {
  meta = {
    description = "Search public X posts through Grok Build and check them against X";
    platforms = [ "x86_64-linux" ];
    license = lib.licenses.unfreeRedistributable;
    mainProgram = "grok-x";
  };
} ''
  mkdir -p "$out/bin" "$out/libexec"
  ln -s ${standalone}/bin "$out/libexec/search"
  ln -s ${unified}/bin "$out/libexec/usage"
  cp ${../../home/patrikpersson/claude/skills/grok-x/scripts/posts.py} "$out/libexec/posts.py"
  echo '#!${python3}/bin/python3 -IB' > "$out/bin/grok-x"
  cat ${./search.py} >> "$out/bin/grok-x"
  chmod +x "$out/bin/grok-x"
  ${python3}/bin/python3 -IB ${./test.py} "$out/bin/grok-x"
''
