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
  Freelancer.com award), BidPilot alerts you, plans the work with milestones and a checklist, sets
  the deadline and drafts your first message to the client. That message always waits for your
  approval in **Messages**. Telegram reminds you 3 days and 1 day before the deadline and the day
  before each milestone. If BidPilot missed a hire, open the proposal in **Projects** and choose
  **I was hired for this**.
- **Follow-ups** (*Settings → Follow-ups*, off by default): when a client goes quiet for 3 days after
  your last message, Claude writes one short, friendly follow-up, never more than one per
  conversation, and skips it if the conversation shows the door is closed. It can wait for your OK
  or go automatically. Workana only allows messages in conversations the client started, so this
  only happens there.

![Won projects](docs/wins.png)

## Scam protection

Claude checks every project post and every client message for scam signs:
- moving the conversation or the payment outside Workana (WhatsApp, Telegram, email, "pay you
  directly"), which Workana forbids and can't protect;
- asking you to pay anything (fees, deposits, training, equipment);
- pay per like, review or "simple task" (task scams);
- requests for your crypto wallet, seed phrase, documents, selfies, bank details or account;
- "test projects" that ask you to download, install or run their app or repository before a contract,
  a known way to plant malware on developers' computers.

Contact details or messaging handles in a post always count, even if Claude misses them.
Building something that uses WhatsApp, Telegram, crypto or payments is ordinary work and doesn't count.

What happens (*Settings → Scam protection*):
- **Likely and possible scams** that match your profile get a proposal that waits in Review for you,
  even in auto mode, with the reasons at the top. Nothing is sent, so no connect is spent unless you send it.
  Choose *Skip them* to skip either (a likely scam is then skipped from the Telegram post alone, without
  opening the page).
- **Client messages** with scam signs always wait for you. BidPilot suggests a polite reply that keeps
  everything on Workana. It never replies on its own, never opens their links or files, and never
  follows up in that conversation.
- You get a Telegram alert with the reasons. **Projects → Possible scams** lists everything caught.
  If you agree it's a scam, report it on Workana.

## Staying safe

BidPilot pauses itself and tells you on Telegram (with a screenshot) when:
- a page shows a **captcha** or a "prove you're human" check,
- Workana shows a **warning about your account** (restricted, suspended, unusual activity, too many
  requests),
- **several errors happen in a row** (5 by default),
- optionally, **15 proposals in a row got no answer** (it always alerts; pausing is your choice).

Today shows why it paused and what to do, then you press **Start**. A security check (Cloudflare's
*Just a moment…* page with **Verify you are human**) works differently. BidPilot first gives it about
20 seconds, because it often passes by itself. If it needs you, click it in BidPilot's window, which stays
open for this: BidPilot notices, and carries on by itself with the project it stopped on. The check is
shown to BidPilot's own browser, so passing it in your Chrome doesn't help. If you work with the window
turned off, use *Job sources → Workana login → Log in again* and pass the check in the window that
opens, then press Start. If checks keep coming back, or won't pass in BidPilot's window, Workana is
noticing automated browsing: slow BidPilot down (for example, check messages less often) rather than
pushing through.

The checks only look at the page title, alert banners and challenge frames, never at a project's
description, so a project *about* captchas doesn't stop anything.

## Other sites

### Freelancer.com (official API)

No browser and no page reading: BidPilot uses Freelancer.com's official API to search projects,
read the client's record, place bids and see when you're awarded.

1. On Freelancer.com's developer site (developers.freelancer.com), create an app and get an access
   token with permission to place bids.
2. Save it in **Keys & security → Freelancer.com access token** (encrypted like your other keys).
3. In **Job sources → Freelancer.com**, turn it on, enter search words (like `python llm`), and press
   **Test the connection**.

Your mode, filters, client check, quality check and bid budget apply as on Workana. Bid amounts are
in the project's currency (Claude sees the conversion). When a client awards you, accept the award
on Freelancer.com; BidPilot puts the project in Won projects with a first message to copy. Messages
on Freelancer.com aren't answered automatically.

### 99Freelas (experimental)

Works through the browser like Workana: turn it on in **Job sources → 99Freelas**, log in with the
button there, and paste your 99Freelas search links. 99Freelas links in the Telegram feed are picked
up too. It was built without access to the real site, so start in dry run and check the first
drafts. 99Freelas's terms may not allow automated proposals; that's your call.

## Running in Docker (optional)

The normal way is to run BidPilot on your own computer, which costs nothing extra. Docker is only
for leaving it running on an always-on machine (a home server, a NAS). The interface is still only
reachable from that machine (`127.0.0.1`).

Docker has no screen, so the Workana login window can't open there. Set everything up on your
computer first, then move your files:

1. On your computer: `python -m bot ui`, finish setup, log in to Workana (and 99Freelas), connect
   Telegram.
2. Quit BidPilot. Create a `data` folder next to `docker-compose.yml` and copy these files into it:
   `vault.json`, `session.enc`, `config.yaml`, `profile.md` (and `data.sqlite3` to keep your history).
3. Set your time zone and start it:
   ```bash
   TZ=Europe/Berlin docker compose up -d --build     # use your own time zone
   ```
4. Open **http://127.0.0.1:8787** on that machine and unlock it. It's a new device, so it asks for
   a 2FA code.

When Workana asks to log in again, log in on your computer and copy the new `session.enc` into
`data`. Your keys stay encrypted in `data/vault.json`; nothing secret is put into the image. The
container runs the browser headless and as an ordinary user.

## Security

| What | Where | Protection |
|---|---|---|
| API keys and tokens | `vault.json` | AES-256-GCM; key from your master password via scrypt (128 MB, ~0.5 s per guess) |
| Telegram login, 2FA secret, recovery-code hashes, trusted computers | `vault.json` | same as above |
| Workana (and 99Freelas) login cookies | `session.enc` | AES-256-GCM with the vault's key |
| Freelancer.com access token | `vault.json` | same as API keys |

**When you're asked for what**

| | Master password | 2FA code |
|---|---|---|
| Open BidPilot on a trusted computer | yes | no (unless you turn on *Ask for a 2FA code on every start*) |
| Open BidPilot on a new computer | yes | yes, then it offers to trust that computer |
| View or change keys, Telegram login, security settings | already in | yes, a fresh code (unlocks for 5 minutes) |

**The web interface:**
- It only listens on `127.0.0.1`, so other devices on your network can't reach it. (In Docker it
  listens inside the container, and `docker-compose.yml` publishes it on `127.0.0.1` only.)
