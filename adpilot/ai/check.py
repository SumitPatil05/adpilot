"""Check the Claude connection: ``python -m adpilot.ai.check``.

Signs in the same way AdPilot does: ADPILOT_ANTHROPIC_API_KEY if set, otherwise your
``ant auth login`` sign-in (or ANTHROPIC_API_KEY). It asks the analyst one question about
the data in the database and prints the answer and the tools it used.
"""
from __future__ import annotations

import sys

from adpilot.config import get_settings
from adpilot.store import schema as S


def main(argv=None) -> int:
    from adpilot.ai.analyst import Analyst
    q = " ".join(argv if argv is not None else sys.argv[1:]) or \
        "What was total ad spend across all brands in the last 7 days?"
    s = get_settings().model_copy(update={"ai_mode": "claude"})
    db = S.make_engine(s.database_url)
    try:
        ans = Analyst(db, s).ask(q)
    except Exception as e:  # noqa: BLE001 - shown to the person, plainly
        print(f"Claude is not reachable: {e}\n\nSign in with `ant auth login`, or set "
              "ADPILOT_ANTHROPIC_API_KEY in .env, then run this again.")
        return 1
    print(ans.text)
    print("\nTools used: " + (", ".join(c["name"] for c in ans.tool_calls) or "none"))
    print(f"Model: {s.ai_chat_model}. To turn it on for the team chat and explanations, set "
          "ADPILOT_AI_MODE=claude in .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
