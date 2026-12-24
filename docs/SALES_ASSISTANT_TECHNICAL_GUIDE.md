# Sales Assistant: technical guide

For a developer who will read, change or debug the WhatsApp Sales Assistant. Written from the code as it is on 22 Dec 2026 (Phase 6, migration head `c3a7e1f9b2d4`). Every file, function and table named here exists. When the code and this guide disagree, the code wins: please fix the guide.

**How to read it.** Each section starts with the problem the code solves, then how it works, then where it lives. Section 3 is one message followed end to end; read it first, then jump to whatever you are changing.

**The running example.** Kanchi Silks, a saree shop in Kanchipuram, uses the Sales Assistant on its own WhatsApp number. Priya sees their Pongal poster, scans its QR code and writes "Hi, silk saree price? (PONGAL25)". Lakshmi owns the shop and uses the dashboard.

---

## Contents

1. Architecture: the processes and why there are several
2. Folders and files
3. One message, end to end (dry run)
4. The database schema
5. Routes, services and schemas
6. The webhook
7. The Redis queue and the worker
8. Concurrency, locking and idempotency
9. The saved-message decision engine
10. The AI: prompt, tool calling, the turn loop
11. Memory, and checking the AI's reply
12. Campaign attribution
13. Leads: extraction and qualification
14. Human takeover
15. Follow-ups and the scheduler
16. Broadcasts and who receives them
17. Meta templates: approval, mapping, validation
18. Media and S3
19. Multi-tenant security
20. Testing
21. Docker and deployment
22. Words used in this guide

---

## 1. Architecture: the processes and why there are several

**The problem.** Meta gives a webhook about 10 seconds to answer, or it assumes failure and sends the same message again. An AI answer can take 5–30 seconds. If the webhook waited for the AI, Priya's message would arrive two or three times and get two or three answers.

**The fix.** Split "receive" from "answer". The webhook only writes the message down and answers Meta at once. A separate worker process does the slow part.

```
  Priya's phone
       │  "Hi, silk saree price? (PONGAL25)"
       ▼
  Meta WhatsApp Cloud API
       │  POST /api/v1/webhooks/whatsapp   (signed with the app secret)
       ▼
┌──────────────────────┐   1. check signature        ┌────────────┐
│ API  (uvicorn,       │── 2. save message ─────────▶│ PostgreSQL │◀─────────┐
│ FastAPI, 2 workers)  │   3. ring the doorbell ──┐  │ (the truth)│          │
│ app/main.py          │   4. answer 200          │  └────────────┘          │
└──────────────────────┘                          ▼         ▲                │
        ▲  dashboard                      ┌──────────────┐  │                │
        │  (React)                        │ Redis        │  │                │
   Lakshmi's browser                      │ queue + locks│  │                │
                                          └──────┬───────┘  │                │
                                                 │ pop      │ claim, decide, │
                                                 ▼          │ record, send   │
                                   ┌──────────────────────────┐              │
                                   │ Sales worker(s)          │── AI ──▶ DeepSeek
                                   │ python -m app.sales_worker│── send ─▶ Meta
                                   └──────────────────────────┘              │
                                   ┌──────────────────────────┐              │
                                   │ Scheduler (exactly one)  │──────────────┘
                                   │ python -m app.scheduler  │  follow-ups, broadcasts,
                                   └──────────────────────────┘  template sync, reminders
```

| Process | Command | How many | Job |
|---|---|---|---|
| API | `uvicorn app.main:app` | 2 workers | Dashboard routes and the webhook. Never calls the AI for a real customer. |
| Sales worker | `python -m app.sales_worker` | 1 or more | Answers chats. Safe to run several. |
| Scheduler | `python -m app.scheduler` | **exactly 1** | Every minute: follow-ups and broadcasts (`run_sales_automation`), plus reminder jobs. Two would send everything twice. |

**Postgres is the truth. Redis is only a shortcut.** If Redis loses everything, nothing is lost: the worker's sweep finds waiting messages in Postgres within 30 seconds (`processor.sweep`).

## 2. Folders and files