- Requests from other websites are refused.
- The session ends after 30 minutes idle.
- 5 wrong passwords or codes in a row lock it briefly.
- Text from job posts is never treated as code.

Use **Lock** in the sidebar when you step away, and **Quit BidPilot** to stop everything.

**Moving to a new computer:** copy the whole folder (including `vault.json` and `session.enc`),
install as in step 1, run `python -m bot ui`, and log in with your password **and** a 2FA code.
Copying the folder never copies "trusted computer" status.

**Lost your phone?** Use a recovery code where the 2FA code is asked, then
*Keys & security → Move to a new phone*.

**Forgot the master password?** It can't be recovered: that's what keeps a stolen copy useless.
Delete `vault.json` and `session.enc`, start again, re-enter your keys and log in again.

**Good to know**
- The encryption is what protects your keys if someone copies the files, so use a strong, unique
  master password. The 2FA check is enforced by the app: it stops someone who knows your password
  from using it on another computer, but adds nothing to copied files on its own.
- Not encrypted (no keys in them): `config.yaml`, `profile.md`, `data.sqlite3` (projects,
  proposals, results, won projects, portfolio) and `screenshots/`.
- Back up `vault.json` together with your recovery codes.

## Terminal commands

The interface does everything, but you can also use the terminal:

```
python -m bot ui               open the web interface (add --port 8788 or --no-browser)
python -m bot setup            first-time setup in the terminal instead of the browser
python -m bot keys             keys, password, 2FA, trusted computers (menu)
python -m bot login            log in to Workana in a browser window
python -m bot feed ...         show | set <link> | on | off | login | logout | test
python -m bot test <job-url>   check one project and fill the form, never sends
python -m bot messages test    preview replies to your latest client messages, never sends
python -m bot once             one pass: job feed, searches, applying, messages
python -m bot run              keep running in the terminal, without the interface
python -m bot status           counts of projects by status
python -m bot results [days]   answers and hires for your proposals, by kind of work, speed, price…
python -m bot digest           send the morning summary to Telegram now
```

