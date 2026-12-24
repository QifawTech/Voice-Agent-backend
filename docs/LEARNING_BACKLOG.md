# Sales Assistant: learning backlog

A path for learning how the Sales Assistant works by reading it and changing it yourself. It goes with [SALES_ASSISTANT_TECHNICAL_GUIDE.md](SALES_ASSISTANT_TECHNICAL_GUIDE.md).

**There are no solutions here, on purpose.** Each exercise says what to build and how you will know it works. Try it, run the tests, and ask for a review afterwards, not before.

**Ground rules for every exercise**
- Work on a branch, never on `feat/reminder-engine` directly.
- Use the test database (`docker compose -f docker-compose.test.yml up -d`), never the dev one.
- Every exercise ends with `python run_tests.py sales` passing. Most also ask you to add a check.
- No real WhatsApp, AI or email: use `RecordingSender`, a scripted LLM, `RecordingNotifier`.

---

## 1. The learning order

Each level builds on the one before. Don't skip ahead: level 4 makes no sense without level 2.

| Level | Concept | Why it comes here | Read first (guide section) |
|---|---|---|---|
| 1 | Webhooks, and why "answer fast, work later" | Everything starts with a message arriving | 1, 3, 6 |
| 1 | HMAC signatures | Why a stranger cannot fake Priya's message | 6 |
| 2 | Database transactions and commits | What "written down" really means | 8 |
| 2 | Unique constraints as a safety tool | How dedupe keys stop double sends | 4, 8 |
| 2 | Claiming rows with `UPDATE … WHERE status` | How two workers share work | 7, 8 |
| 3 | Redis lists and `SET NX EX` locks | The doorbell and the one-worker-per-chat rule | 7 |
| 3 | Row locks and lock order; deadlocks | Why "chat first, then message" everywhere | 8, 14 |
| 3 | Idempotency, and why exactly-once delivery is impossible | The `uncertain` status | 8 |
| 4 | A pure decision function | `decide()` has no database and no network: easy to test | 9 |
| 4 | LLM tool calling | How the AI looks things up without touching the database | 10 |
| 4 | Checking model output with code | The guard, and its limits | 11 |
| 5 | Caching with a source of truth | Redis memory that can always be rebuilt | 11 |
| 5 | Attribution | Which campaign brought a customer | 12 |
| 5 | Provenance of data (who said it) | Lead fields ranked ai < customer < owner | 13 |
| 6 | Scheduled jobs that are safe to repeat | Follow-ups planned, swept, dispatched | 15 |
| 6 | "Check again at the last moment" | Things change between "yes" and "sent" | 15, 16 |
| 6 | Binding a confirmation to what was shown | The broadcast preview token | 16 |
| 7 | Multi-tenant isolation | One system, many businesses | 19 |
| 7 | Input limits and hostile input | Body limits, NUL characters, file sniffing | 18, and Product_SD/25 |
| 7 | Tests that cannot touch the real world | `testenv.py` | 20 |
| 8 | Migrations and rolling back | Changing a live database safely | 4, 21 |
| 8 | Health checks and heartbeats | Knowing a background process died | 7, 21 |

## 2. Files to read, in order

Read each with one question in mind. Write your answer in one or two sentences before moving on.

| # | File | The question to answer |
|---|---|---|
| 1 | `app/routes/whatsapp.py` → `receive()` | When does this endpoint answer something other than 200, and why only then? |
| 2 | `app/services/sales/inbound.py` → `ingest_change()`, `storable()` | What happens if Meta sends the same message twice? |
| 3 | `app/services/sales/queue.py` | Why does `release()` need the token? |
| 4 | `app/sales_worker.py` → `SalesWorker.run()` | If Redis is wiped, how does a waiting message still get answered? |
| 5 | `app/services/sales/processor.py` → `_one_pass()` | Why are there separate "decide" and "think" steps with different transactions? |
| 6 | `app/services/sales/decision.py` → `decide()` | Why is STOP checked before "is the assistant switched off"? |
| 7 | `app/services/sales/outbound.py` → `queue_message()`, `deliver_one()` | Why is `sending` committed before the network call? |
| 8 | `app/services/sales/ai.py` → `run_turn()`, `sales_prompt()` | What happens when the guard rejects the AI's reply twice? |
| 9 | `app/services/sales/tools.py` → `SalesTools.call()` | Why do tools record effects instead of writing to the database? |
| 10 | `app/services/sales/guard.py` → `check_reply()` | Which wrong replies would this NOT catch? |
| 11 | `app/services/sales/memory.py` → `load_context()` | What is in Redis, and what happens when it is out of date? |
| 12 | `app/services/sales/campaigns.py` → `detect()` | Why is the ad referral checked before the typed code? |
| 13 | `app/services/sales/leads.py` → `apply_details()`, `evaluate()` | Why can't the AI move a lead to "Won"? |
| 14 | `app/services/sales/inbox.py` → `take_over()` | What happens to a reply that was queued one second before the takeover? |
| 15 | `app/services/sales/followups.py` → `run()`, `evaluate()` | Why does a rule have `active_since`? |
| 16 | `app/services/sales/broadcasts.py` → `preview()`, `schedule()` | Why isn't "the count is still 312" enough to confirm? |
| 17 | `app/services/sales/automation.py` → `recheck_at_send()` | List every reason a follow-up can be stopped at the last moment. |
| 18 | `app/services/sales/templates.py` → `fill()`, `fingerprint()` | Why refuse to send rather than leave a blank empty? |
| 19 | `app/routes/reminders.py` → `_require_agent()` | Why 404 and not 403 for another business's agent? |
| 20 | `testenv.py` | Name the four things it blocks, and the incident that caused it. |