```
Voice-Agent-backend/
├── app/
│   ├── main.py                     app, middleware, routers, /health
│   ├── sales_worker.py             the worker process (SalesWorker)
│   ├── scheduler.py                the scheduler process (SchedulerService)
│   ├── middleware/
│   │   ├── body_limit.py           413 for oversized requests (Phase 6)
│   │   └── login_limiter.py        429 after 10 wrong passwords (Phase 6)
│   ├── models/
│   │   ├── sales.py                contacts, chats, messages, catalogue, campaigns, leads…
│   │   └── sales_automation.py     templates, consent, follow-ups, broadcasts
│   ├── routes/
│   │   ├── whatsapp.py             the webhook (shared with reminders)
│   │   ├── sales.py                settings, presets, chats, Test chat (simulate)
│   │   ├── sales_catalog.py        offerings, knowledge, offers, media, saved messages
│   │   ├── sales_campaigns.py      campaigns, links, QR, analytics
│   │   ├── sales_inbox.py          inbox, takeover, leads, overview
│   │   └── sales_automation.py     templates, consent, follow-up rules, broadcasts
│   ├── schemas/sales.py            request and response shapes (pydantic)
│   └── services/sales/             all the logic; one file per idea
│       ├── inbound.py      write the webhook down          ├── decision.py  what to do with a message
│       ├── routing.py      which business owns a change     ├── ai.py        the AI's turn
│       ├── queue.py        Redis doorbell and chat lock     ├── tools.py     what the AI may look up
│       ├── processor.py    claim → decide → AI → record     ├── guard.py     check the AI's reply
│       ├── outbound.py     queue and deliver replies        ├── memory.py    what the AI remembers
│       ├── sender.py       the only code that calls Meta    ├── catalog.py   search offerings, answers
│       ├── workers.py      worker heartbeats                ├── pricing.py   prices worked out by code
│       ├── config.py       one business's settings          ├── leads.py     leads and qualification
│       ├── saved_messages.py  owner's messages and buttons  ├── inbox.py     takeover, manual reply
│       ├── campaigns.py    which door a customer came in    ├── notify.py    email the owner
│       ├── templates.py    Meta templates, filled           ├── consent.py   marketing consent
│       ├── automation.py   last-moment checks               ├── followups.py follow-up rules
│       ├── broadcasts.py   one template to many             ├── scope.py     real vs Test chat
│       ├── storage.py      local disk or S3                 ├── numbers.py   one number, one agent
│       └── presets/*.json  starter packs per industry
├── alembic/versions/       migrations (sales: d8f1a3c5e7b9 … c3a7e1f9b2d4)
├── scripts/production_check.py   settings check before a deploy
├── deploy/ec2/sales-worker.compose.yml
├── testenv.py              test safety guard; imported first by every test
├── run_tests.py            runs every suite (same as CI)
└── test_sales_*.py         9 sales suites
```

The dashboard is in `Voice-Agent-frontend/src`: `pages/Sales*Page.tsx`, `components/sales/`, `api/sales.ts`, `types/sales.ts`.

## 3. One message, end to end (dry run)

Priya writes "Hi, silk saree price? (PONGAL25)". Kanchi Silks has the AI on, a welcome message with three buttons, a campaign `PONGAL25`, and a Kanjivaram saree at ₹8,500 with a Pongal offer of 10%.

```
t=0.00s  Meta → POST /api/v1/webhooks/whatsapp
         routes/whatsapp.py: receive()
           matched_secrets()         body signed by Kanchi Silks' app secret? yes
           _split_changes()          phone_number_id belongs to Kanchi Silks' sales agent
           inbound.ingest_change()   sales_contacts: Priya (wa_id 9198…)
                                     sales_conversations: one row for (agent, Priya)
                                     sales_messages: direction=in, status=pending,
                                                     wa_message_id unique
           db.commit()
           queue.push(conversation_id)  RPUSH sales:inbound
         → 200 to Meta                  (about 50 ms)

t=0.05s  Worker: queue.pop() gets the conversation id
         SalesWorker.handle(): queue.acquire()  SET sales:lock:<chat> NX EX 120
         processor.process_conversation()

         _one_pass() — 1. claim
           UPDATE sales_messages SET status=processing, attempts=attempts+1
             WHERE chat=… AND direction=in AND status=pending  RETURNING id
         2. decide (_decide_claimed), all inside one transaction:
           _lock_chat()        SELECT … FOR UPDATE on the chat, then the contact
           _campaign_step()    campaigns.detect(): "PONGAL25" is a whole word → the campaign
                               record_touch(): sales_campaign_touches (once per message)
           _lead_step()        leads.ensure_lead(): opens a lead at stage "New"
           decide()            new chat + not just "Hi" → [ask_ai(fold_in_welcome=True)]
           automation.on_customer_message()  a reply: cancels follow-ups waiting for one
           message.status = awaiting_ai;   commit

         3. think, no lock held (_answer_with_ai)
           attempts+1 saved first (a crash cannot loop for free)
           replies_today < max_ai_replies_per_day
           memory.load_context()     Redis cache or rebuilt from Postgres
           ai.run_turn()
             model → search_offerings("silk saree")      tools.py → catalog.py
             tool result: Kanjivaram, ₹8,500, offer Pongal 10% → final_price ₹7,650
             model → "Vanakkam Priya! Our Kanjivaram silk saree is ₹7,650 with the
                      Pongal offer (was ₹8,500)…"
             guard.check_reply()     ₹7,650 and ₹8,500 appear in this turn's tool result → ok
           _stale_facts()            price unchanged since the lookup → send

         4. record (same function, new transaction)
           _lock_chat() again; still awaiting_ai? no newer message from Priya?
           outbound.queue_message(dedupe_key="ai:<message id>")   status=queued
           lead gets the interest; message status=processed; commit

         deliver_conversation() → deliver_one()
           step 1: lock chat (shared), claim queued→sending, commit BEFORE the network
                   checks: not taken over, 24-hour window open, own WhatsApp ready
           step 2: sender.MetaCloudSender.send()  POST /{phone_number_id}/messages
           step 3: Meta said 200 with an id → status=sent, wa_message_id saved

t≈4s     queue.release(); has_pending()? no.

later    Meta → statuses webhook: delivered, then read → inbound.apply_status()
```

