# BidPilot: your freelance bid bot

BidPilot watches the **Workana_BigStar** Telegram channel (or any job channel you choose) for new
Workana projects, and can also search Freelancer.com and 99Freelas. Claude checks each project and
its client against your profile, and for good matches BidPilot fills in the proposal form, with a
tailored proposal, a sensible price and answers to the client's questions, checks it, and sends it
(or waits for your OK). It answers your clients, notices when you're hired, plans the work and
reminds you of deadlines. Everything runs on your own computer, and you control it from a web page
that only your computer can open.

```
Telegram channel ─► new post ─► Workana link found ─► Claude pre-screens the post
                                                            │ looks good
           sent / waiting in Review  ◄─ fill the form ◄─ Claude reads the project page and writes
           your phone (optional)     ◄─ client messages, Workana emails
```

![Today](docs/today.png)

## 1. Install (once)

Python 3.10 or newer is needed.

```bash
cd workana-bot
python -m venv .venv
# macOS / Linux
source .venv/bin/activate
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
python -m playwright install chromium
```

## 2. Start BidPilot

```bash
python -m bot ui
```

Your browser opens **http://127.0.0.1:8787**. The first time, a short setup runs there:

1. **Master password.** It encrypts your keys and logins. It can't be recovered, so pick
   something memorable (4 or 5 random words work well).
2. **Authenticator app.** Scan the QR code with Google Authenticator, Microsoft Authenticator,
   Authy or 1Password.
3. **Keys.** Your Anthropic API key, plus the Telegram API ID and hash (see below). You can skip
   any of them and add them later.
4. **Recovery codes.** Save them. Each works once instead of a 2FA code if you lose your phone.

After that, the **Today** page shows a short checklist of anything still missing.

## 3. Finish the checklist

| Item | Where | What to do |
|---|---|---|
| Claude API key | Keys & security | Paste your Anthropic key (starts with `sk-ant-`). |
| Your browser | Today → Connect | BidPilot works in the browser where you're logged in to Workana, through BidPilot Connector (below), and uses the login there. Opening BidPilot in that browser connects it. (Only if you choose a window of BidPilot's own does it need its own Workana login: Job sources → Workana login.) |
| Telegram job feed | Job sources → Telegram account | See below. |
| Your profile | Profile | Replace the `<!-- … -->` placeholders with your real skills, projects, links and rates. Claude only claims what's written here. **Import from Workana** or **Import from a resume** (PDF, Word .docx or text) fills them in and lists your portfolio: you review the result (and pick the portfolio items) before anything is saved. |
| Humanizer (optional) | Settings → Humanizer | **Add key** and paste your humanizer API key (a 2FA code is asked, like for every key). A HumanizeAI.pro key (`hai_live_…`) is all it needs: saving it turns the humanizer on for proposals and replies. **Test the humanizer** sends one sample paragraph (one request of your credits). Another service: set its endpoint and fields under *Another service*. |
| Prompts (optional) | Settings → Prompts | Your **Proposal prompt** and **Reply prompt**: how Claude writes proposals and replies. They start as BidPilot's own; edit them, or **Use BidPilot's prompt** to go back. **See the full prompt** shows everything Claude reads, with a sample project. |
| Writing style (optional) | Settings → Writing style | Tone, writing level, length, and **Custom style** (150 to 1,200 words of your own writing): how Claude writes. See below. |
| Claude models (optional) | Settings → Claude | The model and thinking effort for writing and for checking. By default Sonnet 5.5 writes and Haiku 5.5 checks, without thinking first. See below. |

### BidPilot Connector: use the Workana login in your own browser

If you're already logged in to Workana in Chrome, Edge or Brave, the connector lets BidPilot use that, so
you never log in twice. It's a small extension in the `connector` folder of BidPilot. Add it once:

1. Go to `chrome://extensions` (Edge: `edge://extensions`) and turn on **Developer mode**.
2. Click **Load unpacked** and choose the `connector` folder inside your BidPilot folder.
3. Reload the BidPilot page. **Use this browser** now appears in *Import from Workana* and in the Workana login.

How it works: BidPilot opens a Workana tab in your browser with a one-time code in the address
(`…#bidpilot=…`, valid 15 minutes, usable once). The connector acts only on such a tab, and only talks to
BidPilot on this computer. For your profile, it reads the page and sends it. For your login, it asks you to
click **Send to BidPilot** first, then hands over your Workana cookies. Cloudflare's check cookies stay in
your browser, because they only work there. BidPilot then tries the login in its own browser: if Workana
doesn't accept it, BidPilot keeps the login it had and tells you.

If Workana asks you to log in in that tab first, log in there: the connector carries on by itself afterwards.

### BidPilot works in your browser

BidPilot doesn't open a browser of its own: it does its Workana work in your browser, where you're already
logged in to Workana.

1. Add BidPilot Connector (above). If you added it before, click its reload button on `chrome://extensions`:
   version 1.1.0 or later is needed, and 1.2.0 types messages like a person (an older one puts each message in
   at once).
2. Open BidPilot in that browser. It connects by itself (or click **Connect** on Today, or **Connect this
   browser** in *Settings → Browser*).

BidPilot then opens each project in a new background tab of that browser, reads it, fills in the proposal
there (and sends it, in Approve or Auto mode), and closes the tab when it's done. Checking messages, replies
and reading your connects go the same way. Keep that browser open while BidPilot works. If it's closed,
BidPilot pauses and carries on by itself once the browser is back. If Workana shows a security check there,
BidPilot brings its tab to the front for you to pass it, then carries on.

