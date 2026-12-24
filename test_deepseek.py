"""
Day 8 — Live Test: DeepSeek via OpenRouter (Free Model)

Tests function calling with the free model router.
"""

import os as _live_os
import sys as _live_sys

# Live check: talks to real services with the real .env. Never runs on its own,
# so a CI loop over test_*.py cannot spend money or reach real people.
if _live_os.environ.get("ALLOW_LIVE_CALLS") != "1":
    print("skipped: live check against real services. Set ALLOW_LIVE_CALLS=1 to run it by hand.")
    _live_sys.exit(0)


import asyncio
import json

from openai import AsyncOpenAI

from app.services.prompt_builder import PromptBuilder
from app.services.tool_definitions import TOOL_DEFINITIONS
from app.config import get_settings


async def main():
    settings = get_settings()
    client = AsyncOpenAI(
        api_key=settings.DEEPSEEK_API_KEY,
        base_url="https://openrouter.ai/api/v1",
        timeout=30.0,
    )

    builder = PromptBuilder()
    account = {
        "name": "Spice Garden",
        "platform": "sopzy",
        "upi_id": "spicegarden@upi",
        "voice_config": {
            "greeting": "Welcome to Spice Garden!",
            "language": "English",
            "tone": "warm and friendly",
        },
    }

    model = "openrouter/free"

    # ── Test 1: Basic Chat ──
    print("=" * 50)
    print("TEST 1: Basic Chat (no tools)")
    print("=" * 50)
    try:
        r = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say hello in one sentence."}],
            max_tokens=50,
        )
        print(f"Response: {r.choices[0].message.content}")
        print(f"Model used: {r.model}")
        print(f"Tokens: {r.usage.total_tokens}")
        print("PASS")
    except Exception as e:
        print(f"FAIL: {e}")
    print()

    # ── Test 2: Function Calling — "What's on the menu?" ──
    print("=" * 50)
    print("TEST 2: Function Calling — 'What's on the menu?'")
    print("=" * 50)
    try:
        messages = builder.build_messages(
            account=account,
            user_message="What's on the menu?",
        )
        r = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOL_DEFINITIONS,
            tool_choice="auto",
            max_tokens=200,
        )
        msg = r.choices[0].message
        if msg.tool_calls:
            for tc in msg.tool_calls:
                print(f"Tool called: {tc.function.name}")
                print(f"Arguments: {tc.function.arguments}")
            print("PASS — Function calling works!")
        else:
            print(f"Response (no tool call): {msg.content}")
            print("INFO — Model responded directly instead of calling a tool")
        print(f"Model used: {r.model}")
        print(f"Finish reason: {r.choices[0].finish_reason}")
    except Exception as e:
        print(f"FAIL: {e}")
    print()

    # ── Test 3: Order Intent ──
    print("=" * 50)
    print("TEST 3: Order Intent — '2 Butter Chicken, 1 Naan'")
    print("=" * 50)
    try:
        messages = builder.build_messages(
            account=account,
            user_message="I want to order 2 Butter Chicken and 1 Garlic Naan",
        )
        r = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOL_DEFINITIONS,
            tool_choice="auto",
            max_tokens=300,
        )
        msg = r.choices[0].message
        if msg.tool_calls:
            for tc in msg.tool_calls:
                print(f"Tool called: {tc.function.name}")
                try:
                    args = json.loads(tc.function.arguments)
                    print(f"Parsed args:\n{json.dumps(args, indent=2)}")
                except json.JSONDecodeError:
                    print(f"Raw args: {tc.function.arguments}")
            print("PASS — Order intent recognized!")
        else:
            print(f"Response: {msg.content}")
            print("INFO — Model responded directly")
        print(f"Model used: {r.model}")
    except Exception as e:
        print(f"FAIL: {e}")
    print()

    # ── Test 4: Payment Inquiry ──
    print("=" * 50)
    print("TEST 4: Payment — 'How do I pay?'")
    print("=" * 50)
    try:
        messages = builder.build_messages(
            account=account,
            user_message="How do I pay for my order?",
        )
        r = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOL_DEFINITIONS,
            tool_choice="auto",
            max_tokens=200,
        )
        msg = r.choices[0].message
        if msg.tool_calls:
            for tc in msg.tool_calls:
                print(f"Tool called: {tc.function.name}")
            print("PASS")
        else:
            print(f"Response: {msg.content}")
            print("INFO — Model may answer from system prompt (UPI is in the prompt)")
        print(f"Model used: {r.model}")
    except Exception as e:
        print(f"FAIL: {e}")

    print()
    print("=" * 50)
    print("ALL TESTS COMPLETE")
    print("=" * 50)


if __name__ == "__main__":
    asyncio.run(main())
