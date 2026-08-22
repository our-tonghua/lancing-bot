"""Scam signs in project posts and client messages.

Claude judges the risk (it reads the whole post); these patterns are hints it gets, plus the few signs reliable
enough on their own: contact details or messaging links in a post (Workana forbids sharing them, and scammers use
them to move people off the platform, where Workana can't protect the payment).
"""
import re

RISKS = ("none", "low", "medium", "high")

HINTS = [
    ("off_platform", re.compile(
        r"\b(contact|message|text|call|reach|add|write|talk to|chat with)\b.{0,25}\b(me|us)\b.{0,25}\b(on|via|at|in)\b.{0,12}"
        r"\b(whats\s?app|telegram|skype|discord|signal|wechat|gmail)\b|"
        r"\b(chama|chame|fale|fala|contate|me add|adicione|escreva|me liga|manda)\w*\b.{0,30}\b(whats|zap|wpp|telegram|skype|discord)\b|"
        r"\b(escr[ií]beme|cont[aá]ctame|háblame|hablame|agr[eé]game)\b.{0,30}\b(whats|telegram|skype|discord)\b|"
        r"\b(let'?s|we can|can we|vamos|podemos|sigamos|seguimos|continue|continuar|continuemos|move|mudar|pasar|passar)\b"
        r".{0,25}\b(on|in|to|no|na|en|pelo|por|para|al)\b.{0,6}\b(whats\s?app|zap|telegram|skype|discord|signal|gmail|e-?mail)\b", re.I),
     "asks to talk outside Workana"),
    ("fee", re.compile(
        r"\b(registration|training|activation|membership|application|onboarding|starter)\s+(fee|cost|kit)\b|"
        r"\bpay\b.{0,20}\b(a|an|the|small)?\s*(fee|deposit)\b|\bdeposit\b.{0,15}\b(first|before|to start)\b|"
        r"\btaxa\s+de\s+(inscri[cç][aã]o|cadastro|ativa[cç][aã]o|treinamento|ades[aã]o)\b|\bpague\b.{0,20}\btaxa\b|"
        r"\btarifa\s+de\s+(inscripci[oó]n|registro|activaci[oó]n)\b|\bpaga\b.{0,20}\b(cuota|dep[oó]sito)\b", re.I),
     "asks the freelancer to pay"),
    ("task_scam", re.compile(
        r"\b(like|follow|subscribe|review|rate|curtir|seguir|avaliar|calificar|dar like)\w*\b.{0,30}\b(per|por|each|cada)\b"
        r".{0,15}\b(task|tarefa|tarea|like|review|avalia[cç][aã]o|video|v[ií]deo)\b|"
        r"\b(simple|easy|f[aá]ceis|simples|sencillas)\s+(tasks|tarefas|tareas)\b.{0,40}\b(earn|ganhe|gana|ganhar)\b", re.I),
     "pays per like, review or 'simple task' (a classic task scam)"),
    ("crypto", re.compile(
        r"\b(your|sua|seu|tu)\b.{0,12}\b(seed phrase|private key|recovery phrase|frase de (recupera[cç][aã]o|semente|recuperaci[oó]n))\b|"
        r"\bconnect (your|ur) (crypto )?wallet\b|\bconect[ea] (sua|tu) carteira\b", re.I),
     "asks for your crypto wallet or keys"),
    ("run_their_code", re.compile(
        r"\b(download|install|instale|baixe|descarga|descargue|instala)\w*\b.{0,30}\b(our|nosso|nossa|nuestra|nuestro|the|this|esse|este)\b"
        r".{0,20}\b(app|software|program|programa|anydesk|teamviewer|extension|extens[aã]o|extensi[oó]n|tool)\b|"
        r"\b(clone|download|baixe)\b.{0,40}\b(repo|repository|reposit[oó]rio|project|projeto)\b.{0,60}\b(run|execute|start|rode|execute|npm|yarn)\b|"
        r"\btest (task|project)\b.{0,60}\b(npm install|yarn|run (it|the code) locally)\b", re.I),
     "asks you to download, install or run their software or code"),
    ("personal_data", re.compile(
        r"\b(send|envie|envíe|manda|mande|share|compartilhe)\b.{0,30}\b(id card|passport|passaporte|pasaporte|cpf|rg|"
        r"driver'?s licen[cs]e|bank (account|details)|dados banc[aá]rios|datos bancarios|card number|n[uú]mero do cart[aã]o|selfie)\b", re.I),
     "asks for documents, a selfie or bank details"),
    ("account_use", re.compile(
        r"\b(rent|alugar|alquilar|buy|comprar|borrow|use|usar)\b.{0,12}\b(your|sua|seu|tu)\b.{0,12}\b(account|conta|cuenta)\b|"
        r"\bverified (accounts?|profiles?)\b.{0,30}\b(wanted|needed|buy|rent)\b", re.I),
     "wants to rent, buy or use your account"),
    ("money", re.compile(
        r"\breceive (payments|money|transfers|funds) (for|on behalf of)\b|\breceber (pagamentos|dinheiro|transfer[eê]ncias) (para|em nome)\b|"
        r"\brecibir (pagos|dinero|transferencias) (para|a nombre)\b|\bpay (you )?outside\b|\bpagamento por fora\b|\bpago por fuera\b", re.I),
     "moves money outside Workana or through you"),
]
CONTACT = [
    (re.compile(r"[\w.+-]+@(?!(?:example|exemplo|ejemplo|test|domain|empresa|company|acme)\.)[\w-]+\.[a-z]{2,}", re.I), "an email address"),
    (re.compile(r"(?<![\w/])\+?\d[\d\s().-]{8,}\d(?![\w/])"), "a phone number"),
    (re.compile(r"wa\.me/|t\.me/|chat\.whatsapp\.com|discord\.gg/|join\.skype", re.I), "a messaging link"),
    (re.compile(r"\b(whats\s?app|telegram|skype|discord)\b\s*[:#@]\s*\S{3,}|"
                r"\b(add|contact|message|text|write|dm|ping|reach|call|chama|chame|fale|escreva|adicione|agrega|"
                r"escr[ií]beme|cont[aá]ctame)\w*\b\s+(me|us|eu|nos)?\s*(on|at|via|no|en|em)?\s*(?<![\w.])@[A-Za-z_]\w{3,}", re.I),
     "a messaging handle"),
]


