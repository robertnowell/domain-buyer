#!/usr/bin/env python3
"""Domain buyer — Namecheap-backed domain API wrapper.

The interactive setup wizard is intentionally NOT here — config is created by
Claude inside the skill conversation (see SKILL.md). This script is the
non-interactive workhorse Claude invokes for the actual API calls.

Subcommands:
  status            Print whether config exists + which environment + key fields.
  check <domain>    Check availability + price. Read-only. Use --json for parsing.
  buy   <domain>    Register the domain. Requires --confirmed (Claude confirms in chat).
                    Without --confirmed, falls back to TTY prompt for direct CLI use.
  log               Print purchase history. Use --json for parsing.
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "domain-buyer"
CONFIG_PATH = CONFIG_DIR / "config.json"
PURCHASES_PATH = CONFIG_DIR / "purchases.jsonl"
DEFAULT_CAP_USD = 50.0

NS = "{http://api.namecheap.com/xml.response}"
PROD_URL = "https://api.namecheap.com/xml.response"
SANDBOX_URL = "https://api.sandbox.namecheap.com/xml.response"


# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit("No config found. Run: python3 domain_buyer.py setup")
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    # Env vars override the file (useful for CI / one-off testing).
    cfg["api_user"] = os.environ.get("DOMAINBUYER_NAMECHEAP_API_USER", cfg.get("api_user"))
    cfg["api_key"] = os.environ.get("DOMAINBUYER_NAMECHEAP_API_KEY", cfg.get("api_key"))
    cfg["username"] = os.environ.get("DOMAINBUYER_NAMECHEAP_USERNAME", cfg.get("username"))
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)


def detect_public_ip() -> str:
    with urllib.request.urlopen("https://api.ipify.org", timeout=5) as resp:
        return resp.read().decode().strip()


# ─────────────────────────────────────────────────────────────────────────────
# Namecheap XML client
# ─────────────────────────────────────────────────────────────────────────────

class NamecheapError(Exception):
    pass


# Namecheap error numbers that indicate the calling IP isn't whitelisted, or
# the API key is wrong, or API access isn't enabled. All three present to the
# user as a vague "auth failed" so we surface the IP+dashboard URL for any of them.
# Refs: namecheap API error code reference. Codes shift occasionally; match
# permissively on number AND on keyword in the message text.
_IP_AUTH_ERR_NUMBERS = {"1011102", "1011147", "1011150", "1011170", "1010102"}
_IP_AUTH_ERR_KEYWORDS = (
    "ip", "whitelist", "api key is invalid", "api access has not been enabled",
    "unauthenticated", "authentication failed",
)


def _looks_like_ip_auth_error(numbers: list, msgs: list) -> bool:
    if any(n in _IP_AUTH_ERR_NUMBERS for n in numbers):
        return True
    blob = " ".join(msgs).lower()
    return any(kw in blob for kw in _IP_AUTH_ERR_KEYWORDS)


def _ip_auth_help(sandbox: bool) -> str:
    """Multiline help text — current IP and how to whitelist it."""
    try:
        current_ip = detect_public_ip()
    except Exception:
        current_ip = "<could not detect — check `curl ifconfig.me`>"

    panel = ("https://ap.www.sandbox.namecheap.com/settings/tools/apiaccess/"
             if sandbox else
             "https://ap.www.namecheap.com/settings/tools/apiaccess/")
    env = "SANDBOX" if sandbox else "PRODUCTION"

    return (
        f"\n  ┌─────────────────────────────────────────────────────────\n"
        f"  │ Looks like an IP whitelist / auth problem ({env}).\n"
        f"  │\n"
        f"  │ Your current public IP:  {current_ip}\n"
        f"  │\n"
        f"  │ To whitelist it:\n"
        f"  │   1. Open {panel}\n"
        f"  │   2. Find the 'Whitelisted IPs' section\n"
        f"  │   3. Add {current_ip}\n"
        f"  │   4. Save — propagation is ~instant, but Namecheap recommends\n"
        f"  │      waiting up to 10 minutes if it doesn't work right away\n"
        f"  │   5. Re-run the command\n"
        f"  │\n"
        f"  │ Also verify: API access is ON, your API key matches the {env}\n"
        f"  │ environment, and (prod only) you meet the $50 balance / 20+\n"
        f"  │ domains / $50-spent-in-2yrs threshold.\n"
        f"  └─────────────────────────────────────────────────────────"
    )


def call(cfg: dict, command: str, **params) -> ET.Element:
    base = SANDBOX_URL if cfg.get("sandbox") else PROD_URL
    payload = {
        "ApiUser": cfg["api_user"],
        "ApiKey": cfg["api_key"],
        "UserName": cfg["username"],
        "ClientIp": cfg.get("client_ip") or detect_public_ip(),
        "Command": command,
        **params,
    }
    url = f"{base}?{urllib.parse.urlencode(payload)}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            body = resp.read()
    except urllib.error.URLError as e:
        raise NamecheapError(f"Network error calling Namecheap: {e}")

    root = ET.fromstring(body)
    if root.get("Status") != "OK":
        errors = root.find(f"{NS}Errors")
        err_els = list(errors) if errors is not None else []
        msgs = [e.text for e in err_els if e.text]
        nums = [e.get("Number") or "" for e in err_els]
        base_msg = "; ".join(f"[{n}] {m}" for n, m in zip(nums, msgs)) or "Unknown error"

        if _looks_like_ip_auth_error(nums, msgs):
            base_msg += _ip_auth_help(cfg.get("sandbox", False))

        raise NamecheapError(base_msg)
    return root


def cmd_check_availability(cfg: dict, domain: str) -> dict:
    root = call(cfg, "namecheap.domains.check", DomainList=domain)
    result = root.find(f".//{NS}DomainCheckResult")
    if result is None:
        raise NamecheapError("No DomainCheckResult in response")
    return {
        "domain": result.get("Domain"),
        "available": result.get("Available") == "true",
        "is_premium": result.get("IsPremiumName") == "true",
        "premium_price_usd": float(result.get("PremiumRegistrationPrice") or 0),
        "icann_fee_usd": float(result.get("IcannFee") or 0),
        "eap_fee_usd": float(result.get("EapFee") or 0),
    }


def cmd_get_tld_price(cfg: dict, tld: str, years: int = 1) -> tuple:
    """Get the registration price for a TLD. Returns (price_usd, effective_years).

    Some TLDs (.ai, .au, etc.) require a multi-year minimum. If the requested
    `years` isn't offered, fall back to the smallest available duration that
    is >= years, and surface the effective year count to the caller.
    """
    root = call(cfg, "namecheap.users.getPricing",
                ProductType="DOMAIN", ProductCategory="DOMAINS",
                ActionName="REGISTER", ProductName=tld)
    prices = root.findall(f".//{NS}Price")
    if not prices:
        raise NamecheapError(f"No pricing returned for .{tld}")

    durations = []
    for p in prices:
        try:
            durations.append((int(p.get("Duration") or 0), float(p.get("YourPrice") or 0), p))
        except (TypeError, ValueError):
            continue

    if not durations:
        raise NamecheapError(f"No parseable price for .{tld}")

    # Prefer exact match; otherwise smallest duration >= requested years.
    exact = [d for d in durations if d[0] == years]
    if exact:
        return exact[0][1], exact[0][0]
    eligible = sorted([d for d in durations if d[0] >= years])
    if eligible:
        return eligible[0][1], eligible[0][0]
    # If even the longest available is shorter than requested, take the longest.
    longest = max(durations, key=lambda d: d[0])
    return longest[1], longest[0]


def cmd_get_balance(cfg: dict) -> dict:
    """Return the user's prepaid balance + currency. Namecheap API spends from
    this balance, not from the card-on-file — that's a Namecheap-specific quirk
    that bites every first-time user once."""
    root = call(cfg, "namecheap.users.getBalances")
    res = root.find(f".//{NS}UserGetBalancesResult")
    if res is None:
        raise NamecheapError("No balance result in response")
    return {
        "currency": res.get("Currency", "USD"),
        "available_balance": float(res.get("AvailableBalance") or 0),
        "account_balance": float(res.get("AccountBalance") or 0),
        "funds_required_for_auto_renew": float(res.get("FundsRequiredForAutoRenew") or 0),
    }


def cmd_list_my_domains(cfg: dict) -> list:
    """Return every domain registered on the Namecheap account."""
    root = call(cfg, "namecheap.domains.getList", PageSize="100")
    out = []
    for d in root.findall(f".//{NS}Domain"):
        out.append({
            "name": d.get("Name"),
            "created": d.get("Created"),
            "expires": d.get("Expires"),
            "auto_renew": (d.get("AutoRenew") or "").lower() == "true",
            "whois_guard": d.get("WhoisGuard"),
        })
    return out


def cmd_get_addresses(cfg: dict) -> list:
    """Return all registrant address profiles saved on the Namecheap account."""
    root = call(cfg, "namecheap.users.address.getList")
    profiles = []
    for el in root.findall(f".//{NS}List"):
        profiles.append({
            "address_id": el.get("AddressId") or el.get("Id"),
            "name": el.get("AddressName"),
            "is_default": (el.get("IsDefault") or el.get("Default") or "").lower() == "true",
        })

    # Enrich with full details for each profile.
    full = []
    for p in profiles:
        info = call(cfg, "namecheap.users.address.getInfo", AddressId=p["address_id"])
        addr = info.find(f".//{NS}GetAddressInfoResult") or info.find(f".//{NS}UserAddress")
        if addr is None:
            full.append({**p, "_error": "no detail returned"})
            continue
        # Namecheap returns each field as a child element, e.g. <FirstName>John</FirstName>
        detail = {child.tag.replace(NS, ""): (child.text or "") for child in addr}
        full.append({**p, "detail": detail})
    return full


def cmd_register(cfg: dict, domain: str, years: int) -> dict:
    contact = cfg["contact"]
    # Namecheap requires Registrant, Tech, Admin, AuxBilling — all the same is fine.
    contact_params = {}
    for role in ("Registrant", "Tech", "Admin", "AuxBilling"):
        for k, v in contact.items():
            contact_params[f"{role}{k}"] = v

    root = call(
        cfg, "namecheap.domains.create",
        DomainName=domain, Years=str(years),
        AddFreeWhoisguard="yes", WGEnabled="yes",
        **contact_params,
    )
    result = root.find(f".//{NS}DomainCreateResult")
    return {
        "domain": result.get("Domain"),
        "registered": result.get("Registered") == "true",
        "charged_amount_usd": float(result.get("ChargedAmount") or 0),
        "transaction_id": result.get("OrderID"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Pricing logic (combines availability + TLD pricing into total cost)
# ─────────────────────────────────────────────────────────────────────────────

def total_cost(cfg: dict, domain: str, years: int = 1) -> dict:
    """Return availability and total cost in USD, including premium + ICANN fees."""
    avail = cmd_check_availability(cfg, domain)
    if not avail["available"]:
        return {**avail, "total_usd": None, "breakdown": "domain not available"}

    effective_years = years
    if avail["is_premium"]:
        base_usd = avail["premium_price_usd"]
        breakdown = f"premium ${base_usd:.2f}"
    else:
        tld = domain.rsplit(".", 1)[1]
        unit_price, effective_years = cmd_get_tld_price(cfg, tld, years)
        # If the TLD enforces a minimum term, unit_price is the price for that term
        # (e.g. .ai 2-year minimum returns the 2-year price, not per-year).
        base_usd = unit_price
        if effective_years != years:
            breakdown = (f".{tld} requires {effective_years}-yr minimum — "
                         f"${base_usd:.2f} for {effective_years}yr")
        else:
            breakdown = f".{tld} registration ${base_usd:.2f} × {effective_years}yr"

    icann = avail["icann_fee_usd"] * effective_years
    eap = avail["eap_fee_usd"]
    total = base_usd + icann + eap
    if icann:
        breakdown += f" + ICANN ${icann:.2f}"
    if eap:
        breakdown += f" + EAP ${eap:.2f}"

    return {**avail, "total_usd": total, "breakdown": breakdown,
            "years": effective_years, "requested_years": years}


# ─────────────────────────────────────────────────────────────────────────────
# Confirmation — the safety-critical human gate.
# Reads from /dev/tty, not stdin, so it can't be bypassed by piping input.
# ─────────────────────────────────────────────────────────────────────────────

def monthly_spend_usd() -> float:
    """Sum non-sandbox purchases from the last 30 days."""
    if not PURCHASES_PATH.exists():
        return 0.0
    cutoff = datetime.now(timezone.utc).timestamp() - 30 * 86400
    total = 0.0
    with open(PURCHASES_PATH) as f:
        for line in f:
            try:
                e = json.loads(line)
                if e.get("sandbox"):
                    continue
                ts = datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()
                if ts >= cutoff:
                    total += float(e["price_usd"])
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
    return total


def _read_tty_line() -> str:
    try:
        with open("/dev/tty", "r") as tty:
            return tty.readline().strip()
    except OSError:
        print("ERROR: no /dev/tty available. Refusing to proceed unattended.",
              file=sys.stderr)
        sys.exit(2)


def confirm_purchase(domain: str, total_usd: float, cap_usd: float,
                     years: int, sandbox: bool, breakdown: str,
                     registrant_email: str, monthly_spend: float,
                     over_cap: bool) -> bool:
    """Print purchase summary; require typing the domain name (and 'override' if over cap)."""
    banner = "  ⚠ OVER CAP — OVERRIDE REQUIRED" if over_cap else "  PURCHASE CONFIRMATION"
    if sandbox:
        banner += "  [SANDBOX]"
    print()
    print("━" * 60)
    print(banner)
    print("━" * 60)
    print(f"  Domain:       {domain}")
    print(f"  Registrant:   {registrant_email}")
    print(f"  Years:        {years}")
    print(f"  Breakdown:    {breakdown}")
    print(f"  TOTAL:        ${total_usd:.2f} USD")
    print(f"  Cap:          ${cap_usd:.2f} USD" + (" ← exceeded" if over_cap else ""))
    print(f"  30-day spend: ${monthly_spend:.2f} USD (this purchase brings it to "
          f"${monthly_spend + total_usd:.2f})")
    print("━" * 60)
    print(f"  Type the domain name exactly to confirm: {domain}")
    print(f"  Anything else aborts.")
    print()

    if _read_tty_line() != domain:
        return False

    if over_cap:
        print()
        print(f"  This purchase is OVER the ${cap_usd:.2f} cap.")
        print(f"  Type 'override' to proceed anyway. Anything else aborts.")
        print()
        if _read_tty_line().lower() != "override":
            return False

    return True


# ─────────────────────────────────────────────────────────────────────────────
# Subcommands
# ─────────────────────────────────────────────────────────────────────────────

def balance(args) -> None:
    """Print the Namecheap account balance. This is what the API spends from
    (NOT the card on file — Namecheap quirk that bites every first-time user)."""
    cfg = load_config()
    b = cmd_get_balance(cfg)
    if args.json:
        print(json.dumps(b, indent=2))
        return
    print(f"Available balance: {b['currency']} ${b['available_balance']:.2f}")
    if b["available_balance"] == 0:
        print("  ⚠ API spends from this balance, not your card on file.")
        print("  Top up at https://ap.www.namecheap.com/Profile/Funds/Add before next buy.")


def mine(args) -> None:
    """List every domain on the user's Namecheap account."""
    cfg = load_config()
    domains = cmd_list_my_domains(cfg)
    if args.json:
        print(json.dumps(domains, indent=2))
        return
    if not domains:
        print("No domains on this Namecheap account.")
        return
    for d in domains:
        renew = "auto-renew" if d["auto_renew"] else "no auto-renew"
        print(f"  {d['name']:<35} created {d['created']}  expires {d['expires']}  ({renew})")


