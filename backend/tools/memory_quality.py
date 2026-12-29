"""How many questions does the memory of a live Fubala answer? Reads only.

Run from backend/:
    FUBALA_API_TOKEN=... uv run python tools/memory_quality.py QUESTIONS.json --url URL [--min N]

A question is found when its answer is in the coordinator start pack of its
project or in the first five search results.

Exit codes: 0 = OK, 1 = below --min, 2 = bad file, unknown project or failed call.
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

SEARCH_LIMIT = 40  # room for 20 texts next to 20 facts
TOP = 5
DEPTHS = (1, TOP, 20)
MIN_ID_CHARS = 8  # shorter prefixes match by chance
MAX_PHRASING_CHARS = 200
# a full pack line; a short line has no source and does not hold the answer
_FULL_LINE = re.compile(r"- (m-\S+) .*\(source: (.*?); confirmed -?\d+d ago\)")
_DATE = re.compile(r", \d{4}-\d{2}-\d{2}$")


class Failed(Exception):
    """Ends the run with exit code 2."""


def load_questions(path: str) -> list[dict]:
    try:
        questions = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Failed(f"bad file: {type(e).__name__}") from None
    if not isinstance(questions, list) or not questions:
        raise Failed("bad file: not a non-empty JSON list")
    for number, q in enumerate(questions, start=1):
        bad = f"bad file: question {number}:"
        if not isinstance(q, dict):
            raise Failed(f"{bad} not an object")
        for key in ("nl", "en", "project"):
            if not isinstance(q.get(key), str) or not q[key].strip():
                raise Failed(f"{bad} {key} is empty")
        for key in ("nl", "en"):
            if len(q[key]) > MAX_PHRASING_CHARS:
                raise Failed(f"{bad} {key} is over {MAX_PHRASING_CHARS} characters")
        for key in ("stories", "facts"):
            if not isinstance(q.get(key), list) or not all(isinstance(v, str) for v in q[key]):
                raise Failed(f"{bad} {key} is not a list of strings")
        if not q["stories"] and not q["facts"]:
            raise Failed(f"{bad} stories and facts are both empty")
        if any(len(story) < MIN_ID_CHARS for story in q["stories"]):
            raise Failed(f"{bad} a story reference is under {MIN_ID_CHARS} characters")
    return questions


def _same_story(found: str | None, right: str) -> bool:
    if not found:
        return False
    short, long = sorted((found, right), key=len)
    return short == long or (len(short) >= MIN_ID_CHARS and long.startswith(short))


def _right(question: dict, fact_id: str | None, story_id: str | None) -> bool:
    return fact_id in question["facts"] or any(
        _same_story(story_id, story) for story in question["stories"]
    )


def full_lines(pack: str) -> list[tuple[str, str | None]]:
    """(fact id, source id) of the facts the pack shows in full."""
    found = []
    for line in pack.splitlines():
        if match := _FULL_LINE.match(line):
            source = _DATE.sub("", match[2]).split()
            found.append((match[1], source[-1] if len(source) > 1 else None))
    return found


def _rank(question: dict, hits: list[dict]) -> int | None:
    for rank, hit in enumerate(hits, start=1):
        if hit["type"] == "fact":
            right = _right(question, hit["id"], hit["source"].get("id"))
        else:
            right = _right(question, None, hit["story_id"])
        if right:
            return rank
    return None


def ask(client: httpx.Client, base: str, headers: dict, number: int, question: dict) -> dict:
    """One pack call and one search call."""
    where = f"question {number}: pack"
    started = time.perf_counter()
    try:
        res = client.get(
            f"{base}/pack",
            params={"project": question["project"], "role": "coordinator"},
            headers=headers,
        )
        if res.status_code != 200:
            raise Failed(f"{where} failed with status {res.status_code}")
        body = res.json()
        pack, tokens = body["pack"], body["tokens"]
        if "Unknown or ambiguous project" in pack.splitlines():
            raise Failed(f"{where} status 200: unknown or ambiguous project")
        where = f"question {number}: search"
        res = client.post(
            f"{base}/search",
            json={"phrasings": [question["nl"], question["en"]], "limit": SEARCH_LIMIT},
            headers=headers,
        )
        if res.status_code not in (200, 503):
            raise Failed(f"{where} failed with status {res.status_code}")
        # a session would get no answer either
        hits = res.json()["hits"] if res.status_code == 200 else []
        return {
            "ms": round((time.perf_counter() - started) * 1000),
            "tokens": tokens,
            "in_pack": any(_right(question, *line) for line in full_lines(pack)),
            "rank": _rank(question, hits),
            "text_rank": _rank(question, [h for h in hits if h["type"] != "fact"]),
            "error": "error 503" if res.status_code == 503 else None,
        }
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as e:
        # the type only: the message of a bad header holds the token
        raise Failed(f"{where} failed: {type(e).__name__}") from None


def _within(results: list[dict], key: str, depth: int) -> int:
    return sum(r[key] is not None and r[key] <= depth for r in results)


def _depths(results: list[dict], key: str) -> str:
    return ", ".join(f"first {d}: {_within(results, key, d)}" for d in DEPTHS)


def report(questions: list[dict], results: list[dict]) -> tuple[int, list[str]]:
    total = len(results)
    missed = [
        (number, q)
        for number, (q, r) in enumerate(zip(questions, results, strict=True), start=1)
        if not (r["in_pack"] or (r["rank"] is not None and r["rank"] <= TOP))
    ]
    found = total - len(missed)
    lines = [f"{found} of {total} found"]
    for number, r in enumerate(results, start=1):
        in_pack = "in pack" if r["in_pack"] else "not in pack"
        search = r["error"] or (f"rank {r['rank']}" if r["rank"] else "not found")
        lines.append(f"{number}: {in_pack}, search {search}, {r['ms']} ms")
    lines.append(f"Search only: {_depths(results, 'rank')}")
    lines.append(
        f"Texts alone: {_within(results, 'text_rank', TOP)} of {total} in the first five; "
        f"{_depths(results, 'text_rank')}"
    )
    tokens = {q["project"]: r["tokens"] for q, r in zip(questions, results, strict=True)}
    lines.append("Pack tokens: " + ", ".join(f"{p} {n}" for p, n in tokens.items()))
    if missed:
        lines.append("Missed:")
        lines += [f"- {number}: {q['nl']}" for number, q in missed]
    else:
        lines.append("Missed: none")
    return found, lines


def main(argv: list[str] | None = None, client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("questions", help="JSON file with the questions")
    parser.add_argument("--url", required=True, help="base address of the Fubala")
    parser.add_argument("--min", type=int, help="exit 1 when fewer questions are found")
    args = parser.parse_args(argv)
    # b20de3f1 leaves calls with this header out of the use counts
    headers = {"X-Fubala-Uncounted": "1"}
    if token := os.environ.get("FUBALA_API_TOKEN", "").strip():
        headers["Authorization"] = f"Bearer {token}"
    base = f"{args.url.rstrip('/')}/api/v1/memory"
    own = None
    try:
        questions = load_questions(args.questions)
        if client is None:
            client = own = httpx.Client(timeout=30)
        results = [
            ask(client, base, headers, number, q) for number, q in enumerate(questions, start=1)
        ]
    except Failed as e:
        print(e, file=sys.stderr)
        return 2
    finally:
        if own:
            own.close()
    found, lines = report(questions, results)
    print("\n".join(lines))
    return 1 if args.min is not None and found < args.min else 0


if __name__ == "__main__":
    sys.exit(main())
