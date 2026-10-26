"""Interactive security flows: first-time setup, unlocking, and the keys & security menu.

  password            needed every time the app starts
  2FA code            needed to open the keys menu, and to start the app on a computer
                      that isn't trusted yet (or on every start, if you turn that on)
  recovery code       works once instead of a 2FA code if you lose your phone
"""
import getpass
import os
import re
import time

import pyotp

from .vault import KEY_HINTS, KNOWN_KEYS, Vault, WrongPassword, new_recovery_codes

SITE_TOKENS = ("freelancer_oauth_token",)

MAX_TRIES = 5
IDLE_LOCK_SECONDS = 600
WEAK = {"password1234", "123456789012", "qwertyuiopas", "workanabot123", "passwordpassword"}
CHECKS = {
    "anthropic_api_key": (lambda v: v.startswith("sk-ant-"), "Anthropic keys normally start with sk-ant-"),
    "telegram_api_id": (lambda v: v.isdigit(), "The Telegram API ID is a number (from my.telegram.org)"),
    "telegram_bot_token": (lambda v: re.fullmatch(r"\d+:[\w-]{30,}", v) is not None,
                           "Telegram bot tokens look like 123456789:AAE..."),
}


# ---------- small helpers ----------
def ask_yes(prompt, default=False):
    a = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not a else a in ("y", "yes")


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def mask(value: str) -> str:
    if not value:
        return "not set"
    if len(value) <= 12:
        return "set (" + "•" * 6 + ")"
    return f"set ({value[:6]}…{value[-4:]})"


def password_problem(p):
    """Why a new master password isn't acceptable, or None."""
    if len(p) < 12:
        return "Use at least 12 characters."
    if p.lower() in WEAK or len(set(p)) < 6:
        return "Too easy to guess. Try another."
    return None


def new_password():
    print("Choose a master password: at least 12 characters. A phrase of 4-5 random words is strong "
          "and easy to remember.\nThere is no way to recover it. If you forget it, delete vault.json "
          "and session.enc, run setup again and re-enter your keys.")
    while True:
        p1 = getpass.getpass("New master password: ")
        problem = password_problem(p1)
        if problem:
            print(problem)
            continue
        if getpass.getpass("Type it again: ") != p1:
            print("They don't match. Try again.")
            continue
        return p1


