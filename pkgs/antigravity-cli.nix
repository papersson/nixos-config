# Google Antigravity CLI (`agy`) from Google's official release tarball.
#
# Not in nixpkgs. Upstream ships one dynamically linked x86_64 binary
# (`antigravity`) that needs only glibc, so autoPatchelfHook is enough.
# The wrapper mirrors Homebrew's cask: the binary is exposed as `agy` with
# AGY_CLI_DISABLE_AUTO_UPDATE set, since it would otherwise try to replace
# itself inside the read-only store.
#
# nightly-bump.sh updates version, build and hash from Google's Linux manifest.
# It verifies the tarball against the published SHA-512 before pinning SHA-256.
{
  lib,
  stdenv,
  fetchurl,
  autoPatchelfHook,
  makeWrapper,
}:

stdenv.mkDerivation (finalAttrs: {
  pname = "antigravity-cli";
  version = "1.6.5";
  build = "6320729260687360";

  src = fetchurl {
    url = "https://storage.googleapis.com/antigravity-public/antigravity-cli/${finalAttrs.version}-${finalAttrs.build}/linux-x64/cli_linux_x64.tar.gz";
    hash = "sha256-MI8ZIeMUjmvQo0FMAzsuEx7KUwAWxjO7OgKDx8LVEws=";
  };

  # The tarball holds the single `antigravity` binary at its top level.
  sourceRoot = ".";

  nativeBuildInputs = [
    autoPatchelfHook
    makeWrapper
  ];

  dontStrip = true;

  installPhase = ''
    runHook preInstall
    install -Dm755 antigravity $out/libexec/antigravity
    # Apply the same checkpoint policy to terminal and T3 ACP sessions.
    makeWrapper $out/libexec/antigravity $out/bin/agy \
      --set AGY_CLI_DISABLE_AUTO_UPDATE true \
      --set-default AGY_CLI_AUTO_COMPACT_OVERRIDE 600000
    runHook postInstall
  '';

  meta = {
    description = "Terminal interface for Google Antigravity agents (official binary)";
    homepage = "https://antigravity.google/product/antigravity-cli";
    license = lib.licenses.unfree;
    mainProgram = "agy";
    platforms = [ "x86_64-linux" ];
    sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
  };
})