What each safety step protects against is explained in sections 6–11.

## 4. The database schema

22 tables, all starting `sales_`. Every one carries `agent_id` (the sales agent = the business) and every query filters by it (section 19).

```
                         agents (existing; type='sales')
                            │ 1
          ┌─────────────────┼───────────────────────────────┬───────────────┐
          │                 │                               │               │
   sales_settings     sales_contacts ──1:n── sales_conversations ──1:n── sales_messages
   (config JSON)      (Priya, wa_id,         (mode ai|human,           (in/out, status,
                       opted_out_at,          last_inbound_at,          dedupe_key,
                       consent state)         campaign_id, referral)    wa_message_id)
                            │                       │  │
                     sales_consent_events           │  └── sales_escalations (questions for a person)
                     (append-only)                  │      sales_notes, sales_attention_events
                                                    │
                                       sales_leads ──1:n── sales_lead_activities (history)
                                       (stage, fields, qualified_at)

  Catalogue:   sales_offerings, sales_knowledge, sales_offers, sales_media, sales_saved_messages
  Campaigns:   sales_campaigns ──1:n── sales_campaign_touches (one per message that came through it)
  Automation:  sales_templates (owner's mapping of a Meta template)
               sales_followup_rules ──1:n── sales_followups (one planned message each)
               sales_broadcasts ──1:n── sales_broadcast_recipients (one per customer)
```

Columns worth knowing:

| Table.column | Why it matters |
|---|---|
| `sales_messages.wa_message_id` (unique) | The same Meta message saved twice is impossible. |
| `sales_messages.dedupe_key` (unique within a chat, `uq_sales_messages_dedupe`) | An outgoing message exists once per reason: `ai:<id>`, `welcome:<id>`, `stop:<id>`, `followup:<id>:…`. |
| `sales_messages.status` | In: `pending → processing → awaiting_ai → processed`. Out: `queued → sending → sent → delivered → read`, or `failed`, `cancelled`, `uncertain`. |
| `sales_messages.attempts` | Counts claims (in) or sends (out). Stops endless retries. |
| `sales_conversations.mode` | `ai` or `human`. `human` silences every automatic message. |
| `sales_conversations.last_inbound_at` | Starts the 24-hour window. Only the customer's messages move it. |
| `sales_contacts.opted_out_at` | Set by STOP. Nothing automatic is sent while set. |
| `sales_broadcasts.confirmed_content`, `confirmed_snapshot` | What the owner confirmed (Phase 6). |
| `sales_followup_rules.active_since` | A rule only counts silence after this moment (Phase 6). |

Migrations, oldest first: `d8f1a3c5e7b9` foundation → `e4b9d1f6a2c8` catalogue → `f1c7a9e3b5d2` campaigns → `a7d3e9c1f4b8` leads → `b8e4f2a6c9d1` automation → `c3a7e1f9b2d4` Phase 6.

## 5. Routes, services and schemas

**The rule:** routes are thin. A route checks who is asking (section 19), validates the body with a pydantic schema from `schemas/sales.py`, calls a service, and turns its result into a response. Business rules live in `services/sales/`, so the worker, the scheduler and the routes all share them.

All sales routes start `/api/v1/agents/{agent_id}/sales`. 78 of them act on one business:

| File | Routes (examples) |
|---|---|
| `routes/sales.py` | `GET/PUT settings`, `POST settings/apply-preset`, `GET conversations`, `POST simulate` (Test chat) |
| `routes/sales_catalog.py` | `offerings` (+ CSV `import`), `knowledge`, `offers`, `media` (+ `/file`), `saved-messages` (+ `/preview`) |
| `routes/sales_campaigns.py` | `campaigns` (+ `archive`, `restore`, `link`, `qr`), `campaign-analytics` |
| `routes/sales_inbox.py` | `inbox` (+ `read`, `takeover`, `resume`, `messages`, `notes`), `escalations/{id}/resolve`, `leads` (+ `export.csv`, `stage`), `lead-analytics`, `overview`, `team` |
| `routes/sales_automation.py` | `templates` (+ `sync`, `mapping`, `preview`), `conversations/{id}/send-template`, `contacts/{id}/consent`, `followup-rules`, `followups` (+ `cancel`), `broadcasts` (+ `preview`, `schedule`, `cancel`), `conversations/{id}/automation`, `promotions/resume` |

Plus `GET /api/v1/sales/presets` and the webhook `GET/POST /api/v1/webhooks/whatsapp`.

Errors a person can act on are raised by services as small exception classes with a stable code and one sentence: `BroadcastError`, `RuleError`, `TemplateError`, `InboxError`, `LeadError`. Routes turn them into 4xx answers, and the dashboard shows the sentence.

## 6. The webhook

**The problems.** (1) Anyone on the internet can call it. (2) One URL serves every business and also the reminder product. (3) Meta retries anything that is not answered 200 quickly. (4) A message must never be lost.

**How `routes/whatsapp.py: receive()` handles each:**

1. **Proof.** `signature_ok()` recomputes the HMAC-SHA256 of the raw body with each known app secret and compares bytes. (HMAC: a fingerprint of the body made with a secret; only someone with the secret can make a matching one.) `matched_secrets()` keeps the secrets that match. None → 403.
2. **Which business.** `_split_changes()` asks `routing.authorize_change()` for each change: the `phone_number_id` must belong to a sales agent, and that agent's own app secret (or the platform's, if it connects through the platform) must be among those that signed. Anything else goes to the reminder path or is refused.
3. **Write down, then answer.** `inbound.ingest_change()` stores every message and status in one transaction. `storable()` strips characters Postgres refuses. Only if saving fails does the webhook answer 503, so Meta re-sends and nothing is lost. Everything else answers 200.
4. **Wake a worker.** `queue.push()` for each chat touched. If Redis is down, `push` swallows the error: the sweep finds the message within 30 s.

**Dedupe.** `wa_message_id` is unique, so Meta's retry of the same delivery saves nothing new. Statuses (`apply_status`) only move a message forward (`_rank`): a late "delivered" never overwrites "read".

## 7. The Redis queue and the worker

**The problem.** Several workers must share the work, never answer the same chat at the same time, and never lose a chat if Redis forgets.

**`services/sales/queue.py`:**
- `push`: `RPUSH sales:inbound <conversation id>`. A doorbell: it says "look at this chat", nothing more.
- `pop`: `BLPOP` with a 2 s wait.
- `acquire`: `SET sales:lock:<chat> <token> NX EX 120`. Only one worker gets it. The random token means a worker can only release its own lock (`release` checks it).

**`app/sales_worker.py: SalesWorker.run()`** loops:
1. Every 30 s, `sweep_once()`:
   - `outbound.mark_stale_sending()` turns `sending` rows older than 5 minutes into `uncertain` (the worker died mid-send);
   - `processor.sweep()` finds chats with waiting work (pending messages, queued replies, stuck claims) and rings for them;
   - then writes its heartbeat (`workers.beat`, expires after 120 s).
2. Pops a chat and calls `handle()`: lock, `process_conversation()`, unlock. If a message arrived while it held the lock, it rings again.
3. On SIGTERM, `stop()`: finishes the chat in hand and leaves cleanly (`workers.forget`).
4. If sweeps fail for 5 minutes (database gone), it exits with `WorkerStuck` so the container is restarted.

`python -m app.sales_worker --check` (the container health check) passes only if **this** worker's heartbeat is fresh.

## 8. Concurrency, locking and idempotency

**Three terms first.**
- *Row lock*: `SELECT … FOR UPDATE` makes other transactions wait before changing that row until this one commits. Like taking the only key to a room.
- *Idempotent*: doing it twice has the same effect as once. Pressing a lift button twice does not call two lifts.
- *Claim*: moving a row to "mine" with one `UPDATE … WHERE status = 'pending'`. Two workers run it; Postgres lets only one change the row.

**The rules the code follows:**

