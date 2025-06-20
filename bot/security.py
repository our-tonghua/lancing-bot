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