def hints(text):
    """Scam signs found by pattern: [(code, plain label)]."""
    t = text or ""
    out = [(code, label) for code, rx, label in HINTS if rx.search(t)]
    for rx, what in CONTACT:
        m = rx.search(t)
        if m and not (what == "a phone number" and len(re.sub(r"\D", "", m.group())) < 9):
            out.append(("contact", f"shares {what} (Workana forbids contact details)"))
            break
    return out


def floor_risk(found, in_message=False):
    """The lowest risk the patterns alone justify. Only signs that are hard to explain innocently: contact details,
    or a request for your wallet or keys; in a client's message, also an invitation to continue elsewhere.
    Everything else is a hint for Claude, who reads the context (a project that builds a fee system or a WhatsApp
    bot is ordinary work)."""
    codes = {c for c, _ in found}
    if codes & {"contact", "crypto"} or (in_message and "off_platform" in codes):
        return "medium"
    return "none"


def worst(*risks):
    known = [r for r in risks if r in RISKS]
    return max(known, key=RISKS.index) if known else "none"


GUIDE = """Scam check. Common scams on freelance sites, in projects and in client messages:
- high: asks to talk or pay outside the platform (WhatsApp, Telegram, email, "pay you directly"); asks the
  freelancer to pay anything (fees, deposits, training, equipment); pays per like, review or "simple task";
  asks for a crypto wallet, seed phrase or to "connect your wallet"; asks to download, install or run their app,
  repository or "test project" before a contract (malware aimed at developers); asks for ID documents, selfies,
  bank or card details, or logins; wants to rent, buy or use an account; asks to receive or move money for them;
  pay far above the market for trivial work.
- medium: vague, generic post that could fit any business, with urgency; brand-new client with no history plus
  other odd signs; unpaid "test" larger than a short sample; apply through an outside form or link.
- low: minor oddities only.
- none: a normal project or message.
Building something that USES WhatsApp, Telegram, crypto or payments is normal work, not a scam sign."""

