"""Browse Cartesia's voices for June, and hear one before you put its id in property.yaml.

    python scripts/voices.py                  # feminine English voices: id, name and description
    python scripts/voices.py --all            # every English voice
    python scripts/voices.py --search warm    # voices whose name or description matches
    python scripts/voices.py --hear VOICE_ID  # June's greeting in that voice, saved to var/ and played

Needs CARTESIA_API_KEY in .env. Each --hear spends a few Cartesia credits; listing is free.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.cli import _load_dotenv  # noqa: E402
from agent.config import load_property  # noqa: E402
from agent.voice import CartesiaVoice, VoiceError  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Browse and hear Cartesia voices for the agent.")
    parser.add_argument("--property", default="juniper-house")
    parser.add_argument("--all", action="store_true", help="every voice in the language, not only feminine ones")
    parser.add_argument("--search", help="only voices whose name or description matches this")
    parser.add_argument("--hear", metavar="VOICE_ID", help="say the agent's greeting in this voice")
    args = parser.parse_args()

    _load_dotenv(Path(".env"))
    config = load_property(args.property)
    try:
        if args.hear:
            voice = CartesiaVoice(config.voice.model_copy(update={"voice_id": args.hear}))
            path = Path("var") / f"voice-{args.hear[:8]}.mp3"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(voice.synthesize(config.agent.greeting))
            print(f"Saved {path}")
            if shutil.which("afplay"):  # macOS
                subprocess.run(["afplay", str(path)], check=False)
            return 0
        found = CartesiaVoice(config.voice).voices(gender=None if args.all else "feminine", query=args.search)
    except VoiceError as exc:
        print(f"Couldn't use Cartesia: {exc}", file=sys.stderr)
        return 1
    for voice in found:
        print(f"{voice['id']}  {voice.get('name', '')}")
        if voice.get("description"):
            print(f"    {voice['description'][:160]}")
    print(f"\n{len(found)} voices. Hear one with: python scripts/voices.py --hear VOICE_ID")
    return 0


if __name__ == "__main__":
    sys.exit(main())
