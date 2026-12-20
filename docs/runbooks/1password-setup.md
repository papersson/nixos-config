# 1Password + sops-nix setup & migration runbook

Single source of truth for Patrik's credential architecture across `carbon` (macOS), `t14` (NixOS), `pixel-10-pro` (Android), and `z840` (headless NixOS + AI agents).

## 1. Secret taxonomy (one home per secret, zero dual-write)

| Tier | Credentials | Store | Agent access |
|---|---|---|---|
| **1. Human & Household** | Websites, Gmail, Google Workspace, banking, AWS root + MFA, Mullvad 16-digit account, passkeys, TOTP 2FA, Jellyfin/HA user logins | **1Password** (`Personal` vault; plus `Shared` if upgraded to Families) | **None.** 1Password Service Accounts are structurally blocked from `Personal` and default `Shared` vaults. |
| **2. Infra & Root Keys** | Master `age` private keys (`~/.config/sops/age/keys.txt`), SSH keys, Cloudflare/AWS/Vercel/Tailscale/Mullvad infra credentials | **1Password** custom `Infra-Root` vault + printed **Emergency Kit PDF** | **Read/Write (`z840-agents`)** — owner opted to grant agents full infra autonomy. |
| **3. Agent & Dev Runtime Secrets** | Jellyfin API key, Home Assistant long-lived token, ElevenLabs / Gemini / OpenAI dev API keys, narrow project tokens | **1Password** custom `Agent-z840` vault + **1Password Environments** (per project) | **Read/Write (`z840-agents`)** on `z840`; Touch ID / Polkit via Environments MCP or `op run` on Mac/`t14`. |
| **4. Host & Boot-Time Secrets** | `t14` Wi-Fi PSK, `z840` Mullvad WireGuard `.conf`, `nixbot` GitHub App, ACME DNS token, `z840`'s `OP_SERVICE_ACCOUNT_TOKEN` | **`sops-nix`** (`secrets/*.yaml` decrypted via host SSH-derived age key) | Unchanged (`arr-apikey` stays for local `0700` *arr XMLs). |

## 2. Day-1 account & vault setup (~10 min)

1. Sign up for **1Password Individual** directly at <https://1password.com/pricing/password-manager> (buy direct on 1Password.com, not via Apple App Store, so upgrading to Families later is a 2-minute switch in Billing).
2. Download and store the **Emergency Kit PDF** offline (printed copy at home). On an Individual account, losing both your Account Password and Emergency Kit locks the vault permanently.
3. Create two custom vaults in 1Password:
   - **`Infra-Root`** — human-only backup of master `age` keys, SSH keys, recovery codes. Never attach a Service Account.
   - **`Agent-z840`** — narrow, revocable operational tokens for `z840` agents (never personal logins, Gmail, banking, or root cloud keys).
4. Create a **Service Account** (1Password.com → Developer → Infrastructure Secrets → Service Accounts):
   - Name: `z840-agents`
   - Vault access: **`Agent-z840` — Read Items only** (no Write, no Delete, no Create Vaults).
   - Copy the `ops_...` token once (you will seal it directly into `z840` below; never paste it into chat or shell history).

## 3. Seal the Service Account token on `z840`

Either pass the token through T3 Code's private `request_secret` card to an agent (which runs `scripts/seal-1password-token.sh <file>`), or run interactively over SSH on `z840`:

```bash
cd ~/nixos-config
scripts/seal-1password-token.sh
git add secrets/z840-1password.yaml
sudo -n nixos-rebuild switch --flake ~/nixos-config#z840
op-agent status
```

`hosts/z840/1password.nix` automatically enables `sops.secrets."1password/service_account_token"` once `secrets/z840-1password.yaml` exists and is tracked by git. `op-agent status` prints the Service Account's rate-limit table without outputting the token.

### Rate-limit discipline
Individual and Families accounts allow **1,000 reads/hr** and **1,000 requests/day** across all Service Accounts. Use `op-agent run` on demand for agent tasks and scripts — never put `op-agent` inside a frequent cron or Home Assistant polling sensor (keep daemon secrets in `sops-nix`).

