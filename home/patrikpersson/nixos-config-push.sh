# Invoked by the z840 user timer in ~/nixos-config. Snapshot main, never HEAD.
tip=$(git rev-parse --verify 'refs/heads/main^{commit}')
pending=$(git rev-list --max-count=1 "refs/remotes/origin/main..$tip")
if [[ -z "$pending" ]]; then
  exit 0
fi

# Refuse changed or additional push destinations, including a mirror remote.
targets=$(git remote get-url --push --all origin)
if [[ "$targets" != "$1" ]] || [[ "$(git config --bool --default=false remote.origin.mirror)" != false ]]; then
  echo "Unexpected origin configuration. Check the nixos-config remote before pushing." >&2
  exit 1
fi

# Git checks the live remote for a fast-forward. Failures leave main intact
# and the next timer tick retries, even if nobody makes another commit.
git push --no-follow-tags --recurse-submodules=no origin "$tip:refs/heads/main"