def addresses(args) -> None:
    """List the user's registrant address profiles already saved on their Namecheap account."""
    cfg = load_config()
    profiles = cmd_get_addresses(cfg)
    if args.json:
        print(json.dumps(profiles, indent=2))
        return
    if not profiles:
        print("No address profiles on the Namecheap account.")
        return
    for p in profiles:
        default_tag = " [default]" if p.get("is_default") else ""
        print(f"#{p['address_id']}  {p['name']}{default_tag}")
        d = p.get("detail", {})
        if d:
            print(f"    {d.get('FirstName', '')} {d.get('LastName', '')}")
            print(f"    {d.get('Address1', '')}")
            print(f"    {d.get('City', '')}, {d.get('StateProvince', '')} {d.get('Zip', '') or d.get('PostalCode', '')}")
            print(f"    {d.get('Country', '')}  ·  {d.get('Phone', '')}  ·  {d.get('EmailAddress', '')}")


def status(_args) -> None:
    """Tell the caller (Claude or human) whether config is ready and where it lives."""
    out = {
        "config_path": str(CONFIG_PATH),
        "config_exists": CONFIG_PATH.exists(),
        "purchases_log": str(PURCHASES_PATH),
        "purchases_count": sum(1 for _ in open(PURCHASES_PATH)) if PURCHASES_PATH.exists() else 0,
    }
    if out["config_exists"]:
        cfg = load_config()
        out["api_user"] = cfg.get("api_user")
        out["sandbox"] = cfg.get("sandbox", False)
        out["cap_usd"] = cfg.get("cap_usd", DEFAULT_CAP_USD)
        out["client_ip_on_record"] = cfg.get("client_ip", "")
        out["registrant_email"] = cfg.get("contact", {}).get("EmailAddress", "")
        out["monthly_spend_usd"] = round(monthly_spend_usd(), 2)
        # Live balance pull (best-effort — IP/auth issues should not block status).
        try:
            b = cmd_get_balance(cfg)
            out["available_balance"] = b["available_balance"]
            out["balance_currency"] = b["currency"]
        except Exception as e:
            out["available_balance"] = None
            out["balance_error"] = str(e)
    try:
        out["current_public_ip"] = detect_public_ip()
    except Exception as e:
        out["current_public_ip"] = None
        out["ip_detect_error"] = str(e)
    print(json.dumps(out, indent=2))


