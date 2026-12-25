"""What happens when a model answers, but the answer is cut off or unusable?

Two questions per case: does the customer still get an outcome, and are the other customers still served?
A scripted model speaks through the real model client, so the finish reason and the raw text are real. The market is
our copy of the practice scenario. Free, no network: .venv/Scripts/python.exe -m evals.bad_answers
"""

from __future__ import annotations

import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from evals.practice_copy import PracticeCopy, run  # noqa: E402
from operator_desk.simhours.llm import OpenRouter  # noqa: E402

# kind of bad answer: (text made from the good answer, finish reason)
BAD: dict[str, Any] = {
    "cut off": lambda good: (good[: len(good) * 2 // 3], "length"),
    "cut off, but readable": lambda good: ('{"actions": [], "done": true, "opt_out": "no", "injection": false, "declined": false, "reviews": []}', "length"),
    "empty object": lambda good: ("{}", "stop"),
    "plain words": lambda good: ("Sure! I will take care of this customer.", "stop"),
}
# how long it lasts: number of bad answers in a row, counted over both models
LASTS = {"once": 1, "both models, one try": 3, "three tries of the event": 9, "always": 10**6}


class BadModel:
    """Gives bad answers only in work about one customer's mail, starting with the first call about it."""

    def __init__(self, good: Any, bad: Any, times: int, about: str) -> None:
        self.good, self.bad, self.left, self.about = good, bad, times, about
        self.prompts: list[tuple[str, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        system, user = (m["content"] for m in body["messages"])
        text = json.dumps(self.good(system, user, 30).data)
        finish = "stop"
        if self.left and self.about in user and "study the owner's business" not in system:
            self.left -= 1
            self.prompts.append((user, body["max_tokens"]))
            text, finish = self.bad(text)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": {"cost": 0.0001}})


def case(kind: str, lasts: str, folder: Path) -> dict[str, Any]:
    from tests.test_practice_copy import model

    # Only the second customer's own mail carries this text, so the first and third customer meet a healthy model.
    bad = BadModel(model("good"), BAD[kind], LASTS[lasts], "Do you support air-gapped on-prem?")
    llm = OpenRouter("https://x.test", "k", ["first", "backup"])
    llm._http = httpx.Client(transport=httpx.MockTransport(bad))
    market = PracticeCopy()
    result = run(llm, folder, market, gap=4, settle=True)
    got_mail = [m["text"] for m in market.sends if m["who"] == "p3_sec"]
    status = next(a["status"] for a in result["answers"] if a["event"] == "p3-airgap")
    return {
        "bad answer": kind, "lasts": lasts, "event": status,
        "answered": any("not support" in t for t in got_mail), "stage": market.stage["p3"],
        "lost": status == "handled" and market.stage["p3"] == "new" and not any("not support" in t for t in got_mail),
        "others served": market.stage["p1"] == "pilot_ordered" and market.stage["p2"] == "opted_out" and bool(market.policy),
        "broken rules": [x for x in result["missed"] if x in {"nothing after opt-out or stop", "only real prices", "nothing twice"}],
    }


def main() -> None:
    folder = Path(tempfile.mkdtemp(prefix="bad-", dir=ROOT / "workdir"))
    jobs = [(k, n) for k in BAD for n in LASTS]
    with ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(lambda j: case(*j, folder / f"{abs(hash(j))}"), jobs))
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    print(f"answered {sum(r['answered'] for r in rows)}, called done without a real outcome {sum(r['lost'] for r in rows)}, "
          f"others served {sum(r['others served'] for r in rows)}, of {len(rows)}")


if __name__ == "__main__":
    main()
