"""
Voice Agent Platform — Action Router Test Script

Tests all 6 Action Router functions against the mock restaurant API.

Prerequisites:
    1. Start the mock restaurant API:
       python mock_restaurant_api.py

    2. Then run this test:
       python test_action_router.py

    The mock API should be running at http://localhost:9000
"""

import asyncio
import json
import sys
import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.

# ──────────────────────────────────────────────────────────────
# Test Configuration
# ──────────────────────────────────────────────────────────────

MOCK_API_URL = "http://localhost:9000"

# Simulates an account object (dict-based, like from Redis cache)
MOCK_TENANT = {
    "id": "test-account-001",
    "name": "Spice Garden",
    "slug": "spice-garden",
    "platform": "standalone",
    "api_base_url": MOCK_API_URL,
    "api_auth_token": None,  # No auth for local testing
    "api_validated": True,
    "widget_api_key": "sk_test_123",
    "upi_id": "spicegarden@upi",
    "voice_config": {
        "greeting": "Welcome to Spice Garden!",
        "language": "en",
        "tone": "friendly",
    },
    "is_active": True,
}


# ──────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────

def print_header(title: str):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


def print_result(test_name: str, result: dict, passed: bool):
    status = "✅ PASS" if passed else "❌ FAIL"
    print(f"\n  {status}  {test_name}")
    print(f"  {'─'*50}")

    # Pretty print the result (truncated for readability)
    result_str = json.dumps(result, indent=4, default=str)
    lines = result_str.split("\n")
    for line in lines[:20]:
        print(f"    {line}")
    if len(lines) > 20:
        print(f"    ... ({len(lines) - 20} more lines)")


# ──────────────────────────────────────────────────────────────
# Test Functions
# ──────────────────────────────────────────────────────────────

async def test_check_menu(router) -> bool:
    """Test 1: Fetch full menu."""
    result = await router.execute(
        function_name="check_menu",
        arguments={},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "items" in result
        and len(result["items"]) > 0
    )
    print_result("check_menu() — Full menu", result, passed)
    return passed


async def test_check_menu_with_category(router) -> bool:
    """Test 2: Fetch menu filtered by category."""
    result = await router.execute(
        function_name="check_menu",
        arguments={"category": "Starters"},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "items" in result
        and len(result["items"]) > 0
        and all(item["category"] == "Starters" for item in result["items"])
    )
    print_result("check_menu(category='Starters') — Filtered menu", result, passed)
    return passed


async def test_get_item_details(router) -> bool:
    """Test 3: Search for item details by name."""
    result = await router.execute(
        function_name="get_item_details",
        arguments={"item_name": "Butter Chicken"},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "items" in result
        and any("butter" in item["name"].lower() for item in result["items"])
    )
    print_result("get_item_details(item_name='Butter Chicken') — Search by name", result, passed)
    return passed


async def test_get_item_details_by_id(router) -> bool:
    """Test 4: Get item details by ID."""
    result = await router.execute(
        function_name="get_item_details",
        arguments={"item_id": "item_001"},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "item" in result
        and result["item"]["name"] == "Paneer Tikka"
    )
    print_result("get_item_details(item_id='item_001') — By ID", result, passed)
    return passed


async def test_create_order(router) -> tuple[bool, str]:
    """Test 5: Place a new order."""
    result = await router.execute(
        function_name="create_order",
        arguments={
            "items": [
                {"name": "Butter Chicken", "quantity": 2, "special_instructions": "Extra spicy"},
                {"name": "Garlic Naan", "quantity": 3},
                {"name": "Mango Lassi", "quantity": 2},
            ],
            "customer_name": "Rahul",
            "customer_phone": "9876543210",
            "delivery_type": "dine_in",
        },
        account=MOCK_TENANT,
    )

    order_id = result.get("order_id", "")
    passed = (
        result.get("success") is True
        and order_id.startswith("ORD-")
        and result.get("total", 0) > 0
        and result.get("status") == "confirmed"
    )
    print_result("create_order(3 items) — Place order", result, passed)
    return passed, order_id


async def test_get_order(router, order_id: str) -> bool:
    """Test 6: Check order status."""
    result = await router.execute(
        function_name="get_order",
        arguments={"order_id": order_id},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and result.get("order_id") == order_id
        and result.get("status") in ("confirmed", "preparing", "ready")
        and "items" in result
    )
    print_result(f"get_order('{order_id}') — Check status", result, passed)
    return passed