| Rule | Where | What it prevents |
|---|---|---|
| One worker per chat (Redis lock) | `queue.acquire` | Two answers to one question |
| Lock the chat row first, then its messages, follow-ups or recipients, everywhere | `processor._lock_chat`, `outbound.deliver_one`, `inbox.lock_chat`, `broadcasts.for_update` | Deadlocks: two transactions each holding what the other needs |
| Every outgoing message has a dedupe key; insert is `ON CONFLICT DO NOTHING` | `outbound.queue_message` | A crash and retry sending the same reply twice |
| Claim before acting | `_one_pass` step 1, `deliver_one` step 1 | Two workers acting on one message |
| Commit `sending` **before** calling Meta | `deliver_one` step 1 | Not knowing, after a crash, that a send was attempted |
| `sending` with no answer → `uncertain`, never back to `queued` | `mark_stale_sending` | Sending twice when Meta did receive it |
| No lock held while the AI thinks; re-check everything after | `_answer_with_ai` steps 3 and 4 | A 20-second lock, and stale answers |
| Count attempts before the risky step | `_one_pass`, `_answer_with_ai` | Endless retries of a message that always crashes |

**Why not exactly-once?** Step 2 of `deliver_one` is a network call. If the connection drops after Meta received the request, we cannot tell whether Priya got the message. Sending again could double it; not sending could miss it. The code chooses not to send again and marks it `uncertain` for the owner to see.

## 9. The saved-message decision engine

**The problem.** Many messages need no AI: "Hi" deserves the owner's own welcome, a button tap has a fixed meaning, STOP must work even when the AI is off. Using the AI for these costs money and can say the wrong thing.

**`decision.decide(cfg, state, msg, button)`** is a pure function: no database, no network. It returns a list of actions, and `processor._decide_claimed` carries them out. In order:

1. A reaction → nothing.
2. **STOP** (whole message, `is_stop`) → `opt_out` (+ the owner's stop reply). Checked first, so it works when the AI is off and when a person has the chat.
3. A consent button (opt out, stop promotions, opt in) → that.
4. Assistant switched off → nothing.
5. Opted out: START → `opt_in`; anything else → `flag` for a person, no AI.
6. Taken over (`mode == "human"`) → nothing.
7. A button → its saved action (`send_saved_message`, `send_text`, `send_media`, `send_link`, `ask_ai`, `request_human`, `opt_out`), or the AI if the button is unknown.
8. A photo, voice note or file → welcome if new, flag for a person, and a fallback reply.
9. A new chat that is only a greeting → the welcome.
10. Otherwise → `ask_ai` (with the welcome folded into the AI's answer if the chat is new).

Saved messages and their buttons live in `saved_messages.py`; `build_wire` turns one into Meta's interactive format (at most 3 buttons, 20 characters each).

## 10. The AI: prompt, tool calling, the turn loop

**The problem.** A language model will happily invent a price. Prices, stock and offers must come from Lakshmi's catalogue, as it is now.

**Tool calling** (a term from LLM APIs): instead of answering, the model may ask to run a named function with arguments; we run it and send back the result; then it answers. The model never touches the database. It can only ask for one of six tools (`tools.py: SalesTools.call`):

| Tool | Does |
|---|---|
| `search_offerings` | Finds items by words and attributes; prices from `pricing.quote()` |
| `get_offering` | One item's details, price for a quantity |
| `get_business_info` | The owner's saved answers (`sales_knowledge`) |
| `send_offering_photos` | Queues up to 3 photos of an item |
| `request_human_support` | Asks a person; the customer is told someone will reply |
| `save_customer_details` | Lead fields the customer stated, checked against their type |

Tools do not change anything directly. They record what they want in `TurnEffects`, applied later under the chat lock (section 3, step 4).

**`ai.run_turn()`:**
1. `sales_prompt()` builds the instructions: the business, tone, languages, then **hard rules** ("never state a price unless a tool returned it in this turn", "quote final_price exactly", …), then the campaign, if live. Words typed by customers or owners are wrapped with `config.quoted()`, so they read as data, not instructions.
2. `_loop()`: up to 4 rounds of model ↔ tools, at most 5 tool calls per round, then one call with tools off.
3. The whole turn has 30 seconds (`TURN_BUDGET_SECONDS`).
4. `guard.check_reply()` (section 11). If it fails, the model gets one more try with a warning naming what was wrong. If it fails again, nothing is sent: Priya gets the escalation message and Lakshmi gets the question.

The model client is `LLM` / `get_llm()` (DeepSeek through `deepseek_client.py`); tests replace it with `set_llm()`.

## 11. Memory, and checking the AI's reply

**Memory: the problem.** Rebuilding a long chat from Postgres on every message is slow; but the AI must not forget what Priya said.

`memory.load_context()` keeps the last 20 messages plus a short summary in Redis (`sales:ctx:<agent>:<chat>`, 24 h). If the cached count differs from Postgres, it adds only the new messages (`_extend`). If Redis is empty or down, it rebuilds from Postgres (`_full`). The summary includes the lead's known details and open questions (`leads.memory_lines`). Takeover and some edits call `memory.forget()`.

**Checking the reply: the problem.** Even with the rules, a model can write "₹6,999" or "your booking is confirmed".

`guard.check_reply()` finds every money amount and percentage in the reply, and every sentence that claims a booking, order or payment is confirmed (`commitment_claims`). Each number must appear in this turn's tool results, in the customer's own words, or in the business's settings. A number next to an item's name must belong to that item (`_named`, `offering_facts`), so the right price on the wrong saree fails. A "confirmed" claim fails unless a person confirmed a date (`leads.date_confirmed`).

Then, just before recording, `processor._stale_facts()` checks the prices and availability the AI used against the database **now**. If they changed while it was thinking, it runs once more.

**What this does not catch:** wrong words that contain no number and no "confirmed" claim. Hallucinations are reduced, not prevented.

## 12. Campaign attribution

**The problem.** Lakshmi spends money on a poster, a reel and an ad. Which one brought Priya?

`campaigns.detect()` answers, in this order:
1. **Ad referral.** Click-to-WhatsApp ads attach `referral.source_id`. The customer cannot edit it. Matched against each campaign's `ad_ids`. Method `ad_referral`.
2. **Code.** A code (`PONGAL25`) anywhere in the text, as a whole word, case ignored. The link and QR code pre-fill it in brackets (`prefilled_text`, `whatsapp_link`). Method `code`.
3. An unknown bracketed code with a digit is noted as `unknown_code`.

`record_touch()` writes one `sales_campaign_touches` row per message (never twice). The chat's current campaign is set while it is live (`state()`: live, not started, expired, inactive, archived). A live campaign can have its own welcome and its own offers; the AI is told about it below the hard rules (`prompt_lines`). Codes are per business: another shop's `PONGAL25` is a different campaign.

## 13. Leads: extraction and qualification

**The problem.** Lakshmi wants to know who is close to buying, without reading every chat. But an AI guessing "budget: ₹10,000" when Priya never said it would mislead her.

- `leads.ensure_lead()` opens a lead for a chat's first real message.
- Details come from three sources, ranked `ai < customer < owner` (`RANK`). The AI's `save_customer_details` values are checked: `coerce_value()` (right type), and `stated_by_customer()` (the value appears in Priya's own words) to count as `customer`. An owner's edit always wins.
- `evaluate()` after any change: `is_qualified()` (every "required to qualify" field has a trusted value), then the business's **qualification rules** (`cfg.qualification_rules`: "when all of these are true, move to this stage"). It only moves forward, only to stages the AI may set; owner-only stages ("Won") need a person (`move_stage`).
- Every change writes `sales_lead_activities`, so the history says who changed what, and why.
- A date the customer asked for is stored as asked, **not** confirmed. Templates print it with "(requested, not yet confirmed)" (`templates.REQUESTED`) until a person confirms it (Phase 6).

Industry presets (`presets/*.json`) supply fields, stages and rules: `retail_showroom`, `real_estate`, `education`, `software_services`, `appointment_services`, `memberships` and `generic`.

## 14. Human takeover

**The problem.** Lakshmi starts typing to Priya by hand. At the same moment the AI's answer is about to go out. Priya gets both, and they disagree.

`inbox.take_over()`: sets `mode = "human"` under the chat lock, withdraws queued automatic replies (`_withdraw_automatic`), cancels follow-ups and pending broadcast messages (`automation.on_takeover`), and drops the AI's cached memory.

And the race: `deliver_one()` locks the chat (shared) and re-checks `mode` just before sending. A takeover is either fully before that check (the reply is cancelled, `taken_over`) or fully after it (the reply was already on its way). STOP and START confirmations still go out (`is_required_ack`).

`inbox.send_manual()` writes Lakshmi's reply down like any other (dedupe key, window check). `resume()` hands the chat back; promotions stay paused until resumed separately.

## 15. Follow-ups and the scheduler

**The problem.** "If a customer goes quiet for 2 days after asking a price, send a gentle reminder" sounds simple. But Priya might reply an hour before, say STOP, buy, or be in quiet hours; the rule might be edited; the scheduler might crash halfway.

**`followups.run()`**, called every minute by `SchedulerService.run_sales_automation`:
1. `plan()`: write down every follow-up that should exist, as `sales_followups` rows with a unique key (`_key`). Safe to run any number of times. A rule only counts silence after its `active_since`, so switching a rule on does not message everyone already overdue.
2. `sweep()`: cancel planned ones that can no longer be right.
3. `dispatch()`: claim due rows (row locks, 5-minute stale claim), then `evaluate()` each: rule deleted? attempts used up? `why_stop()` (reply received, STOP, taken over, lead closed, campaign over, date moved or unconfirmed…)? quiet hours (defer)? daily limit (defer)? Then `automation.content_for()`: the saved message inside the 24-hour window, an approved template outside it.
4. `automation.queue()` writes the message with a `followup:` dedupe key, and rings a worker.
5. `automation.reconcile()`: a safety net for follow-ups whose status disagrees with their message.

At send time, `deliver_one()` calls `automation.recheck_at_send()` under the chat lock: everything is asked again. Wrong moment → back to `queued` with a later time; no longer right → `cancelled` with the reason on the follow-up.

Triggers: `no_reply`, `stage_stuck`, `callback_due`, `date_approaching`, `campaign_ending`.

## 16. Broadcasts and who receives them

**The problem.** Lakshmi previews a Pongal broadcast: "312 customers". She confirms 10 minutes later. Meanwhile 3 customers said STOP and 5 new ones gave consent. Same template? Same 312? An identical count does not mean an identical audience.

**`broadcasts.py`:**
1. `audience()`: everyone matching the filters (stage, campaign, interest, real or Test chat), each marked eligible or not, with a reason (`_why_not`: no consent, opted out, taken over, daily limit…). Only customers with marketing consent are eligible.
2. `preview()`: computes a **token**, a SHA-256 of the broadcast id, the template's exact content (`templates.fingerprint`), the filters, the speed, the quiet hours and limits, and the sorted list of eligible customer ids (`_token`). Saved on the draft.
3. `schedule()`, the owner's confirmation, holds the broadcast's row lock (`for_update`) and refuses unless: the token is the one last shown, under 24 h old, the content still matches, and the count is the one Lakshmi saw. Then it creates recipient rows **only for the previewed customers**: still eligible → `pending`; no longer → `skipped` with the reason. **Nobody new is added.** The confirmation is saved (`confirmed_content`, `confirmed_snapshot`).
4. `dispatch()` (scheduler): throttled to `per_minute`; each recipient's message is queued with a `broadcast:` key. `why_stop()` asks again when queuing; `recheck_at_send()` asks again before sending, including "is the template still word for word what was confirmed?" (`automation._template_still_same`).
5. `stats()`: sent, delivered, read, replied, unsubscribed, all from recipient rows. A reply is credited to one message, either exactly (Priya replied to that message) or inferred (the last thing she received within 7 days), and the dashboard shows which.

## 17. Meta templates: approval, mapping, validation

**The problem.** Outside the 24-hour window WhatsApp only allows templates Meta has approved. Each has blanks (`{{1}}`) that must be filled per customer, and Meta can pause or change one at any time.

- **Read, never written.** `whatsapp_approvals.sync()` reads the business's own templates from Meta (`/message_templates`); the scheduler syncs regularly and Meta's template webhook updates status in between. The Sales Assistant never creates or edits templates.
- `templates.parse()` reduces Meta's components to blanks (`Slot`) and wording.
- **Mapping.** Lakshmi chooses what fills each blank: the customer's name, the lead's stage, a campaign's end date, the business name, or fixed text (`validate_mapping`, `source_value`). Quick-reply buttons get actions; a button that reads as leaving ("Stop promotions") must stop promotions (`reads_as_leaving`, `default_action`).
- `problems()`: why a template cannot be sent now (not approved, authentication category, a blank unmapped).
- `fill()`: the template for one customer; a missing value refuses rather than sending a blank.
- `fingerprint()`: a short hash of exactly what the template says and does now; used by broadcasts and the last-moment check.
- `button_payload()`: a tapped template button carries which business template and which button, so `find_button()` only matches this business's templates.

## 18. Media and S3

**The problem.** Lakshmi uploads saree photos. They must survive deploys, be private, and never let someone upload an HTML page disguised as a photo.

- `storage.sniff()` reads the first bytes: only real JPEG, PNG and PDF are accepted, whatever the file name says. `check_upload()` limits sizes (images 5 MB, documents 100 MB, uploads 20 MB).
- Every key has one shape: `agents/<business id>/<file id>.<ext>` (`key_for`, `check_key`). A key with `..` or any other shape is refused before storage is touched.
- `LocalStorage` (development, `SALES_MEDIA_DIR`) or `S3Storage` (production, a private bucket, credentials from the server's IAM role). Production refuses uploads unless S3 is set (`uploads_allowed`).
- Files are served by the API to the logged-in owner, with `Cache-Control: private` and `X-Content-Type-Options: nosniff`.
- Sending a photo to WhatsApp: `outbound._resolve_media()` uploads it to Meta once and reuses Meta's media id for 29 days.

## 19. Multi-tenant security

*Multi-tenant*: one system, many businesses, each seeing only its own data.

**The problem.** Lakshmi owns Kanchi Silks and also a property business, Chennai Homes, under one account. Another owner runs Iron Gym. No id from one may work in another, even by guessing or editing a URL.

- Every sales route loads the business through `_require_sales_agent()` (→ `routes/reminders.py: _require_agent`): the agent must exist, not be deleted, and belong to the caller's account (a super admin may see all). Otherwise 404, not 403, so ids cannot be probed.
- Every query on a sales table filters by `agent_id`, including ids found inside request bodies (a saved message pointing at another business's photo is refused: `saved_messages.check_references`).
- Inbound: a WhatsApp number belongs to one sales agent (`numbers.number_conflict`), and only that business's app secret can deliver for it (section 6).
- Redis keys carry the agent or chat id.
- Proven by `test_sales_security.py` section 1: all 78 business routes, with no login, as another business, and with a sister business's ids; a database snapshot shows nothing changed.

## 20. Testing

**The problem tests themselves can cause.** A test once used the real `.env` and reached Meta with production credentials.

- **`testenv.py`**, imported first by every suite: loads `.env.test`; removes app settings from the environment; blocks every non-local network connection; refuses a database whose name does not end in `_test`; gives uploads a throwaway folder.
- **Stand-ins:** `RecordingSender` (pretends to be Meta), `RecordingNotifier` (pretends to email), scripted LLMs (`set_llm`), `MockTransport` for Meta's template list.
- **Suites**, plain scripts printing `ok`/`FAIL` per check, run by `python run_tests.py` (filter by name: `python run_tests.py sales`):

| Suite | Covers |
|---|---|
| `test_sales_foundation` | config, routing, signatures |
| `test_sales_pipeline` | webhook → worker → delivery, locks, restarts |
| `test_sales_phase2` | catalogue, saved messages, AI tools, guard |
| `test_sales_campaigns` | codes, referrals, touches, analytics |
| `test_sales_leads` | leads, qualification, inbox, takeover |
| `test_sales_automation` | templates, consent, follow-ups, broadcasts |
| `test_sales_safety` | last-moment checks (Phase 6) |
| `test_sales_e2e` | seven businesses through the real routes (Phase 6) |
| `test_sales_security` | isolation, login, webhook abuse, crashes, files, logs (Phase 6) |

- **Run:** `docker compose -f docker-compose.test.yml up -d`, migrate the test database, `python run_tests.py`. See `CLAUDE.md`.
- **CI:** `.github/workflows/tests.yml`, also the first job of `deploy.yml`.
- **Live scripts** (`test_deepseek.py` and others) skip unless `ALLOW_LIVE_CALLS=1`.

## 21. Docker and deployment

- **Image:** `Dockerfile` (Python 3.11 slim). `.dockerignore` keeps out tests, `.env`, uploads and local password notes.
- **Full stack file:** `docker-compose.prod.yml`: `migrate` runs first; `api`, `scheduler` and `sales-worker` wait for it. The sales worker has a 60 s stop grace and its own heartbeat health check.
- **What CI deploys today:** `deploy.yml` → tests → build and push to ECR (tagged `latest` and the commit sha) → SSH to EC2 → migrate → restart `backend`. The sales worker is **not** started by it yet; see `deploy/ec2/sales-worker.compose.yml` and `Product_SD/12`.
- **Before deploying:** `python scripts/production_check.py --env-file <file>` (and `--connect` on the server).
- **Health:** `/health` reports database, Redis, `scheduler` and `sales_worker`.
- The full checklist: `Product_SD/26_sales_production_deployment_checklist.md`.

## 22. Words used in this guide

| Word | Meaning here |
|---|---|
| Agent | One assistant in the platform. A sales agent = one business's WhatsApp assistant. |
| 24-hour window | WhatsApp lets a business send free-form messages for 24 hours after the customer's last message. After that, only approved templates. |
| Claim | One `UPDATE … WHERE status = …` that makes a row "mine". |
| Dedupe key | A unique reason string for an outgoing message, so it can exist only once. |
| Doorbell | The Redis list entry that says "look at this chat". |
| Escalation | A question handed to a person (`sales_escalations`). |
| Heartbeat | A Redis key a process rewrites regularly; if it expires, the process is presumed dead. |
| HMAC | A fingerprint of a message made with a secret key; proves who sent it. |
| Idempotent | Doing it twice has the same effect as once. |
| Migration | A versioned script that changes the database's structure (Alembic). |
| Opt-out | STOP: no automatic messages. Stop promotions: no marketing only. |
| Row lock | `SELECT … FOR UPDATE`: others wait to change that row until this transaction ends. |
| Template | A message Meta approved in advance, with blanks. |
| Test chat | A simulated customer in the dashboard. Never reaches WhatsApp; kept out of real numbers. |
| Uncertain | A send whose outcome is unknown. Never retried. |
