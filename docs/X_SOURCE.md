# X (Twitter) as a scout source

Approved by Sai on 2026-12-10 (decision card 20261210_180953; plan from run 20261210_173046).

## What it does
- At the 06:00 scout run, `scripts/x_source.py` reads new posts from 20 watched X accounts
  through X's own API (pay as you go, about $10-20 a month; Sai's monthly limit at X is $25).
- Only posts that **link out** count. The scout follows the link to the **original article**
  (lab blog, paper, changelog, product page). The article is the candidate; the blog post is
  written from it and cites it. The post itself is never cited, quoted or stored.
- A news story or commentary link (TechCrunch, The Verge, simonwillison.net, ...) is opened
  and the lab's own page inside it is used. If there is none, the pick is kept and the card
  marks it "secondary source".
- Reposts are skipped. People's replies are skipped. A lab account's reply to its own post is
  read (labs often put the link there). A post quoting another uses the quoted post's link.
- The same article from a lab feed and from X becomes one pick with the X handles attached.
  Each watched account sharing it adds to the prefilter score (counted up to 3).
- Every candidate still goes through the same assessor + skeptic gate.

## Watched accounts (20)
Sai's original 7: @sundarpichai, @demishassabis, @sama, @GoogleDeepMind, @googledevs,
@OpenAIDevs, @OpenAI. Added: @koraykv, @OfficialLoganK, @GoogleAIStudio, @gdb, @AnthropicAI,
@claudeai, @huggingface, @AIatMeta, @MistralAI, @Alibaba_Qwen, @deepseek_ai, @NVIDIAAI, @simonw.
`SCOUT_X_ACCOUNTS=a,b,c` overrides the list. On the first run with a token each handle is
looked up once and pinned by its permanent X id (a later handle change cannot swap in someone
else); the morning card lists each handle with its real name and whether X verifies it.
`research_scout.py --x-accounts` does the same check on demand (about $0.20).

## Token
Read from `X_BEARER_TOKEN` in the environment, else that one key from
`~/.auracle/secrets.env`. The scout never puts it into its own environment, and it strips
`X_BEARER_TOKEN` from the environment of the gate's claude sessions, so they never see it. Save it on the server with (asks without echoing):

    read -rsp 'X token: ' T && sed -i '/^X_BEARER_TOKEN=/d' ~/.auracle/secrets.env && printf 'X_BEARER_TOKEN=%s\n' "$T" >> ~/.auracle/secrets.env && chmod 600 ~/.auracle/secrets.env && unset T && echo saved

## When X is not available
- **No token:** X is skipped silently; arXiv, Hugging Face and the lab feeds run as before.
- **X fails** (credit used up, monthly limit reached, token revoked, outage): X is skipped for
  that run and the morning card says so in one line. The next good run catches up, never more
  than 48 hours back (`SCOUT_X_LOOKBACK_H`); the card names a longer gap that was skipped.
- **Nothing is bought twice:** each account keeps a cursor (the newest post read) that is sent
  to X, and accounts read longest ago go first, so a run cut short by the read cap is finished
  by the next one.
- **Links that cannot be opened are dropped** (dead link, DNS failure, login wall). One
  exception: a lab's own page (openai.com and the like) that answers with a bot wall (HTTP
  403/429/503 or a challenge page) is kept, titled from X's link card or the URL, because the
  labs block scripts but the article is real.
- **Spend guard:** at most 250 posts read per run (`SCOUT_X_DAILY_CAP`), at most 40 links
  opened per run (`SCOUT_X_MAX_LINKS`). X's own monthly limit is the hard stop.
- **Time guard:** following links stops after 300 seconds (`SCOUT_X_FOLLOW_BUDGET_S`), and
  pages are parsed with bounded patterns on their first 256 KB, so a slow or hostile page
  cannot push the run past its 30-minute limit.

## What is stored
`.gen/scout/x_state.json` (gitignored, local to the server): pinned account ids with their
public handles and display names, a cursor and last read time per account, handles X did
not know (re-checked weekly), and post ids seen in the last 30 days (`SCOUT_X_RETAIN_DAYS`), so a post is never
picked twice. No post text. On the picks in Firestore: the X handles that shared the article.
A dry run (`--dry-run`) reads X for real but records nothing.

## The morning card
The bot holds a scout run's drafts and sends them together as ONE card headed by the run's
date and time, with Publish / Reject buttons per draft and the "via X: @..." line on picks X
found. Tapping a button redraws the card. To rewrite a caption, reply to the card with the
draft number and the new text (`2 New caption`). A draft still not ready 150 minutes after the
run (`SCOUT_DIGEST_WAIT_MIN`) arrives on its own card later; a failed draft keeps its own
Try again / Skip card.

## Switches (rollback)
- `SCOUT_X=0` (scout env) or `--no-x`: X off, free feeds only.
- `SCOUT_DIGEST=0` (bot env): back to one card per draft.