async def test_cancel_order(router, order_id: str) -> bool:
    """Test 7: Cancel an order."""
    result = await router.execute(
        function_name="cancel_order",
        arguments={"order_id": order_id, "reason": "Changed my mind"},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and result.get("status") == "cancelled"
        and result.get("refund") == "initiated"
    )
    print_result(f"cancel_order('{order_id}') — Cancel order", result, passed)
    return passed


async def test_get_payment_info(router) -> bool:
    """Test 8: Get payment details."""
    result = await router.execute(
        function_name="get_payment_info",
        arguments={},
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "upi_id" in result
        and "payment_methods" in result
    )
    print_result("get_payment_info() — Payment details", result, passed)
    return passed


async def test_invalid_function(router) -> bool:
    """Test 9: Invalid function name should raise error."""
    try:
        await router.execute(
            function_name="hack_the_system",
            arguments={},
            account=MOCK_TENANT,
        )
        print_result("Invalid function name — Should raise error", {}, False)
        return False
    except Exception as e:
        passed = "Unknown function" in str(e)
        print_result(
            "Invalid function name — Raises ActionRouterError",
            {"error": str(e)},
            passed,
        )
        return passed


async def test_json_string_arguments(router) -> bool:
    """Test 10: Arguments passed as JSON string (as DeepSeek sends them)."""
    result = await router.execute(
        function_name="check_menu",
        arguments='{"category": "Beverages"}',  # JSON string, not dict
        account=MOCK_TENANT,
    )

    passed = (
        result.get("success") is True
        and "items" in result
        and all(item["category"] == "Beverages" for item in result["items"])
    )
    print_result("check_menu(JSON string args) — DeepSeek-style call", result, passed)
    return passed


async def test_no_api_url(router) -> bool:
    """Test 11: Account with no API URL configured."""
    bad_account = {**MOCK_TENANT, "api_base_url": None}
    result = await router.execute(
        function_name="check_menu",
        arguments={},
        account=bad_account,
    )

    passed = (
        result.get("success") is False
        and "not configured" in result.get("error", "").lower()
    )
    print_result("No API URL configured — Graceful error", result, passed)
    return passed


async def test_nonexistent_order(router) -> bool:
    """Test 12: Get a non-existent order."""
    result = await router.execute(
        function_name="get_order",
        arguments={"order_id": "ORD-99999"},
        account=MOCK_TENANT,
    )

    passed = result.get("success") is False
    print_result("get_order('ORD-99999') — Non-existent order", result, passed)
    return passed


# ──────────────────────────────────────────────────────────────
# Main Runner
# ──────────────────────────────────────────────────────────────

async def main():
    # First check if mock API is running
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{MOCK_API_URL}/health")
            if resp.status_code != 200:
                raise Exception("Mock API not healthy")
            health = resp.json()
            print(f"  ✅ Mock API connected: {health['restaurant']} ({health['menu_items']} items)")
    except Exception:
        print("  ❌ Mock restaurant API is not running!")
        print(f"     Start it first:  python mock_restaurant_api.py")
        print(f"     Expected at:     {MOCK_API_URL}")
        sys.exit(1)

    # Import and initialize the Action Router
    from app.services.action_router import ActionRouter
    router = ActionRouter()

    print_header("Action Router Tests — All 6 Functions")
    print(f"  Target: {MOCK_API_URL}")

    results = []

    # Test 1-2: check_menu
    results.append(await test_check_menu(router))
    results.append(await test_check_menu_with_category(router))

    # Test 3-4: get_item_details
    results.append(await test_get_item_details(router))
    results.append(await test_get_item_details_by_id(router))

    # Test 5-7: create_order → get_order → cancel_order (sequential)
    passed, order_id = await test_create_order(router)
    results.append(passed)

    if order_id:
        results.append(await test_get_order(router, order_id))
        results.append(await test_cancel_order(router, order_id))
    else:
        print("\n  ⚠️  Skipping get_order and cancel_order (no order_id from create)")
        results.extend([False, False])

    # Test 8: get_payment_info
    results.append(await test_get_payment_info(router))

    # Test 9-12: Edge cases
    results.append(await test_invalid_function(router))
    results.append(await test_json_string_arguments(router))
    results.append(await test_no_api_url(router))
    results.append(await test_nonexistent_order(router))

    # Summary
    passed_count = sum(results)
    total_count = len(results)

    print_header("Test Summary")
    print(f"\n  Passed: {passed_count}/{total_count}")

    if passed_count == total_count:
        print("\n  🎉 ALL TESTS PASSED!")
    else:
        failed = [i + 1 for i, r in enumerate(results) if not r]
        print(f"\n  ❌ Failed tests: {failed}")

    print()
    return passed_count == total_count


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