## 4. Device rollout

- **Pixel 10 Pro (Android):** Install 1Password → set as Android Autofill & Credential Manager provider so passwords and passkeys sync across apps and Chrome.
- **Mac (`carbon`):**
  1. Install 1Password desktop app + `1password-cli` (`op`), enable Touch ID unlock.
  2. Use **Google Chrome** as the daily browser (vertical tabs enabled; three profiles: `Patrik`, `Work`, `Frida`). Install the 1Password Chrome Web Store extension and enable **Settings → Browser → Connect with 1Password in the browser**.
  3. Turn off Chrome's built-in password/passkey saving (`chrome://settings/passwords`) and macOS **System Settings → General → AutoFill & Passwords** so 1Password owns all passwords and passkeys cleanly.
  4. Optional for local dev agents: enable **Settings → Developer → Integrate with MCP clients** in 1Password desktop app to use the official **1Password Environments MCP server** (exposes secret *names* and mounts virtual in-memory `.env` files after Touch ID approval, never returning secret values to the model).
  5. Fix the macOS `sops` default-path mismatch by adding to `~/.zshrc` on `carbon`:
     ```zsh
     export SOPS_AGE_KEY_FILE="$HOME/.config/sops/age/keys.txt"
     ```
- **NixOS laptop (`t14`):** `hosts/t14/default.nix` declares `programs._1password` and `programs._1password-gui` (with `polkitPolicyOwners`), and `home/patrikpersson/default.nix` installs Google Chrome (`pkgs.google-chrome`) with the 1Password extension declaratively. Run `nh os switch` on `t14`, log out/in, disable Chrome's built-in password manager, and bind Quick Access (`Ctrl+Shift+Space`).

## 5. Three-phase password migration (no weekend marathon)

1. **Bulk-import existing browser saves (~10 min):**
   - Export CSVs from Google Password Manager (`passwords.google.com`), Dia/Arc, macOS Passwords (if used), and Zen (`about:logins`).
   - Import into 1Password `Personal`, then **delete the CSV files immediately** and disable built-in browser saving everywhere.
2. **Seed ~15 high-stakes & known-pain items on Day 1 (~15 min):**
   - `Personal` (unique strong passwords + TOTP 2FA inside 1Password): Gmail (`patrikcpersson@gmail.com`), Google Workspace (`perssontech.com`), GitHub, Cloudflare, AWS (add MFA and clean up `claude-admin`), Vercel, Tailscale, Mullvad (16-digit account number), Jellyfin user login, Home Assistant user login, *arr/qBittorrent/Seerr UI logins, `study.lindenphysio.com` (rotate off `"frida"`).
   - `Infra-Root`: back up your `age` private keys (`~/.config/sops/age/keys.txt`).
   - `Agent-z840`: Jellyfin API key (Dashboard → API Keys), Home Assistant long-lived token, ElevenLabs / Gemini / OpenAI dev API keys (add billing account + credit notes on each item).
3. **Lazy rotation for everything else:**
   - Let 1Password's save prompt capture remaining accounts as you log into them.
   - Use **1Password Watchtower → Reused Passwords** to rotate old reused logins a few at a time.

## 6. Revocation & upgrading to Families later

- **Compromised `z840` agent or token:** Revoke `z840-agents` on 1Password.com (instant kill), rotate affected tokens in `Agent-z840`, generate a new Service Account, and re-run `scripts/seal-1password-token.sh` + `nixos-rebuild switch`. Your `Personal` and `Infra-Root` vaults are unaffected.
- **Adding Frida later:** On `1password.com` → **Billing → Switch plan → Families** (~$2/mo more, zero migration). Invite Frida, move shared household logins (Home Assistant, Jellyfin, Bring!, `study.lindenphysio.com`, streaming, utilities) into `Shared`, and make her a Family Organizer for mutual account recovery.
