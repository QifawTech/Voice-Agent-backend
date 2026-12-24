import os as _live_os
import sys as _live_sys

# Live check: talks to real services with the real .env. Never runs on its own,
# so a CI loop over test_*.py cannot spend money or reach real people.
if _live_os.environ.get("ALLOW_LIVE_CALLS") != "1":
    print("skipped: live check against real services. Set ALLOW_LIVE_CALLS=1 to run it by hand.")
    _live_sys.exit(0)

import asyncio
from app.services.speech_service import SpeechService
from app.logger import get_logger

async def main():
    try:
        speech = SpeechService()
        audio = await speech.synthesize("Hello, testing the audio.", language="en")
        print(f"Success! Audio length: {len(audio)} bytes")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