def check(args) -> None:
    cfg = load_config()
    info = total_cost(cfg, args.domain, years=args.years)
    cap = cfg.get("cap_usd", DEFAULT_CAP_USD)
    info["cap_usd"] = cap
    info["over_cap"] = bool(info.get("total_usd") and info["total_usd"] > cap)
    info["sandbox"] = cfg.get("sandbox", False)

    # If unavailable, run the obvious next diagnostic: do we already own it?
    # This saves a round-trip and turns a stub answer into a real one.
    info["owned_by_us"] = False
    info["owned_detail"] = None
    if not info["available"]:
        try:
            for d in cmd_list_my_domains(cfg):
                if (d.get("name") or "").lower() == args.domain.lower():
                    info["owned_by_us"] = True
                    info["owned_detail"] = d
                    break
        except NamecheapError:
            # Ownership check is best-effort; don't fail the primary check on it.
            pass

    if args.json:
        print(json.dumps(info, indent=2))
        return

    if not info["available"]:
        if info["owned_by_us"]:
            d = info["owned_detail"]
            print(f"{args.domain}: NOT AVAILABLE — you own it "
                  f"(created {d['created']}, expires {d['expires']})")
        else:
            print(f"{args.domain}: NOT AVAILABLE (someone else owns it)")
        return
    flag = " [PREMIUM]" if info["is_premium"] else ""
    print(f"{args.domain}: AVAILABLE{flag}")
    print(f"  Total: ${info['total_usd']:.2f} USD ({info['breakdown']})")
    if info["over_cap"]:
        print(f"  ⚠ Exceeds cap of ${cap:.2f}")


