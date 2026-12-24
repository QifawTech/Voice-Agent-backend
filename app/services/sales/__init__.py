"""
Sales Assistant — answers a business's WhatsApp enquiries from its own number.

    config.py      what a business configures (industry words live in presets/)
    routing.py     which business owns an incoming WhatsApp change, and proof
    inbound.py     the webhook's quick part: store it, queue it, answer Meta
    decision.py    what to do with one customer message (pure, no I/O)
    processor.py   the worker's part: claim, decide, record, deliver
    outbound.py    writing replies down before sending, and what "sent" means
    sender.py      the only code that talks to Meta's send API (and its mock)
    queue.py       the Redis list and the one-worker-per-chat lock
"""
