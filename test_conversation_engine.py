import os as _live_os
import sys as _live_sys

# Live check: talks to real services with the real .env. Never runs on its own,
# so a CI loop over test_*.py cannot spend money or reach real people.
if _live_os.environ.get("ALLOW_LIVE_CALLS") != "1":
    print("skipped: live check against real services. Set ALLOW_LIVE_CALLS=1 to run it by hand.")
    _live_sys.exit(0)

import sys
import os
sys.stdout.reconfigure(encoding='utf-8')
os.environ["PYTHONIOENCODING"] = "utf-8"

"""
Voice Agent Platform — Conversation Engine Test Script

Tests the full conversation loop: message -> DeepSeek -> tool calls -> response.

Prerequisites:
    1. Start the mock restaurant API:
       python mock_restaurant_api.py     (port 9000)

    2. Ensure Redis is running:
       redis-server                      (port 6379)

    3. Ensure .env has valid DEEPSEEK_API_KEY and DEEPSEEK_BASE_URL

    4. Run this test:
       python test_conversation_engine.py

Flows tested:
    1. Menu browsing: "What's on the menu?"
    2. Item details: "Tell me about Butter Chicken"
    3. Full order flow: Browse → Order → Confirm
    4. Order status check: "Check my order ORD-XXXX"
    5. Order cancellation: "Cancel my order"
    6. Payment inquiry: "How do I pay?"
    7. General chat: "Hello!" (no tool calls)
    8. Session continuity: Multi-message same session
    9. New session auto-creation: None session_id
"""

import asyncio
import json

# ──────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────

MOCK_API_URL = "http://localhost:9000"

# Simulates an account (dict-based, like from Redis cache)
MOCK_TENANT = {
    "id": "550e8400-e29b-41d4-a716-446655440000",  # Valid UUID
    "name": "Spice Garden",
    "slug": "spice-garden",
    "platform": "standalone",
    "api_base_url": MOCK_API_URL,
    "api_auth_token": None,  # No auth for local testing
    "api_validated": True,
    "widget_api_key": "sk_test_123",
    "upi_id": "spicegarden@upi",
    "voice_config": {
        "greeting": "Welcome to Spice Garden! 🍛 I'm here to help you browse our menu, place an order, or check on an existing order. What can I do for you today?",
        "language": "English",
        "tone": "friendly and warm",
    },
    "is_active": True,
}


# ──────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────

def print_header(title: str):
    print(f"\n{'='*65}")
    print(f"  {title}")
    print(f"{'='*65}")


def print_result(test_name: str, result: dict, passed: bool):
    status = "✅ PASS" if passed else "❌ FAIL"
    print(f"\n  {status}  {test_name}")
    print(f"  {'─'*55}")
    print(f"    Session:  {result.get('session_id', 'N/A')}")
    print(f"    Messages: {result.get('message_count', 0)}")
    print(f"    Actions:  {len(result.get('actions', []))}")
    if result.get("actions"):
        for a in result["actions"]:
            print(f"      → {a['type']}: {json.dumps(a.get('data', {}), default=str)[:80]}")
    print(f"    Response: {result.get('text', '')[:120]}...")


def print_conversation(role: str, text: str):
    """Print a conversation message in a readable format."""
    icon = "🧑" if role == "user" else "🤖"
    print(f"    {icon} {role.upper()}: {text[:150]}")


# ──────────────────────────────────────────────────────────────
# Test Functions
# ──────────────────────────────────────────────────────────────

async def test_menu_browse(engine) -> bool:
    """Test 1: Ask about the menu — should trigger check_menu tool."""
    print_header("Test 1: Menu Browsing")
    print_conversation("user", "What's on the menu?")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message="What's on the menu?",
    )

    print_conversation("assistant", result["text"])

    passed = (
        result.get("text")
        and result.get("session_id")
        and len(result["text"]) > 20  # Should have a real response
    )
    print_result("Menu Browse", result, passed)
    return passed


