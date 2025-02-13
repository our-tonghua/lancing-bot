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
                      "'API development tools', create an app (any name), and copy the two values.")
                vault.set_secret("telegram_api_id", input("API ID: ").strip())
                vault.set_secret("telegram_api_hash", getpass.getpass("API hash (hidden): ").strip())
            feed.login_start(input("Your Telegram phone number (international format, e.g. +373...): "))
            step = feed.login_code(input("Code Telegram sent you (in the Telegram app): "))
            if step == "password_needed":
                feed.login_password(getpass.getpass("Your Telegram two-step verification password: "))
            print("Telegram connected. It shows in Telegram > Settings > Devices as 'BidPilot'.")
        elif action == "logout":
            feed.logout()
            print("Logged out of Telegram; the saved Telegram login was deleted.")
        else:
            res = feed.test(cfg.job_feed.get("source"), cfg.job_feed.get("follow_link_domains") or [])
            print(f"\nConnected to the {res['kind']} “{res['title']}”. Last {len(res['messages'])} posts:\n")
            for m in res["messages"]:
                print(f"- {m['date'][:16]}  {m['text'][:110].replace(chr(10), ' ')}")
                print(f"    Workana jobs found: {', '.join(m['jobs']) or 'none'}")
                if not m["jobs"] and m["other_links"]:
                    print(f"    Other links: {', '.join(m['other_links'][:3])}")
            if not any(m["jobs"] for m in res["messages"]):
                print("\nNo Workana job links found. If the posts use another link (a shortener or redirect),"
                      " add its domain to job_feed.follow_link_domains in config.yaml.")
    finally:
        feed.shutdown()


def main():
    ap = argparse.ArgumentParser(prog="python -m bot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["ui", "setup", "keys", "login", "feed", "messages", "test", "once", "run",
                                        "status", "results", "digest"])
    ap.add_argument("arg", nargs="?", help="job URL for test; action for feed")
    ap.add_argument("value", nargs="?", help="link for: feed set <link>")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--port", type=int, default=None, help="web interface port (default 8787)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the web interface automatically")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("telethon").setLevel(logging.WARNING)

    if args.command == "ui":
        lock = instance_lock()  # noqa: F841 (held while the app runs)
        ring = RingLog()
        logging.getLogger().addHandler(ring)
        from .web import serve
        serve(args.config, args.port, ring, open_browser=not args.no_browser)
        return
    if args.command == "setup":
        security.setup()
        return
    if args.command == "keys":
        security.keys_menu()
        return
    if args.command == "feed":
        feed_command(args)
        return
    if args.command == "status":
        security.unlock("run")
        print(Store().status_counts())
        return
    if args.command == "results":
        from .results import compute
        security.unlock("run")
        cfg = Config(args.config)
        r = compute(Store(), int(args.arg or 90), cfg.auto_reply.get("mode", "auto") != "off")
        t = r["total"]
        print(f"\nLast {r['days']} days: {t['sent']} sent · {t['replied']} answered ({t['reply_rate'] or 0}%) · "
              f"{t['hired']} hired ({t['hire_rate'] or 0}%)")
        if not r["tracking"]:
            print("(Replies to clients is off, so answers aren't tracked.)")
        for g in r["groups"]:
            if g["items"]:
                print(f"\n{g['label']}:")
                for i in g["items"]:
                    print(f"  {i['key']:<28} {i['reply_rate'] or 0:>3}% answered ({i['replied']}/{i['sent']}), {i['hired']} hired"
                          + ("" if i["enough"] else "  [few]"))
        for line in r["insights"]:
            print("\n* " + line)
        return

    lock = instance_lock()  # noqa: F841
    cfg, vault = unlock_and_config(args)
    if args.command == "login":
        w = Workana(cfg, vault.load_session())
        try:
            w.login()
            vault.save_session(w.session_state())
            print("Your Workana login is saved, encrypted, in session.enc.")
        finally:
            w.close()
        return

    if args.command == "messages":
        if args.arg != "test":
            sys.exit("Use: python -m bot messages test")
        bot = Bot(cfg, vault, Store())
        try:
            for r in bot.reply_cycle(preview=True, limit=int(args.value or 3)):
                print(f"\n{r['url']}")
                if r.get("action") == "preview":
                    print(f"  Reply in {r['language']} (NOT sent; screenshot in screenshots/reply-{r['id']}-preview.png):")
                    print("  " + r["reply"].replace("\n", "\n  "))
                else:
                    print(f"  No reply: {r.get('why')}")
        finally:
            bot.close_browser()
        return

    if args.command == "digest":
        bot = Bot(cfg, vault, Store())
        if not bot.tg.enabled:
            sys.exit("Connect your Telegram alert bot first (token in keys, chat id in Settings).")
        print(bot.digest_text())
        bot.send_digest(force=True)
        print("\nSent to Telegram.")
        return

    if args.command == "test":
        from .sites import SITES, WORKANA, detect
        if not args.arg:
            sys.exit("Usage: python -m bot test https://www.workana.com/job/<slug>  (or a 99Freelas project link)")
        found = detect(args.arg)
        site = SITES.get((found or {}).get("platform"), WORKANA)
        cfg.mode = "dry-run"
        bot = Bot(cfg, vault, Store())
        try:
            text, bid = bot.wk.read_project(args.arg, site)
            ev = bot.llm.evaluate(text, site=site.name)
            print(json.dumps(ev, indent=2, ensure_ascii=False))
            print("Filters:", bot.passes_filters(ev, text))
            if not bid:
                sys.exit("No bid button found on this project page.")
            form, draft = bot.prepare(text, bid, ev, site=site)
            print("\nForm fields:", json.dumps(form["fields"], indent=1, ensure_ascii=False))
            print("\nDraft:", json.dumps(draft, indent=2, ensure_ascii=False))
            print("\nScreenshot:", bot.wk.screenshot("test-filled"))
            input("Look at the filled form in the browser. Nothing was sent. Press Enter to close... ")
        finally:
            bot.close_browser()
        return

    if cfg.mode == "approve" and not (cfg.tg_token and cfg.tg_chat_id):
        print("Note: approve mode without Telegram: review drafts in the web interface (python -m bot ui).")
    runner = Runner(args.config, vault, Store())
    if runner.bot is None:
        sys.exit(runner.error)
    if runner.cfg.job_feed.get("enabled"):
        start_feed(runner)
    if args.command == "once":
        runner.run_once()
        if runner.feed:
            runner.feed.shutdown()
        print(runner.store.status_counts())
        return

    runner.bot.set_paused(False)
    runner.bot.tg.send(f"BidPilot started in {cfg.mode} mode.")
    print(f"BidPilot is running in {cfg.mode} mode. Press Ctrl+C to stop.")
    try:
        runner.run()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        runner.shutdown()
        runner._close_all()
        if runner.feed:
            runner.feed.shutdown()


if __name__ == "__main__":
    main()
