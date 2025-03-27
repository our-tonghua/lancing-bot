import json
import logging
import re
from datetime import date

import anthropic

from .config import EFFORTS
from .scam import GUIDE as SCAM_GUIDE
from .style import style_block

log = logging.getLogger(__name__)

# Claude models that refuse a forced tool call (tool_choice "tool" or "any") with a 400. Anthropic's docs name
# Claude Sonnet 5.5 and Opus 5.5, and the Fable and Mythos models. Any other model that refuses is noted the
# first time it does.
NO_FORCED_TOOL = re.compile(r"claude-(?:sonnet|opus)-5-5|claude-fable|claude-mythos", re.I)
# On these, thinking "between_tools" turns off up-front thinking (the lowest setting): answers stay as quick
# and as cheap as before.
BETWEEN_TOOLS = re.compile(r"claude-sonnet-5-5", re.I)
# Thinking effort (Anthropic's effort and thinking docs). "off": no thinking before answering where the model allows
# it (a forced tool call, or thinking "between_tools" on Sonnet 5.5); models that always think (Opus 5.5, Fable,
# Mythos) stay at their own default level. low ... max: output_config.effort, with adaptive thinking, and the room
# to think on top of the answer (max_tokens is a hard limit on thinking plus the answer).
THINK_ROOM = {"low": 8000, "medium": 16000, "high": 24000, "xhigh": 48000, "max": 64000}
EFFORT_STEP_DOWN = {"max": "high", "xhigh": "high"}   # a model that refuses these gets "high"; other levels: none
# Models that always think: at "off" they think at their own default level, so they get that level's room
OWN_LEVEL = ((re.compile(r"claude-opus-5-5", re.I), "medium"), (re.compile(r"claude-(?:fable|mythos)", re.I), "high"))
MAX_OUTPUT = 64000      # BidPilot's cap on thinking plus answer (lowered for a model whose own limit is lower)
STREAM_ABOVE = 20000    # longer answers are streamed: the SDK asks for it when an answer may take over 10 minutes
STRICT_FORMATS = {"date", "date-time", "duration", "email", "hostname", "ipv4", "ipv6", "time", "uri", "uuid"}


def strict_schema(schema):
    """The schema in the form strict tool use accepts (the same steps as the Anthropic SDK's transform_schema):
    every object gets additionalProperties: false, and limits strict mode can't enforce (minimum, maximum,
    lengths...) move into the description, where the model still reads them."""
    s, out = dict(schema), {}
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(s.get(key), list):
            out["allOf" if key == "allOf" else "anyOf"] = [strict_schema(v) for v in s.pop(key)]
            break
    if isinstance(s.get("enum"), list) and s["enum"]:
        out["enum"] = list(s.pop("enum"))
    if "const" in s:
        out["const"] = s.pop("const")
    t = s.pop("type", None)
    if "enum" in out or "const" in out:
        t = None
    elif isinstance(t, list):                      # ["string", "null"] is written as anyOf in strict mode
        out["anyOf"] = [{"type": x} for x in t]
        t = None
    elif t is not None and "anyOf" not in out and "allOf" not in out:
        out["type"] = t
    for key in ("description", "title"):
        if key in s:
            out[key] = s.pop(key)
    if t == "object":
        out["properties"] = {k: strict_schema(v) for k, v in s.pop("properties", {}).items()}
        s.pop("additionalProperties", None)
        out["additionalProperties"] = False
        if "required" in s:
            out["required"] = list(s.pop("required"))
    elif t == "array":
        if "items" in s:
            out["items"] = strict_schema(s.pop("items"))
        if s.get("minItems") in (0, 1):
            out["minItems"] = s.pop("minItems")
    elif t == "string" and s.get("format") in STRICT_FORMATS:
        out["format"] = s.pop("format")
    if s:
        note = "{" + ", ".join(f"{k}: {v}" for k, v in s.items()) + "}"
        out["description"] = f"{out['description']}\n\n{note}" if out.get("description") else note
    return out


def canon(schema, value):
    """Strict mode may change the case of a listed value ("High" for "high"): put it back as the schema has it."""
    if isinstance(value, str) and isinstance(schema.get("enum"), list):
        return next((o for o in schema["enum"] if isinstance(o, str) and o.lower() == value.lower()), value)
    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        return {k: canon(schema["properties"].get(k) or {}, v) for k, v in value.items()}
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [canon(schema["items"], v) for v in value]
    return value

BASE_SYSTEM = """You help a freelance software engineer find and apply to projects on freelance sites (Workana,
Freelancer.com, 99Freelas) and talk with clients. The freelancer's profile is below. It is the only source of truth about their skills,
experience, rates and preferences. Never claim experience, clients, numbers or links
that are not in the profile."""

# How serious a red flag is: Claude rates each one by this guide, and BidPilot takes that many safety points off
# (Settings, Which projects match).
SEVERITIES = ("minor", "moderate", "serious")
RED_FLAG_GUIDE = """Red flags: problems with a project that aren't scam signs (the scam check covers those). Rate each one:
- serious: unpaid work beyond a short sample; work against the site's rules or the law (fake reviews or accounts,
  academic cheating, copying someone else's product, collecting personal data without consent); work the profile
  lists among projects the freelancer doesn't want; a budget that's a small fraction of the work (a full app for
  50 USD); an abusive or threatening tone.
- moderate: a vague scope with no clear deliverable; a budget well below what the work is worth; a deadline that's
