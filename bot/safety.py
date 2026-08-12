"""Warning signs that should pause the bot: a captcha, or a message about your account.

Only the page title, alert/banner elements and challenge frames are checked, never a project's description, so
a job that mentions "captcha" or "unusual activity" doesn't stop anything."""
import re

from .pagejs import page_fn

CAPTCHA_FRAMES = re.compile(r"recaptcha|hcaptcha|challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha", re.I)
# Titles of challenge pages. A project titled "build a captcha solver" must not match, so the bare word only counts
# on a short page (challenge pages are short; project pages are long).
CHALLENGE_TITLE = re.compile(r"^\s*(just a moment|attention required|are you (a )?(robot|human)|não sou um robô|"
                             r"no soy un robot|verify (that )?you are (a )?human|verifique que você é humano|"
                             r"security check|verificação de segurança|access denied|acesso negado)", re.I)
CAPTCHA_WORD = re.compile(r"captcha|unusual traffic|tráfego incomum", re.I)
# Cloudflare's page in Spanish or Portuguese: the whole title, so a project called "Um momento especial" isn't one
MOMENT_TITLE = re.compile(r"^\s*(un|um) momento\s*(\.\.\.|…)?\s*$", re.I)
WARNING_TEXT = re.compile(
    r"(account|conta|cuenta|perfil|profile)\b[^.]{0,40}\b(suspended|suspensa|suspendida|suspenso|blocked|bloquead[ao]|"
    r"restricted|restrit[ao]|restringid[ao]|disabled|desativad[ao]|deshabilitad[ao])|unusual activity|"
    r"atividade (incomum|suspeita)|actividad (inusual|sospechosa)|too many requests|muitas (solicitações|requisições)|"
    r"demasiadas solicitudes|temporarily (blocked|restricted)|temporariamente bloquead[ao]|violat(ed|ion of) (our )?terms|"
    r"violação dos termos|violación de los términos", re.I)

PAGE_SIGNALS_JS = page_fn("signals")      # title, alerts, frames, Cloudflare's check (see page.js)


class AttentionNeeded(Exception):
    """The site shows something a person has to look at; the bot pauses."""

    def __init__(self, kind, detail, url=""):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail, self.url = kind, detail, url


def check(signals):
    """(kind, detail) for a warning sign in a page's signals, else None."""
    title = signals.get("title", "")
    frames = " ".join(signals.get("frames") or [])
    if signals.get("cf") or MOMENT_TITLE.search(title):
        return "captcha", "Cloudflare's “Verify you are human” check"
    if CAPTCHA_FRAMES.search(frames) and signals.get("length", 0) < 4000:
        return "captcha", "a captcha (\"prove you're human\") check"
    if CHALLENGE_TITLE.search(title) or (CAPTCHA_WORD.search(title) and signals.get("length", 0) < 1500):
        return "captcha", f"a verification page (“{title[:80]}”)"
    for text in [title] + list(signals.get("alerts") or []):
        m = WARNING_TEXT.search(text)
        if m:
            return "warning", f"a warning: “{text[:160]}”"
    return None

