"""BidPilot's page helpers (page.js) for page.evaluate in BidPilot's own browser. BidPilot Connector runs the same
file in your browser (connector/page.js is a copy of bot/page.js)."""
from pathlib import Path

PAGE_JS = Path(__file__).with_name("page.js").read_text(encoding="utf-8")


def page_fn(name):
    """A function for page.evaluate that runs BidPilotPage.<name>(arg); the helpers stay local to it, so nothing
    is added to the page."""
    return f"(arg) => {{\n{PAGE_JS}\nreturn BidPilotPage.{name}(arg);\n}}"

