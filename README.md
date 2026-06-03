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
it wouldn't have picked it. The same works from **Check a link** and, for a skipped possible scam, from
the Telegram alert (**Write it anyway**).

Other things you can do:
- **Check a link:** paste a project link (Workana, Freelancer.com or 99Freelas): **Write a proposal**
  (whatever the checks say; it waits for you), or **Check it** (by your rules and mode).
- **Projects:** every job BidPilot looked at, with Claude's reasoning and the exact text sent.
- **Pre-screen:** Claude first reads the Telegram post itself and skips clear mismatches without
  opening Workana. That means fewer page visits, which also looks more natural.
- **Alerts on your phone (optional):** create your own bot with @BotFather, save its token in
  Keys & security and your chat id in Settings. You'll get alerts plus Send / Skip buttons, and a
  morning summary.
- **Results, Won projects, Portfolio:** see below.

![Review](docs/review.png)

### Your prompts

**Settings → Prompts** has two prompts, both shown with BidPilot's own text until you change them:

- **Proposal prompt**: how Claude writes every proposal (opening, what to mention, length, closing, pricing).
  The quality check follows it too, so it doesn't flag what your prompt asks for.
- **Reply prompt**: how Claude answers clients' messages. The first message after you're hired and follow-ups keep
  their own instructions.

BidPilot always adds what it needs around your prompt: your profile, the project (or the conversation), the form,
the language, your Writing style, and fixed rules: only facts from your profile; follow the client's instructions;
fill the form correctly; in replies, keep price and scope as in your proposal, nothing outside Workana, no
commitments, and the scam check. Where your prompt disagrees with those rules, the rules win. **See the full prompt**
shows exactly what Claude reads (with a sample project, your prompt highlighted), before you save.

### Claude models, thinking and writing style

**Settings → Claude** has two choices, each with a model and a thinking effort:

- **Writing proposals and replies** (also your profile import and the connects plan). Default: Claude Sonnet 5.5.
- **Checking projects and messages**: runs on every project and every client message. Default: Claude Haiku 5.5.

| Model | Price per million tokens (in / out), December 2026 | Speed |
|---|---|---|
| Claude Fable 5.2 | $8 / $40 | Moderate |
| Claude Opus 5.5 | $4 / $20 | Moderate |
| Claude Sonnet 5.5 | $2 / $10 | Fast |
| Claude Haiku 5.5 | $0.10 / $0.50 (prompts up to 100,000 tokens) | Fastest |

**Another model** takes any Claude model ID your key can use (for example `claude-opus-5`).

**Thinking effort** is Anthropic's effort setting: **Off**, Low, Medium, High, Extra high (`xhigh`), Max.

- **Off** (the default) answers without thinking first: the quickest and cheapest, which is how BidPilot
  always worked. Opus 5.5 and Fable 5.2 always think, so for them Off leaves them at their own level
  (Medium for Opus 5.5, High for Fable 5.2), and the menu says so.
- **Low to Max** let Claude think before it answers, more at each level. Thinking can make proposals better on
  hard projects, and it costs time and tokens. Medium is a good first step up for writing; Extra high and Max are
  made for long coding work and rarely pay off for proposals.
- If a model doesn't take a level, BidPilot uses the closest one it takes (and notes it in the log).

**Settings → Writing style** has the options of HumanizeAI.pro's website: **Tone** (Standard, Academic, Simple,
Flowing, Informal, Formal), **Writing level** (Default, Easy to read, Fairly easy, Fairly difficult, Very
difficult), **Length** (As usual, Shorten, Expand) and **Custom style**: paste 150 to 1,200 words of your own
writing (proposals or messages you wrote yourself), and Claude matches how you write, never copying your sentences.
HumanizeAI.pro's API takes only the text (its docs say it works like the website's "ultra" run), so these can't be
sent to it: Claude writes this way, and the humanizer, if it's on, then rewords the result. A client's own request
about length, tone or format always comes first.

### Using your computer while it works

BidPilot works in its own browser, separate from yours, and controls it directly rather than
through your mouse and keyboard. You can keep working, use your own Chrome, even use Workana.

