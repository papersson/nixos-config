# Prepares the second Atuin home, which captures the Gemini (Antigravity)
# conversations T3 Code runs. Atuin reads one fixed folder,
# ~/.gemini/antigravity-cli, while T3 keeps its own under ~/.t3. So this home's
# folder of that name is a link to T3's.
#
# usage: atuin-t3-prepare LIVE_DATA_DIR T3_ANTIGRAVITY_DIR   (HOME is the second home)

live=$1
t3=$2
data=$HOME/.atuin/data
umask 077
mkdir -p "$data" "$HOME/.gemini"

# One folder is all Atuin can read. A second provider instance in T3 would go
# uncaptured, so stop loudly instead of picking one.
shopt -s nullglob
found=("$t3"/*/antigravity-acp)
if [ "${#found[@]}" -ne 1 ]; then
  echo "expected one Antigravity folder under $t3, found ${#found[@]}" >&2
  exit 1
fi
ln -sfn "${found[0]}" "$HOME/.gemini/antigravity-cli"

# Same sync account as the main Atuin: its key and login, copied once.
if [ ! -s "$data/key" ]; then
  install -m 600 "$live/key" "$data/key"
  sqlite3 -readonly "$live/meta.db" "select value from meta where key = 'session'" > "$data/session"
  if [ ! -s "$data/session" ]; then
    rm -f "$data/key" "$data/session"
    echo "the main Atuin isn't logged in" >&2
    exit 1
  fi
fi