def show_totp(secret):
    uri = pyotp.TOTP(secret).provisioning_uri(name="workana-bot", issuer_name="BidPilot")
    print("\nOpen your authenticator app (Google Authenticator, Microsoft Authenticator, Authy, 1Password...)")
    print("and scan this QR code:\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=2)
        qr.add_data(uri)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        print("(This terminal can't draw the QR code. Use the setup key below.)")
    print("\nCan't scan it? Choose 'Enter a setup key' in the app and type this key (time-based):")
    print("   " + " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)) + "\n")


def enroll_totp():
    secret = pyotp.random_base32()
    show_totp(secret)
    totp = pyotp.TOTP(secret)
    for _ in range(MAX_TRIES):
        code = input("Enter the 6-digit code the app shows now: ").strip().replace(" ", "")
        if totp.verify(code, valid_window=1):
            clear_screen()  # don't leave the 2FA key in the terminal
            print("2FA is set up.")
            return secret
        print("That code doesn't match. Use the newest code, and check your phone's clock is automatic.")
    raise SystemExit("2FA setup cancelled. Nothing was saved.")


def show_recovery_codes(codes):
    print("\nRecovery codes. Each one works ONCE instead of a 2FA code, if you lose your phone.")
    print("Store them in a password manager or on paper. They won't be shown again.\n")
    for c in codes:
        print("    " + c)
    input("\nPress Enter once you've saved them (the screen will be cleared)... ")
    clear_screen()


def ask_key(name, label):
    while True:
        hint = KEY_HINTS.get(name)
        value = getpass.getpass(f"{label}{' (' + hint + ')' if hint else ''}. Typing is hidden; Enter to skip: ").strip()
        if not value:
            return ""
        check = CHECKS.get(name)
        if check and not check[0](value):
            print(check[1] + ".")
            if not ask_yes("Save it anyway?"):
                continue
        return value


def ask_2fa(vault: Vault):
    for _ in range(MAX_TRIES):
        code = input("2FA code from your authenticator app (or a recovery code): ")
        ok, msg = vault.check_2fa(code)
        if msg:
            print(msg)
        if ok:
            return
        time.sleep(1)
    raise SystemExit("Too many wrong codes.")


# ---------- flows ----------
def setup():
    if Vault.exists():
        raise SystemExit("A vault already exists. Use `python -m bot keys` to change keys or security settings.\n"
                         "To start over completely, delete vault.json and session.enc first.")
    clear_screen()
    print("Workana bot setup\n=================\n"
          "Your keys, tokens and Workana login will be stored encrypted, unlocked by a master password,\n"
          "with 2FA from an authenticator app for managing keys and for any new computer.\n")
    print("Step 1 of 3: master password\n")
    password = new_password()
    print("\nStep 2 of 3: two-factor authentication")
    totp_secret = enroll_totp()
    codes = new_recovery_codes()
    print("Creating the encrypted vault...")
    vault = Vault.create(password, totp_secret, codes)
    show_recovery_codes(codes)

    print("Step 3 of 3: keys and tokens. Skip any you don't have yet; add them later with "
          "`python -m bot keys`.\n")
    for name, label in KNOWN_KEYS.items():
        if name in SITE_TOKENS:   # only for other sites: added later, when you turn them on
            continue
        value = ask_key(name, label)
        if value:
            vault.set_secret(name, value)
    if ask_yes("\nTrust this computer, so the bot starts here with just your password?", True):
        vault.trust_this_device()
    print("\nDone. Next: `python -m bot login` to log in to Workana.")


def unlock(purpose="run") -> Vault:
    """purpose='run': password, plus 2FA on an untrusted computer (or always, if that setting is on).
    purpose='manage': password and 2FA every time."""
    if not Vault.exists():
        raise SystemExit("No vault yet. Run first: python -m bot setup")
    vault = None
    for attempt in range(MAX_TRIES):
        try:
            vault = Vault.unlock(getpass.getpass("Master password: "))
            break
        except WrongPassword:
            print("Wrong password.")
            time.sleep(1 + attempt)
    if vault is None:
        raise SystemExit("Too many wrong passwords.")

    trusted = vault.is_trusted_device()
    if purpose == "manage" or not trusted or vault.data["settings"].get("require_2fa_every_start"):
        if not trusted:
            print("This computer isn't trusted yet, so a 2FA code is needed.")
        ask_2fa(vault)
        if not trusted and ask_yes("Trust this computer, so next time only the password is needed here?"):
            vault.trust_this_device()
            trusted = True
    if trusted:
        vault.touch_device()
    return vault


def _pick_key(vault, allow_new=False):
    names = list(KNOWN_KEYS) + [n for n in vault.secrets if n not in KNOWN_KEYS]
    for i, n in enumerate(names, 1):
        print(f"  {i}. {KNOWN_KEYS.get(n, n):<48} {mask(vault.secrets.get(n, ''))}")
    if allow_new:
        print(f"  {len(names) + 1}. Another key (you name it)")
    a = input("Number (Enter to cancel): ").strip()
    if not a.isdigit():
        return None
    i = int(a)
    if 1 <= i <= len(names):
        return names[i - 1]
    if allow_new and i == len(names) + 1:
        name = re.sub(r"[^a-z0-9_]", "_", input("Name for the key (e.g. openai_api_key): ").strip().lower())
        return name or None
    return None


def keys_menu():
    vault = unlock("manage")
    last = time.time()
    while True:
        s = vault.data["settings"]
        print(f"""
Keys and security
  1. List keys and tokens
  2. Show a key
  3. Add or change a key
  4. Delete a key
  5. Change master password
  6. Move 2FA to a new phone / authenticator
  7. New recovery codes ({len(vault.data['recovery_hashes'])} left)
  8. Trusted computers ({len(vault.data['trusted_devices'])})
  9. Require 2FA on every start: {'ON' if s.get('require_2fa_every_start') else 'off (only on new computers)'}
 10. Log out of Workana (delete the saved login)
  0. Exit""")
        choice = input("Choose: ").strip()
        if time.time() - last > IDLE_LOCK_SECONDS:
            raise SystemExit("Locked after 10 minutes without activity. Run `python -m bot keys` again.")
        last = time.time()

        if choice in ("0", "q", ""):
            return
        if choice == "1":
            for n in list(KNOWN_KEYS) + [n for n in vault.secrets if n not in KNOWN_KEYS]:
                print(f"  {KNOWN_KEYS.get(n, n):<48} {mask(vault.secrets.get(n, ''))}")
        elif choice == "2":
            name = _pick_key(vault)
            if name and vault.secrets.get(name):
                print(f"\n{name}: {vault.secrets[name]}\n(Clear your terminal when you're done.)")
            elif name:
                print("That key isn't set.")
        elif choice == "3":
            name = _pick_key(vault, allow_new=True)
            if name:
                value = ask_key(name, KNOWN_KEYS.get(name, name))
                if value:
                    vault.set_secret(name, value)
                    print("Saved. Restart the bot if it's running so it uses the new value.")
        elif choice == "4":
            name = _pick_key(vault)
            if name and name in vault.secrets and ask_yes(f"Delete {name}?"):
                vault.delete_secret(name)
                print("Deleted.")
        elif choice == "5":
            try:
                check = Vault.unlock(getpass.getpass("Current master password: "))
            except WrongPassword:
                print("Wrong password.")
                continue
            if not check.same_key(vault):
                print("That password opens a different vault.")
                continue
            vault.change_password(new_password())
            print("Master password changed.")
        elif choice == "6":
            print("Set up the new authenticator. The old one stops working once this succeeds.")
            vault.set_totp(enroll_totp())
            if ask_yes("Also create new recovery codes?", True):
                codes = new_recovery_codes()
                vault.set_recovery_codes(codes)
                show_recovery_codes(codes)
        elif choice == "7":
            if ask_yes("Create 8 new recovery codes? The old ones stop working."):
                codes = new_recovery_codes()
                vault.set_recovery_codes(codes)
                show_recovery_codes(codes)
        elif choice == "8":
            mine = vault.this_device_id()
            devices = vault.data["trusted_devices"]
            if not devices:
                print("No trusted computers. Every start needs a 2FA code.")
            for i, d in enumerate(devices, 1):
                here = "  <- this computer" if d["id"] == mine else ""
                print(f"  {i}. {d['name']}  added {d['added'][:10]}, last used {d['last_used'][:16]}{here}")
            a = input("Number to remove (Enter to keep all): ").strip()
            if a.isdigit() and 1 <= int(a) <= len(devices):
                vault.remove_device(devices[int(a) - 1]["id"])
                print("Removed. That computer will need a 2FA code next time.")
        elif choice == "9":
            on = not s.get("require_2fa_every_start")
            vault.set_setting("require_2fa_every_start", on)
            print("2FA will be asked on every start." if on else "2FA will only be asked on new computers.")
        elif choice == "10":
            if ask_yes("Delete the saved Workana login? You'll need `python -m bot login` again."):
                vault.clear_session()
                print("Workana login deleted.")
        else:
            print("Choose a number from the list.")