def buy(args) -> None:
    cfg = load_config()
    cap = cfg.get("cap_usd", DEFAULT_CAP_USD)

    # Re-check availability + price right before the purchase (no stale data).
    info = total_cost(cfg, args.domain, years=args.years)
    if not info["available"]:
        if args.json:
            print(json.dumps({"ok": False, "reason": "not_available", "domain": args.domain}))
            sys.exit(1)
        sys.exit(f"{args.domain} is not available.")

    # Preflight: balance check. Fail fast with a clear message instead of
    # letting Namecheap return INSUFFICIENTFUNDS after the confirmation flow.
    try:
        bal = cmd_get_balance(cfg)
        if bal["available_balance"] < info["total_usd"]:
            shortfall = info["total_usd"] - bal["available_balance"]
            msg = (f"Insufficient Namecheap balance: ${bal['available_balance']:.2f} "
                   f"available, ${info['total_usd']:.2f} required (short ${shortfall:.2f}). "
                   f"Top up at https://ap.www.namecheap.com/Profile/Funds/Add — note that "
                   f"the API spends from balance, not your card on file.")
            if args.json:
                print(json.dumps({
                    "ok": False, "reason": "insufficient_balance",
                    "available_balance": bal["available_balance"],
                    "required": info["total_usd"], "shortfall": shortfall,
                    "topup_url": "https://ap.www.namecheap.com/Profile/Funds/Add",
                }, indent=2))
                sys.exit(1)
            sys.exit(msg)
    except NamecheapError as e:
        # Balance check is best-effort; if it fails (e.g. IP issue), let the
        # actual register call fail with whatever error the user actually needs.
        print(f"  ⚠ Could not verify balance pre-flight: {e}", file=sys.stderr)

    over_cap = info["total_usd"] > cap

    # Confirmation: either Claude already confirmed in chat (--confirmed)
    # or we fall back to the TTY prompt for direct CLI use.
    if not args.confirmed:
        if not confirm_purchase(
            domain=args.domain, total_usd=info["total_usd"], cap_usd=cap,
            years=args.years, sandbox=cfg.get("sandbox", False),
            breakdown=info["breakdown"],
            registrant_email=cfg["contact"]["EmailAddress"],
            monthly_spend=monthly_spend_usd(),
            over_cap=over_cap,
        ):
            sys.exit("Aborted by user.")

    result = cmd_register(cfg, args.domain, args.years)
    log_entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "domain": result["domain"],
        "price_usd": result["charged_amount_usd"] or info["total_usd"],
        "years": args.years,
        "sandbox": cfg.get("sandbox", False),
        "transaction_id": result["transaction_id"],
        "registered": result["registered"],
    }
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(PURCHASES_PATH, "a") as f:
        f.write(json.dumps(log_entry) + "\n")

    if args.json:
        print(json.dumps({"ok": result["registered"], **log_entry}, indent=2))
        if not result["registered"]:
            sys.exit(1)
        return

    if not result["registered"]:
        sys.exit("Namecheap reported registration did NOT complete. Check dashboard.")
    print(f"\n✓ Registered {args.domain} for {args.years}yr "
          f"(${log_entry['price_usd']:.2f}, txn {result['transaction_id']})")


