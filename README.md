# domain-buyer

A [Claude Code](https://claude.ai/code) skill that buys domains, in-Claude, via the Namecheap API — with a hard spending cap, mandatory human confirmation, and a balance preflight that fails fast instead of letting your registrar return a confusing error after the safety theater.

You say *"buy syndit.co"*. Claude checks availability, surfaces the price, asks you to type the domain name to confirm, and the domain is yours. No CLI wizards. No terminal switching.

## Why this exists

Buying a domain via the web UI is fine — once. But if you're someone who registers a few domains a month for projects, the click-through gets old. And every "I'll just hand it to an AI" approach loses the *deliberate human checkpoint* that prevents accidentally buying `paypaI.com` or a $500 premium domain at 1am.

`domain-buyer` keeps the deliberate checkpoint and removes everything else.

## What it does

- **`check <domain>`** — availability + price for any TLD, with auto-detection of premium pricing and minimum-term TLDs like `.ai`. Automatically runs an ownership diagnostic when a domain is unavailable ("it's not available — you already own it, registered 2026-05-13").
- **`buy <domain>`** — full safety flow: re-checks price, verifies your Namecheap balance is sufficient, presents purchase summary in chat, requires you to type the exact domain name to confirm, and (only then) registers. Over-cap purchases require an additional `override` confirmation.
- **`mine`** — list every domain on your Namecheap account.
- **`addresses`** — list registrant profiles already saved on your account (so you never re-type contact info Namecheap already has).
- **`balance`** — show prepaid balance (which is what the API spends from, *not* your card on file — a Namecheap quirk that bites every first-time user).
- **`log`** — purchase history.
- **`status`** — diagnostic state probe (config + IP + live balance).

## Safety design

Five invariants that aren't optional:

1. **One domain per `buy` call.** Three domains = three independent confirmations.
2. **Per-purchase USD cap** (default $50, configurable). Enforced via an over-cap override gate, not a hard refusal — if you mean to buy a $90 `.ai`, you can, but you'll type `override` to do it.
3. **Type-the-domain confirmation.** Before any spend, Claude prints the full purchase summary and you must reply with the exact domain string. Anything else aborts. No clicky one-tap confirmations on real money.
4. **Re-check immediately before buying.** The price you confirm against is the price that gets charged. No stale data races.
5. **Balance preflight.** The script verifies your Namecheap account has enough prepaid balance *before* the confirmation dance, fails fast if not, and surfaces the top-up URL.

## Install

```bash
git clone https://github.com/robertnowell/domain-buyer.git ~/.claude/skills/domain-buyer
```

That's it. Claude Code auto-discovers skills under `~/.claude/skills/`. Next time you say *"check yourdomain.com"* or *"buy something.io"*, the skill triggers.

## Setup (one-time, all in-Claude)

When you first invoke the skill, Claude walks you through:

1. **Choose environment + cap** — Production or Sandbox (Namecheap has a free sandbox for testing), spending cap in USD.
2. **Namecheap credentials** — username + API key (get from [Namecheap → Profile → Tools → API Access](https://ap.www.namecheap.com/settings/tools/apiaccess/); you'll need API access enabled, which Namecheap gates behind a $50 balance / 20+ domains / $50-spent-in-2yrs threshold).
3. **IP whitelist** — Claude auto-detects your public IP and tells you the exact URL to add it on.
4. **Registrant contact** — Claude pulls existing address profiles from your Namecheap account via the API. You don't re-type your address. Pick which profile to use.
5. **Top-up reminder** — Namecheap's API spends from prepaid account balance, not your card. Claude flags if your balance is $0 and opens the top-up URL.

Config is saved to `~/.config/domain-buyer/config.json` at `chmod 600`. The API key never gets re-asked.

## Triggers (things Claude responds to)

- "buy `yourdomain.com`"
- "register `yourdomain.io`"
- "is `something.ai` available?"
- "what domains do I own?"
- "what's my Namecheap balance?"

## Known limitations

- **Namecheap-only.** Cloudflare Registrar and Porkbun don't expose domain registration via API (DNS-management only). Dynadot does but requires a separate account. PRs welcome for Dynadot support.
- **IP whitelist friction.** Namecheap auth gates by IP. If you move networks frequently, you'll re-add IPs to the whitelist. A static-egress fix (Tailscale exit node, $5 VPS) eliminates this — see future TODO.
- **No DNS configuration.** Buying a domain doesn't point it anywhere — that's your next step in Cloudflare/Namecheap DNS.
- **No transfers.** Register or check only.
- **TTY confirmation fallback.** If you run `buy` directly from the shell (no `--confirmed` flag), it falls back to a TTY prompt as a safety. Not recommended unless you're scripting.

## Future improvements

- Wire to [`claude-secrets`](https://github.com/robertnowell/claude-secrets) so the API key lives in macOS Keychain instead of `config.json`.
- Static-egress mode (Tailscale or VPS relay) to fix the IP-whitelist roulette.
- DNS configuration helper for the most common patterns (Cloudflare nameservers, basic A/MX records).
- Dynadot driver as an alternative registrar.

## License

MIT. See [LICENSE](LICENSE).