## 3. Exercises

Small and independent: each can be done on its own branch in one sitting. Difficulty: ★ an hour, ★★ an afternoon, ★★★ a day.

### Level 1–2: messages in, safely

**E1 ★ A new stop word.** Add "unsubscribe me" as a whole-message stop phrase for Kanchi Silks only, through the business's settings, not by editing the global list.
*Done when:* a test shows Kanchi Silks treats it as STOP and Iron Gym does not.

**E2 ★ Count the duplicates.** Meta sometimes re-sends a delivery. Make the webhook log, once per delivery, how many messages in it were already stored, without logging any customer data.
*Done when:* sending the same signed delivery twice logs 0 the first time and the number of messages the second; `test_sales_security` "what the logs hold" still passes.

**E3 ★★ A size limit per field.** Customers sometimes paste a whole document. Cut stored message text at 4,000 characters, keeping the full length in the message's payload so the owner knows it was cut.
*Done when:* a 10,000-character message is stored cut, the AI sees the cut version, and a test proves it.

### Level 3: concurrency

**E4 ★★ Prove the lock.** Write a test that starts two `SalesWorker.handle()` calls for the same chat at the same moment, and proves exactly one ran.
*Done when:* the test fails if you remove the `acquire` call, and passes with it.

**E5 ★★ An `uncertain` report.** Add a route that lists this business's `uncertain` messages from the last 7 days (chat, time, first 80 characters).
*Done when:* it is refused for another business (404) and covered by a test in the style of `test_sales_security` section 1.

**E6 ★★★ Find the deadlock.** On a branch, change `deliver_one()` to lock the message before the chat. Write a test that runs a takeover and a send at the same moment many times, and show it deadlocks or fails. Then revert.
*Done when:* you can explain, in three sentences, why the lock order fixes it.

### Level 4: decisions and the AI

**E7 ★ A new decision rule.** When a customer sends only a thumbs-up emoji after the assistant's last message, do nothing: no AI, no fallback.
*Done when:* `decide()` returns `[]` for it, and a unit test covers a thumbs-up in a new chat (which should still get the welcome).

**E8 ★★ A new tool.** Add `get_opening_hours`, which returns the business's opening hours from its settings. The model may only mention hours that this tool returned.
*Done when:* a scripted-LLM test shows the tool is called and its result reaches the reply.

**E9 ★★ Make the guard stricter.** The guard trusts any number the customer typed. Make it refuse a reply that repeats the customer's number as a **price** when no tool returned that number for that item.
*Done when:* "Is it ₹4,500?" → AI "Yes, ₹4,500" is blocked when the item costs ₹8,500, and "You said 2 sarees" still passes. Note what new false alarms your change causes.

**E10 ★★ Track AI cost.** `run_turn()` already adds up token usage. Store it per AI turn and show a total per business per day.
*Done when:* a scripted LLM that reports usage produces the right total; Test chat is kept separate from real customers.

### Level 5: memory, campaigns, leads

**E11 ★ Rebuild check.** Write a test proving `load_context()` returns the same messages from Redis and from Postgres.
*Done when:* the test deletes the Redis key between two calls and compares.

**E12 ★★ Last campaign wins?** Today the chat's campaign is the latest live one. Add a business setting "credit the first campaign instead", and show both in campaign analytics.
*Done when:* tests cover both settings with two campaigns in one chat.

**E13 ★★ Why did the lead move?** Show, in the lead's history, which qualification rule moved it and which field values made it true.
*Done when:* the activity row carries the values, and a test checks it.