- **Its window:** leave it open behind your other windows (a minimized browser can pause its
  pages on some systems), and don't type in it. If you close it, BidPilot opens a new one with
  your login and carries on. For no window at all, turn off *Settings → Browser → Show
  the browser window while working*. If Workana then starts showing captchas, BidPilot pauses and
  tells you; turn the window back on.
- **Keep it running:** leave the terminal where you ran `python -m bot ui` open (minimized is
  fine). Closing the BidPilot page, or being signed out of it after 30 idle minutes, doesn't stop
  it. **Quit BidPilot** or closing the terminal does.
- **Keep the computer awake:** nothing happens while it sleeps. When it wakes, BidPilot carries
  on and picks up job posts from the last 3 hours (*On start, look back*). It works during your
  active hours only (8:00 to 23:00 unless you change it in *Settings → Pace and limits*).
- **Using Workana yourself:** fine, it's a separate login. After sending proposals yourself,
  press *Read from Workana now* so the connect count stays right. If you answer a client
  yourself, BidPilot sees it before sending its own reply and drops its reply.

## Replies to clients

When a client writes to you on Workana, BidPilot reads the conversation and the proposal you sent
for that project. Claude writes the reply, the humanizer rewords it, and BidPilot posts it in the
Workana chat.

**Languages** (*Settings → Replies to clients*):
- **Your languages:** the languages you write in, for example Portuguese and English.
- **Reply language:**
  - *Match the client:* a client writing in one of your languages gets a reply in that language;
    any other language gets your main language (English by default).
  - *Always one language:* every reply is in the language you choose.
- **When a client asks for a specific language** ("can we continue in Portuguese?"), BidPilot
  switches to it and remembers it for that conversation.
  - By default it only switches to one of your languages. If a client asks for another, the reply
    stays in your main language and politely says which languages you work in.
  - Choose *Always switch* to follow any request.
- **One conversation:** on the Messages page, each conversation has its own reply-language picker.
  Use it to change the language for that conversation or set it back to automatic.

| Reply mode | What happens |
|---|---|
| Off | You're only told about new client messages. |
| Approve first | Each reply is drafted. Send it from **Messages**, or with the Send button on Telegram. |
| Automatic (default) | It replies by itself after a short random wait (2 to 8 minutes). |

