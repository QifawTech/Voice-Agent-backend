import asyncio
from httpx import AsyncClient, ASGITransport
import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
from app.main import app

async def test_auth_flow():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Register
        print("--- Testing Register ---")
        # NOTE: "role" is intentionally absent. /register ignores it and always
        # creates a tenant_admin. Super-admins come from create_super_admin.py.
        register_payload = {
            "email": "admin@example.com",
            "password": "securepassword123",
            "full_name": "Admin User",
        }
        r = await client.post("/api/v1/auth/register", json=register_payload)
        print("Register Status:", r.status_code)
        print("Register Response:", r.json())

        # 2. Duplicate Register (Edge Case)
        print("\n--- Testing Duplicate Register ---")
        r = await client.post("/api/v1/auth/register", json=register_payload)
        print("Duplicate Register Status:", r.status_code)
        print("Duplicate Register Response:", r.json())

        # 3. Login
        print("\n--- Testing Login ---")
        login_payload = {
            "email": "admin@example.com",
            "password": "securepassword123"
        }
        r = await client.post("/api/v1/auth/login", json=login_payload)
        print("Login Status:", r.status_code)
        print("Login Response:", r.json())
        token = r.json().get("access_token")

        # 4. Wrong Password (Edge Case)
        print("\n--- Testing Wrong Password ---")
        wrong_login_payload = {
            "email": "admin@example.com",
            "password": "wrongpassword"
        }
        r = await client.post("/api/v1/auth/login", json=wrong_login_payload)
        print("Wrong Password Status:", r.status_code)
        print("Wrong Password Response:", r.json())

        # 5. Protected Route (/me)
        print("\n--- Testing Protected Route (/me) ---")
        headers = {"Authorization": f"Bearer {token}"}
        r = await client.get("/api/v1/auth/me", headers=headers)
        print("/me Status:", r.status_code)
        print("/me Response:", r.json())

        # 6. Invalid Token (Edge Case)
        print("\n--- Testing Invalid Token ---")
        headers = {"Authorization": f"Bearer invalid_token"}
        r = await client.get("/api/v1/auth/me", headers=headers)
        print("Invalid Token Status:", r.status_code)
        print("Invalid Token Response:", r.json())

if __name__ == "__main__":
    asyncio.run(test_auth_flow())