def log(args) -> None:
    if not PURCHASES_PATH.exists():
        if args.json:
            print("[]")
        else:
            print("No purchases yet.")
        return
    entries = []
    with open(PURCHASES_PATH) as f:
        for line in f:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if args.json:
        print(json.dumps(entries, indent=2))
        return
    for e in entries:
        tag = " [sandbox]" if e.get("sandbox") else ""
        print(f"{e['ts']}  {e['domain']:<30} ${e['price_usd']:>7.2f}  "
              f"({e['years']}yr){tag}")


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(prog="domain_buyer")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Report config state + current public IP (JSON)")
    p_status.set_defaults(fn=status)

    p_addr = sub.add_parser("addresses", help="List registrant profiles saved on Namecheap account")
    p_addr.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_addr.set_defaults(fn=addresses)

    p_mine = sub.add_parser("mine", help="List every domain on this Namecheap account")
    p_mine.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_mine.set_defaults(fn=mine)

    p_bal = sub.add_parser("balance", help="Show Namecheap prepaid balance (what the API spends from)")
    p_bal.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_bal.set_defaults(fn=balance)

    p_check = sub.add_parser("check", help="Check availability + price (no spending)")
    p_check.add_argument("domain")
    p_check.add_argument("--years", type=int, default=1)
    p_check.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_check.set_defaults(fn=check)

    p_buy = sub.add_parser("buy", help="Register the domain")
    p_buy.add_argument("domain")
    p_buy.add_argument("--years", type=int, default=1)
    p_buy.add_argument("--confirmed", action="store_true",
                       help="Skip TTY prompt — caller (Claude) confirmed in chat")
    p_buy.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_buy.set_defaults(fn=buy)

    p_log = sub.add_parser("log", help="Show purchase history")
    p_log.add_argument("--json", action="store_true", help="Output JSON for machine parsing")
    p_log.set_defaults(fn=log)

    args = p.parse_args()
    try:
        args.fn(args)
    except NamecheapError as e:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(e)}))
            sys.exit(1)
        sys.exit(f"Namecheap error: {e}")


if __name__ == "__main__":
    main()