**Typing like a person** (on by default): every message BidPilot sends in the chat (replies, the first message
after you're hired, follow-ups) is typed into Workana's message box a few letters at a time, at your typing speed
(70 words a minute by default), with short pauses after punctuation and the odd longer one, then sent. At 70, a
reply takes from about half a minute to two minutes to type; a long one is typed faster, so none takes more than
about 2½ minutes. The dashboard shows "Typing a message to …" meanwhile.
Change it in *Settings → Replies to clients*. If the whole message isn't in the box after typing, BidPilot puts
it in at once before sending, so what's sent is always exactly the reply; if the conversation page itself changed
meanwhile, nothing is sent and the message waits in **Messages**. Whether the client sees you typing depends on
Workana's chat: either way, the reply arrives after about the time it took to type.

**Safeguards, always on:**
- Replies never include contact details or links outside Workana (Workana forbids it). They never
  change your price or deadline, and never accept a contract, a payment or a call time. A message
  that needs any of that becomes a draft in **Messages** with the reason, and you decide.
- Before sending, BidPilot reads the conversation again. If the client wrote again, it drafts a new
  reply. If you already answered yourself, it sends nothing.
- It never replies twice to the same message, and allows at most 3 automatic replies per
  conversation per day, so it can't get into an endless exchange with a client's auto-responder.
- If the humanizer changes the reply's language or drops a price or name, Claude's original is used.
- The first time it runs, it only takes note of your existing conversations and answers new
  messages from then on.

![Messages](docs/messages.png)

**Try it first:** *Messages → Preview replies* (or `python -m bot messages test`) drafts replies for
your latest conversations, types each one into Workana to check the page, takes a screenshot,
then deletes the text. Nothing is sent.

## Winning more

Every project goes through these steps before a proposal is sent. All of them are in **Settings**.

| Step | What it does |
|---|---|
| **Client check** | Claude reads what the page shows about the client: rating, reviews, verified payment, earlier projects, hire rate. Skip clients rated below 4.0 (default), and optionally unverified, brand-new or rarely-hiring ones. Facts the page doesn't show never count against a client. |
| **Pricing** | A price suggestion for Claude: where to land in the client's budget (learned from what got answers, or lower end / middle / upper end), what the work is worth at your hourly rate (Claude estimates the hours), your minimum price, and how crowded the project is. It never goes above the client's budget. |
| **Portfolio** | Add your best work on the **Portfolio** page, or bring in your Workana portfolio with **Import from Workana**. Claude picks the one or two items that fit each project and mentions them briefly. Links stay out unless you allow them (Workana forbids outside links). |
| **Learning** | Claude sees up to two of your earlier proposals that got an answer (same kind of work and language first) as examples of what works. |
| **Quality check** | A second, low-cost Claude pass reads the proposal like a demanding client: every question answered, nothing invented, specific, right language and price, no contact details. Problems get one rewrite. If problems remain, the proposal waits in **Review**, even in auto mode, with the reasons. |
| **No near-copies** | Proposals are compared with what you sent in the last 30 days. A near-copy is rewritten once, or waits for you. |

The **Results** page shows what happened to your proposals: how many got an answer and how many got
you hired, week by week, and broken down by kind of work, how fast you bid, where your price sat in
the budget, where the job came from, site and language. When a group clearly does better or worse
than average, it says so in a sentence. Answers are counted by reading your Workana messages, so
keep **Replies to clients** on (approve first is fine). Freelancer.com counts awards (hires).

![Results](docs/results.png)

## Workana connects and the plan

One proposal costs one connect. Weekly connects renew every Monday and unused ones are lost; extra
connects don't expire while your plan is active, and Workana only uses them once your weekly ones
are gone. So BidPilot spends them like this (*Settings → Workana connects and plan*):

| Connects | Used for |
|---|---|
| Weekly, Monday to Saturday | Good matches (70+ by default), spread over the week: about a day's share each day. Once today's share is used, only strong matches until tomorrow. |
| Weekly, the last 36 hours before Monday | Connects that would be lost go to weaker matches too (55+), but only if the project has 15 bids or fewer. |
| Extra (they don't come back) | Strong matches only (85+), at most 15 a week; the last 20 are kept for exceptional matches (92+). |

**Reading your account.** Every few hours BidPilot opens your Workana pages and reads the panel
with your level and connects (weekly left, extra, renewal, level, ranking), in English, Portuguese or
Spanish. If Workana changes its wording, Claude reads the panel instead, and it checks your current
plan about once a week. If neither finds the numbers, BidPilot tells you once a day and keeps the last
reading. You can also enter the numbers yourself in the same section (**Enter them myself**), or paste
the address of the page that shows them. Between readings, BidPilot counts every proposal it sends:
weekly first, then extra.

**The plan (autopilot).** About once a day, and after Monday's renewal, Claude looks at your connects,
how many projects of each score arrived this week, and which proposals got answers by score, kind
of work and number of competing bids. It then adjusts the scores in the table: for example, a kind of
work that never gets answers needs a higher score. The plan, its reasons and Claude's advice show
on Today, in Settings and in the morning summary. It always stays within your limits (it never goes
below your lowest score, 50 by default) and it never changes your send mode or daily limit. Turn it
off to use only your own numbers.

![Connects and plan](docs/connects.png)

## Saving time

- **Bids on other sites** (*Settings → Bids on other sites*): for sites with a monthly number of
  proposals, like Freelancer.com: BidPilot spreads them over the month and keeps a reserve (20% by
  default) for great matches. When the proposal form shows how many bids you have left, that number
  wins.
- **Morning summary** (*Settings → Alerts*): at 08:30 your alert bot sends yesterday's proposals,
  answers and hires, possible scams caught, what waits for you, deadlines, your connects and the
  plan. **Send one now** tries it.
- **Won projects:** when a client hires you (a notice in the Workana conversation, or a
