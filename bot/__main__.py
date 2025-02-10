"""BidPilot: Workana bid bot.

  python -m bot ui               open the web interface (recommended way to use the bot)
  python -m bot setup            first time, in the terminal: master password, 2FA, keys
  python -m bot keys             view, add or change keys; password, 2FA, trusted computers
  python -m bot login            open a browser window and log in to Workana once
  python -m bot feed ...         Telegram job feed: show | set <link> | on | off | login | logout | test
  python -m bot test <job-url>   evaluate + draft + fill one project, never sends
  python -m bot messages test    draft replies for your latest client conversations, never sends
  python -m bot once             one pass: job feed, searches, applying, messages
  python -m bot run              keep running in the terminal (no web interface)
  python -m bot status           counts of projects by status
  python -m bot results [days]   answers and hires for your proposals (default: last 90 days)
  python -m bot digest           send the morning summary to Telegram now
"""
import argparse
import getpass
import json
import logging
import sys
import time

from . import security
from .config import Config, load_raw
from .engine import Bot, RingLog, Runner, instance_lock, start_feed
from .store import Store
from .workana import Workana, migrate_old_profile

log = logging.getLogger("bot")


def unlock_and_config(args, purpose="run"):
    cfg = Config(args.config)                  # config errors show up before you type the password
    vault = security.unlock(purpose)
    cfg.apply_secrets(vault.secrets, strict=False)  # keys stay in memory only
    old_login = migrate_old_profile(cfg.channel)
    if old_login and not vault.load_session():
        vault.save_session(old_login)
    return cfg, vault


def feed_command(args):
    action = args.arg or "show"
    if action not in ("show", "set", "on", "off", "login", "logout", "test"):
        sys.exit("Use: python -m bot feed show | set <link> | on | off | login | logout | test")
    raw = load_raw(args.config)
    jf = raw["job_feed"]
    if action == "show":
        print(f"Job feed: {'on' if jf.get('enabled') else 'off'}\nSource:   {jf.get('source') or '(none)'}\n"
              f"Checks every {jf.get('check_seconds')} s; looks back {jf.get('catch_up_hours')} h on start; "
              f"pre-screen {'on' if jf.get('prescreen') else 'off'}")
        return
    if action in ("set", "on", "off"):
        security.unlock("run")
        if action == "set":
            from .feed import parse_source
            if not args.value:
                sys.exit("Use: python -m bot feed set https://t.me/+xxxx")
            try:
                parse_source(args.value)
            except ValueError as e:
                sys.exit(str(e))
            jf["source"] = args.value.strip()
            jf["enabled"] = True
        else:
            jf["enabled"] = action == "on"
        Config.save(args.config, raw)
        print(f"Saved. Job feed {'on' if jf['enabled'] else 'off'}: {jf.get('source')}\n"
              "Restart the bot if it's running.")
        return

    # login / logout / test talk to Telegram
    from .feed import FeedService
    cfg, vault = unlock_and_config(args, "manage" if action in ("login", "logout") else "run")
    feed = FeedService(vault, Store(), lambda: cfg.job_feed, lambda job: None)
    try:
        if action == "login":
            s = vault.secrets
            if not (s.get("telegram_api_id") and s.get("telegram_api_hash")):
                print("You need a Telegram API ID and hash (free): log in at https://my.telegram.org, open "