### Level 6: scheduling and last-moment checks

**E14 ★★ A new follow-up trigger.** `price_asked_no_reply`: the customer asked a price, got one, and said nothing for N hours.
*Done when:* it plans, sends and cancels on reply like `no_reply`, and switching it on does not message everyone already overdue.

**E15 ★★★ Pause a broadcast.** Add pause and resume to a running broadcast. Pending recipients stay pending while paused, and nobody new is added when it resumes.
*Done when:* tests cover pause during sending, resume, and STOP received while paused.

**E16 ★★ A new last-moment check.** Do not send an automatic message to a customer who has an open question waiting for the owner.
*Done when:* the check is in `recheck_at_send()`, the follow-up shows the reason, and a test changes this one thing at the worst moment, in the style of `test_sales_safety`.

### Level 7–8: security and operations

**E17 ★ Close `/docs` in production.** Turn off `/docs` and `/redoc` when `ENVIRONMENT=production`.
*Done when:* a test shows 404 in production mode and 200 in development.

**E18 ★★ Rate-limit a sales route.** Limit `POST …/simulate` (Test chat) to 30 a minute per business.
*Done when:* the 31st gets 429 with `Retry-After`, another business is not affected, and Redis being down does not block it.

**E19 ★★ A new production check.** Add a WARN to `scripts/production_check.py` when `WHATSAPP_API_VERSION` is older than a version you choose. Think about how to keep that from going stale.
*Done when:* a test in `test_sales_security` section 8 covers it.

**E20 ★★★ A reversible migration.** Add a nullable column `sales_contacts.preferred_language`, filled from the language of the customer's messages. Write the downgrade.
*Done when:* up, down and up again leave the same schema and keep every other row unchanged (use the method in `Product_SD/27` section 2).

## 4. Debugging drills

Break something on purpose on a throwaway branch, watch the symptoms, then find the cause from the symptoms alone. Write down what you saw first.

| Drill | Break it like this | Questions |
|---|---|---|
| D1 | Stop the sales worker, send three Test chat messages, start it again. | Where did the messages wait? How long until they were answered? Which function found them? |
| D2 | Make `RecordingSender.send` raise an exception for one message. | What status did the message end in? Was it resent? What does the owner see? |
| D3 | Make `_decide_claimed` raise for a message containing "boom". Send "boom", then STOP. | How many tries until STOP was obeyed? What did the owner receive? |
| D4 | Set `max_ai_replies_per_day` to 1 and send three questions. | What did the customer get? What was escalated? Which key did the fallback use, and why does that matter? |
| D5 | Change an offering's price between the AI's lookup and the reply (use a scripted LLM). | How many AI runs happened? What was sent? |
| D6 | Flush Redis while a chat is being answered. | What broke? What didn't? |
| D7 | Send a webhook with a wrong signature, then one with a NUL character in the text. | What status codes came back? What is in the database? What is in the log? |
| D8 | Take over a chat while a follow-up is queued but not sent. | Which function cancelled it? What reason does the follow-up show? |

## 5. Interview questions

Answer them out loud, in plain words, starting from the problem. If you can't explain one simply, go back to the code.

**Architecture**
1. Why doesn't the webhook call the AI directly?
2. Redis loses everything. What breaks, and what doesn't?
3. Why must there be exactly one scheduler but can be several sales workers?

**Reliability**
4. What is idempotency? Give two places this system relies on it.
5. Why can't WhatsApp delivery be exactly-once? What does this system choose instead, and why?
6. A message crashes the worker every time. Walk through what happens, try by try.
7. What is a deadlock? How does lock order prevent one here?
8. Why commit `sending` before the network call, and not after?

**The AI**
9. How does tool calling stop the model from inventing prices? What can it still get wrong?
10. Why is the customer's name wrapped in quotes in the prompt?
11. The price changed while the AI was thinking. What happens?
12. Why does a date the customer asked for print as "requested, not yet confirmed"?

**Data and business rules**
13. Why are consent records append-only?
14. Why is the broadcast confirmation bound to a token and not just to the count?
15. How is a reply credited to one message, and what is the difference between exact and inferred?
16. Why does a follow-up rule have `active_since`?

**Security**
17. How does the system know a webhook really came from Meta, and from the right business?
18. Why answer 404 and not 403 for another business's id?
19. Why sniff a file's bytes instead of trusting its extension?
20. A test once reached Meta with production credentials. What stops that now?

**Operations**
21. How would you know the sales worker died in production?
22. A migration went wrong. Walk through rolling back code, then code and schema. What is lost?
23. Why does `/health` not turn red when the scheduler is dead?
