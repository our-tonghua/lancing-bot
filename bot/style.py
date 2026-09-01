"""How Claude writes your proposals and replies: tone, writing level, length, and your own style (samples of your
writing). These mirror HumanizeAI.pro's website options. Its API takes only the text (it runs like the website's
"ultra" mode), so BidPilot gives these to Claude instead, and the humanizer, if it's on, rewords the result."""

TONES = {
    "standard": "",
    "academic": "Tone: academic. Precise, well-organized sentences and exact terms; no slang, no contractions, "
                "no exclamation marks.",
    "simple": "Tone: simple. Plain everyday words and short sentences; no jargon (if a technical term is needed, "
              "explain it in a few words).",
    "flowing": "Tone: flowing. Connect the ideas with smooth transitions and vary the sentence length, so it reads as "
               "one natural piece rather than a list of points.",
    "informal": "Tone: informal. Relaxed and conversational, like a friendly chat between professionals; contractions "
                "are fine. Still polite.",
    "formal": "Tone: formal. Courteous and businesslike; no slang, no contractions, no exclamation marks, no emojis.",
}
# Flesch reading ease bands (in English; the same feel in other languages)
LEVELS = {
    "default": "",
    "easy": "Writing level: easy to read (Flesch reading ease about 80-90, or the same feel in other languages). "
            "Short sentences and everyday words.",
    "fairly_easy": "Writing level: fairly easy (Flesch reading ease about 70-80, or the same feel in other "
                   "languages). Mostly short sentences and common words.",
    "fairly_difficult": "Writing level: fairly difficult (Flesch reading ease about 50-60, or the same feel in other "
                        "languages). Longer sentences and specialized terms are fine.",
    "very_difficult": "Writing level: very difficult (Flesch reading ease below 30, or the same feel in other "
                      "languages). Dense, expert prose with specialized vocabulary.",
}
LENGTHS = {
    "auto": "",
    "shorter": "Length: shorter than the usual length these instructions give, about half to two thirds of it. Keep "
               "everything the client asked for; cut the rest.",
    "longer": "Length: longer than the usual length these instructions give, up to about one and a half times. Add "
              "useful detail (approach, steps, what the client gets), never filler.",
}
MIN_WORDS, MAX_WORDS = 150, 1200          # samples of your writing, as on HumanizeAI.pro's Custom style


def words(text):
    return len((text or "").split())


def style_block(ws):
    """The writing-style instructions for Claude, or "" when everything is left at its default."""
    ws = ws or {}
    lines = [x for x in (TONES.get(ws.get("tone"), ""), LEVELS.get(ws.get("level"), ""),
                         LENGTHS.get(ws.get("length"), "")) if x]
    samples = (ws.get("samples") or "").strip() if ws.get("custom") else ""
    if not lines and not samples:
        return ""
    out = ["<writing_style>", *lines]
    if samples:
        out += ["Write the way the freelancer writes. The samples below are their own writing: match their sentence "
                "length and rhythm, word choice, punctuation, how they open and close a message, and how direct or "
                "warm they are. Copy only the style: never reuse their sentences, and take facts only from the "
                "profile and the project.",
                f"<my_writing>\n{samples}\n</my_writing>"]
    out += ["If the client asks for a particular length, tone or format, the client's request comes first.",
            "</writing_style>"]
    return "\n".join(out)