**Your Workana login.** BidPilot uses the login of the connected browser; it doesn't need one of its own. When
you connect a browser, BidPilot checks the Workana login there (it opens your inbox in a background tab). If
Workana asks to log in, BidPilot pauses: log in to Workana in that browser and press **Start** (it checks the
login first), or connect the browser where you are logged in, and it carries on by itself. To move BidPilot
to another browser, add BidPilot Connector there, open BidPilot in it and click **Connect this browser**
(*Settings → Browser*); the browser connected before stops working for BidPilot.

What the connector may do: open Workana and 99Freelas pages in BidPilot's own tab, read them, fill in the
fields BidPilot asks for, and click what BidPilot asks it to click. It only talks to BidPilot on this computer,
with a key it got when you clicked **Connect this browser** (BidPilot keeps only a hash of it). Connecting
another browser, or **Disconnect**, ends it. Workana still sees automated activity from your account, so keep
the daily limits modest.

On a computer where you don't keep a browser open, BidPilot can use a browser window of its own instead:
*Settings → Browser → Where BidPilot opens Workana → A browser window of BidPilot's own*. Workana's
Cloudflare check often stops that window, though.

### Connecting the Telegram job feed

A normal Telegram bot can't read a channel it doesn't own, so BidPilot reads the channel the way
you do: with your own Telegram account, through Telegram's official API.

1. Go to <https://my.telegram.org>, log in with your phone number, open **API development tools**
   and create an app (any name). Copy **App api_id** and **App api_hash**.
2. In **Job sources → Telegram account**, paste them, enter your phone number, then the code
   Telegram sends to your Telegram app (and your Telegram password if you use two-step
   verification).
3. Check that the channel link is right (default: `https://t.me/+aLgjHsvGQDo5ODVh`) and click
   **Test the channel**. You'll see the last posts and the Workana links found in each.

You must be a member of the channel. BidPilot shows up in Telegram under *Settings → Devices* as
"BidPilot", and you can end that session there at any time.

**Changing the channel** works in the interface (*Job sources → Channel link*) or the terminal:

```bash
python -m bot feed set https://t.me/+NEWLINK   # or @channelname, or a chat id
python -m bot feed show
python -m bot feed off        # / on
python -m bot feed test       # show the last posts and the links found
```

If the posts use short links (bit.ly and the like) instead of direct Workana links, add that
domain under *More feed options → Follow links from*.

## 4. Daily use

Press **Start** on the Today page. Jobs move across three bays:

- **Incoming:** new jobs from the channel, being checked.
- **Needs you:** drafts waiting for your decision, and anything that failed.
- **Sent today:** proposals sent, with your daily limit.

Choose how much BidPilot does on its own in **Settings → How proposals are sent**:

| Mode | What happens |
|---|---|
| Dry run (default) | Fills the form and shows you the draft. Never sends. |
| Approve | Drafts wait in **Review**: edit anything, then **Send proposal** (Ctrl+Enter). |
| Auto | Sends matching proposals by itself, within your daily limit, with random pauses. |

Start with dry run, move to approve once the drafts look right, then auto.

### Which projects get a proposal

Every project that scores at least your **Minimum match score** gets a proposal written. BidPilot sends
it by itself (in auto mode) only if the project's **safety score** reaches your **safety level** and no
other check flags it (the budget, the bids already, your connects plan, Scam protection). Otherwise the
draft waits for you in Review, with the reasons at the top. You decide, and **Send proposal** if you want it.

**The safety score** is worked out by fixed rules, so you can see exactly why a project got its number.
Each project starts at 100, and BidPilot takes off points (you can change them):

| Found | Points off |
|---|---|
| Red flag Claude rates *minor* (tight but doable deadline, budget a bit low, missing details) | 5 |
| Red flag Claude rates *moderate* (vague scope, budget well below the work, hard deadline, scope that will grow) | 15 |
| Red flag Claude rates *serious* (unpaid work beyond a short sample, against the rules or the law, work you don't want, a fraction of the budget, abusive tone) | 35 |
| Each client check the client fails (*Check the client first*) | 15 |

Scam signs aren't counted in the safety score: *Scam protection* decides about them, whatever the level.

The **safety level** (0–100%, default 70) is the lowest safety score that may go out by itself: at 100
only projects where nothing was found; at 0 every match, whatever its red flags. At 70, a moderate red
flag plus a failed client check (100 − 15 − 15 = 70) still goes out; one serious red flag (65) waits for
you. Each project shows its score and every point taken off, in **Projects** and on Telegram.

Only these skip a project: a score below your minimum, a language you don't answer in, a word you
excluded, or a project that's closed. To change it, *Settings → Which projects match*:
- **Minimum match score:** the one number that skips projects.
- **Safety level**, and **How the safety score is worked out** (the points).
- **Matches below your safety level, or flagged by a check:** *Write the proposal and hold it for me*
  (default), or *Skip them*.
- **Flag budgets below / Flag projects with more than this many bids**, and *Check the client first*.
- *Scam protection*: likely and possible scams are held for you by default, whatever the safety level;
  choose *Skip them* for either.

**Your call, always:** on any project BidPilot skipped, open it in **Projects** and click **Write a
proposal**. BidPilot writes it whatever its checks say, and it waits for you in Review with the reasons
