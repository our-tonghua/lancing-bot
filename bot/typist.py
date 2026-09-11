"""Typing a message into a Workana chat the way a person does: a few characters at a time, at your typing speed,
with short pauses after punctuation and line breaks and the odd longer one between thoughts. The plan is worked out
here, the same for your browser and BidPilot's own window; the browser then types it."""
import random

MAX_SECONDS = 150          # a long message is typed faster, so BidPilot isn't tied up longer than this
SPEEDS = (10, 400)         # words a minute you can set (a "word" is 5 characters, as typing speeds count)


def plan(text, wpm=70, rng=None, max_seconds=MAX_SECONDS):
    """[[chunk, wait_ms], ...]: wait wait_ms, then type chunk. The chunks add up to `text` exactly."""
    rng = rng or random.Random()
    try:
        wpm = float(wpm)
    except (TypeError, ValueError):
        wpm = 70.0
    wpm = max(SPEEDS[0], min(SPEEDS[1], wpm))
    per_char = 60000 / (wpm * 5)                 # milliseconds a character
    out, i, words, think = [], 0, 0, rng.randint(8, 15)
    while i < len(text):
        n = 1 if rng.random() < 0.55 else rng.choice((2, 2, 3))
        chunk = text[i:i + n]
        if "\n" in chunk and chunk != "\n":      # a line break is typed on its own
            chunk = chunk[:chunk.index("\n")] or "\n"
        wait = per_char * len(chunk) * rng.uniform(0.55, 1.45)
        prev = text[i - 1] if i else ""
        if prev in ".!?":
            wait += rng.uniform(250, 600)
        elif prev in ",;:":
            wait += rng.uniform(120, 320)
        elif prev == "\n":
            wait += rng.uniform(350, 900)
        if prev == " ":
            words += 1
            if words >= think:                   # a moment to think, every 8 to 15 words
                wait += rng.uniform(600, 1600)
                words, think = 0, rng.randint(8, 15)
        out.append([chunk, int(wait)])
        i += len(chunk)
    if out:
        out[0][1] = 0                            # it starts right away
    total = sum(w for _, w in out)
    if total > max_seconds * 1000:
        f = max_seconds * 1000 / total
        out = [[c, int(w * f)] for c, w in out]
    return out


def seconds(keys):
    """How long typing this plan takes."""
    return sum(w for _, w in keys) / 1000


CHANGED = ("The conversation page changed while BidPilot typed the message, so it wasn't sent. "
           "Check the conversation; the message waits in Messages.")


def same_page(a, b):
    """Still the same conversation: same site and path (a query or #part may change)."""
    from urllib.parse import urlsplit
    x, y = urlsplit(a or ""), urlsplit(b or "")
    return (x.netloc, x.path.rstrip("/")) == (y.netloc, y.path.rstrip("/"))


def same_words(typed, text):
    """The box holds the message (line breaks and spaces aside, which a page may change)."""
    return " ".join(str(typed or "").split()) == " ".join(str(text or "").split())