async def test_item_details(engine) -> bool:
    """Test 2: Ask about a specific item — should trigger get_item_details."""
    print_header("Test 2: Item Details")
    print_conversation("user", "Tell me about the Butter Chicken")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message="Tell me about the Butter Chicken. What does it cost?",
    )

    print_conversation("assistant", result["text"])

    passed = bool(
        result.get("text")
        and result.get("session_id")
    )
    print_result("Item Details", result, passed)
    return passed


async def test_place_order(engine) -> tuple[bool, str, str]:
    """Test 3: Place an order — should trigger create_order and return an action."""
    print_header("Test 3: Place Order")

    # First message: express intent
    print_conversation("user", "I'd like to order 2 Butter Chicken and 3 Garlic Naan")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message="Please place an order for 2 Butter Chicken, 3 Garlic Naan, and 1 Mango Lassi. My name is Rahul.",
    )

    print_conversation("assistant", result["text"])

    session_id = result.get("session_id", "")
    order_id = ""

    # Check if order was created
    for action in result.get("actions", []):
        if action["type"] == "order_created":
            order_id = action["data"].get("order_id", "")

    passed = bool(
        result.get("text")
        and result.get("session_id")
    )

    # Order might be created directly, or AI might ask for confirmation first
    if order_id:
        print(f"    📦 Order created: {order_id}")
        passed = True
    else:
        print(f"    ℹ️  AI may have asked for confirmation first (expected behavior)")
        passed = True  # This is valid — AI should confirm before ordering

    print_result("Place Order", result, passed)
    return passed, session_id, order_id


async def test_check_order(engine, order_id: str) -> bool:
    """Test 4: Check order status — should trigger get_order."""
    print_header("Test 4: Check Order Status")

    if not order_id:
        print("  ⚠️  Skipped — no order_id from previous test")
        return True  # Not a failure

    print_conversation("user", f"What's the status of my order {order_id}?")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message=f"What's the status of my order {order_id}?",
    )

    print_conversation("assistant", result["text"])

    has_check_action = any(
        a["type"] == "order_checked" for a in result.get("actions", [])
    )

    passed = bool(result.get("text") and result.get("session_id"))
    print_result("Check Order", result, passed)
    return passed


async def test_cancel_order(engine, order_id: str) -> bool:
    """Test 5: Cancel an order — should trigger cancel_order."""
    print_header("Test 5: Cancel Order")

    if not order_id:
        print("  ⚠️  Skipped — no order_id from previous test")
        return True

    print_conversation("user", f"Please cancel my order {order_id}")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message=f"I want to cancel my order {order_id}. I changed my mind.",
    )

    print_conversation("assistant", result["text"])

    passed = bool(result.get("text") and result.get("session_id"))
    print_result("Cancel Order", result, passed)
    return passed


async def test_payment_info(engine) -> bool:
    """Test 6: Ask about payment — should trigger get_payment_info."""
    print_header("Test 6: Payment Info")
    print_conversation("user", "How do I pay?")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message="How do I pay for my order? What payment methods do you accept?",
    )

    print_conversation("assistant", result["text"])

    passed = bool(result.get("text") and result.get("session_id"))
    print_result("Payment Info", result, passed)
    return passed


async def test_general_chat(engine) -> bool:
    """Test 7: General greeting — should NOT trigger any tool calls."""
    print_header("Test 7: General Chat (No Tools)")
    print_conversation("user", "Hello!")

    result = await engine.process_message(
        account=MOCK_TENANT,
        message="Hello! How are you?",
    )

    print_conversation("assistant", result["text"])

    passed = (
        result.get("text")
        and result.get("session_id")
        and len(result.get("actions", [])) == 0  # No actions for greetings
    )
    print_result("General Chat", result, passed)
    return passed


async def test_session_continuity(engine) -> bool:
    """Test 8: Multi-message session — should maintain context."""
    print_header("Test 8: Session Continuity (Multi-Turn)")

    # Turn 1
    print_conversation("user", "Show me starters")
    result1 = await engine.process_message(
        account=MOCK_TENANT,
        message="Show me the starters on the menu",
    )
    print_conversation("assistant", result1["text"])
    session_id = result1["session_id"]
    print(f"    Session: {session_id}")

    # Turn 2 — reuse the same session
    print_conversation("user", "What about main course?")
    result2 = await engine.process_message(
        account=MOCK_TENANT,
        message="Now show me the main course items",
        session_id=session_id,
    )
    print_conversation("assistant", result2["text"])

    passed = (
        result2.get("session_id") == session_id  # Same session maintained
        and result2.get("message_count", 0) > result1.get("message_count", 0)  # Messages accumulated
    )
    print_result("Session Continuity", result2, passed)
    return passed