Only one copy of BidPilot can run at a time (the interface or `run`), so a proposal is never sent
twice. On Windows, use PowerShell or Windows Terminal (in Git Bash, hidden password typing doesn't
work).

## Files

- `bot/web.py` + `bot/ui/`: the web interface (local server and page)
- `bot/engine.py`: the worker: job queue, matching, drafting, sending, messages
- `bot/feed.py`: the Telegram job feed (link parsing, reading posts, finding Workana links)
- `bot/workana.py`: the browser: reads project pages, fills and sends the proposal form
- `bot/llm.py`: Claude prompts: pre-screen, scoring (with client facts), proposal writing, the
  quality check, replies, kickoff plans, follow-ups
- `bot/pricing.py`: price suggestions and the near-copy check
- `bot/results.py`: the Results page numbers and the "what works" examples
- `bot/freelancer.py`: Freelancer.com through its official API
- `bot/sites.py`, `bot/safety.py`: site profiles (Workana, 99Freelas) and warning-sign detection
- `bot/connects.py`: reading your Workana connects and deciding which projects get one
- `bot/scam.py`: scam signs in posts and client messages
- `bot/resume.py`: reading a resume file (PDF, Word .docx, text) for the profile import
- `connector/`: BidPilot Connector, the browser extension for using your own browser (its login, or all of
  BidPilot's Workana work in a background tab)
- `bot/bridge.py`: BidPilot's steps in your browser, through the connector
- `bot/page.js`: what BidPilot runs in Workana's pages, in either browser (`connector/page.js` is a copy)
- `bot/humanizer.py`: optional rewording, with a keyword/number safety check
- `bot/style.py`: the writing style Claude follows (tone, writing level, length, your own writing)
- `bot/vault.py`, `bot/security.py`: encryption, 2FA, trusted computers, terminal menus
- `vault.json`, `session.enc`: your encrypted keys and logins
- `data.sqlite3`: every project seen, its score, status, the exact text sent, answers and hires,
  won projects and your portfolio
- `Dockerfile`, `docker-compose.yml`, `docker/`: optional, see *Running in Docker*

## Troubleshooting

- **Job feed says "isn't a member":** open the channel link in Telegram and join, then press Start.
- **Posts arrive but no jobs are found:** click **Test the channel**. If the posts have short
  links, add that domain under *Follow links from*.
- **"Workana asked to log in":** log in again from the Today page. The bot pauses until then.
- **"No proposal text box found":** the project is closed, you're out of bids, or Workana changed
  the page. Use *Check a link* in dry run and look at the screenshot.
- **Preview replies finds no conversations:** Workana's inbox links may look different. Open a
  conversation, note its address, and adjust *Settings → Replies to clients → Advanced → Conversation
  link pattern*.
- **"Couldn't find the Send button":** if Enter sends messages in Workana's chat, turn on *Press
  Enter to send* in the same place.
- **"Wrong or expired code":** set your phone's date and time to automatic and use the newest code.
- **Port in use:** `python -m bot ui --port 8788`.
- **BidPilot paused itself:** Today says why (security check, account warning, repeated errors,
  no answers) and what to do. For a security check, click it in BidPilot's own window (see
  *Staying safe*): BidPilot carries on by itself.
- **A proposal waits in Review in auto mode:** the check before sending found a problem it couldn't
  fix; the reasons are at the top of the draft.
- **"Couldn't find your connects":** open the Workana page that shows *Available connects*, copy its
  address into *Settings → Workana connects and plan → Your rules → Workana pages*, or use **Enter
  them myself**.
- **A good project is held "to save connects":** its draft waits in Review and the note says why
  (today's share used, extras only for strong matches, no connects left). Send it if you want; or lower the
  scores in *Settings → Workana connects and plan*, or turn off the plan to use only your own numbers.
- **BidPilot skipped a project you want:** open it in Projects and click **Write a proposal**.
- **Freelancer.com: "didn't accept the access token":** create a new token with permission to place
  bids and save it again in Keys & security.

## Be aware

Workana can suspend bids or close accounts that break its Terms of Use, and automated bidding may
count. The same goes for 99Freelas; Freelancer.com offers its API for this, but its rules on bids
still apply. Keep the daily limit modest, start in dry run, then approve, and read what goes out under
your name. Telegram allows reading your own chats through its API. Don't use the account for bulk
actions. Claude is told to claim only what's in your profile, so keep it accurate.