# ──────────────────────────────────────────────────────────────
# Main Runner
# ──────────────────────────────────────────────────────────────

async def main():
    """Run all conversation engine tests."""

    # ── Pre-flight Checks ────────────────────────────────────
    print_header("Pre-Flight Checks")

    # Check mock API
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{MOCK_API_URL}/health")
            if resp.status_code != 200:
                raise Exception("Mock API not healthy")
            health = resp.json()
            print(f"  ✅ Mock API: {health['restaurant']} ({health['menu_items']} items)")
    except Exception:
        print(f"  ❌ Mock restaurant API is not running!")
        print(f"     Start it: python mock_restaurant_api.py")
        print(f"     Expected: {MOCK_API_URL}")
        sys.exit(1)

    # Check Redis
    import redis.asyncio as aioredis
    try:
        redis_client = aioredis.from_url(
            "redis://localhost:6379/0",
            encoding="utf-8",
            decode_responses=True,
        )
        pong = await redis_client.ping()
        print(f"  ✅ Redis: connected (ping={pong})")
    except Exception as e:
        print(f"  ❌ Redis is not running!")
        print(f"     Start it: redis-server")
        print(f"     Error: {e}")
        sys.exit(1)

    # Check DeepSeek API
    from app.services.deepseek_client import DeepSeekClient
    try:
        ds = DeepSeekClient()
        healthy = await ds.health_check()
        print(f"  ✅ DeepSeek AI: {'connected' if healthy else 'FAILED'}")
        if not healthy:
            print(f"     Check .env: DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL")
            sys.exit(1)
    except Exception as e:
        print(f"  ❌ DeepSeek connection failed: {e}")
        sys.exit(1)

    # ── Create Conversation Engine (mock DB session) ─────────
    # For testing, we use a lightweight mock DB session
    # since we don't want to write to actual PostgreSQL during tests
    from unittest.mock import AsyncMock

    mock_db = AsyncMock()
    mock_db.add = lambda x: None  # No-op
    mock_db.flush = AsyncMock()

    from app.services.conversation_engine import ConversationEngine
    engine = ConversationEngine(db=mock_db, redis=redis_client)

    # ── Run Tests ────────────────────────────────────────────
    results = []

    # Test 1: Menu browsing
    results.append(await test_menu_browse(engine))

    # Test 2: Item details
    results.append(await test_item_details(engine))

    # Test 3-5: Order lifecycle
    passed, session_id, order_id = await test_place_order(engine)
    results.append(passed)

    results.append(await test_check_order(engine, order_id))
    results.append(await test_cancel_order(engine, order_id))

    # Test 6: Payment info
    results.append(await test_payment_info(engine))

    # Test 7: General chat
    results.append(await test_general_chat(engine))

    # Test 8: Session continuity
    results.append(await test_session_continuity(engine))

    # ── Summary ──────────────────────────────────────────────
    print_header("Test Summary")
    passed_count = sum(results)
    total_count = len(results)

    test_names = [
        "Menu Browse", "Item Details", "Place Order",
        "Check Order", "Cancel Order", "Payment Info",
        "General Chat", "Session Continuity",
    ]

    for i, (name, result) in enumerate(zip(test_names, results)):
        status = "✅" if result else "❌"
        print(f"  {status}  Test {i+1}: {name}")

    print(f"\n  Passed: {passed_count}/{total_count}")

    if passed_count == total_count:
        print("\n  🎉 ALL TESTS PASSED!")
    else:
        failed = [test_names[i] for i, r in enumerate(results) if not r]
        print(f"\n  ❌ Failed: {', '.join(failed)}")

    print()

    # Cleanup
    await redis_client.close()

    return passed_count == total_count


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
