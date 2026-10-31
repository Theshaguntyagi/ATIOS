"""Offline quality check of the AI breakdown on real (anonymised) emails. Writes nothing to the DB.

    uv run python -m scripts.eval docs/eval/emails docs/eval/playbook.json

emails dir: one .txt file per email; first line = subject, rest = body.
playbook.json: {"client": "Acme", "rules": "...", "deliverable_templates": {"banner": {"hours": 4}}}

Reports, per email: valid?, attempts used, task count, roles, and the plan, plus totals.
Then have an AM grade each plan; the pilot target is >= 60% usable with minor edits.
"""

import json
import sys
from pathlib import Path

from pydantic import ValidationError

from app.config import get_settings
from app.contracts import DispatchPayload
from app.decompose import GatewayDecomposer, LlmPlan, TransportError, build_messages, extract_json
from app.enums import Source
from app.models import Client, Request


def evaluate(decomposer, client: Client, subject: str, body: str, max_attempts: int = 3) -> dict:
    req = Request(id=0, source=Source.MANUAL, external_id="eval",
                  raw_payload={"subject": subject, "body": body})
    messages = build_messages(client, req)
    last = ""
    for attempt in range(1, max_attempts + 1):
        reply = decomposer.complete(messages) or ""
        try:
            plan = LlmPlan.model_validate(extract_json(reply))
            DispatchPayload.model_validate({
                "request_id": 0, "summary": plan.summary, "priority": plan.priority,
                "tasks": [t.model_dump() | {"assignee_id": None} for t in plan.tasks]})
            return {"valid": True, "attempts": attempt, "plan": plan.model_dump(mode="json")}
        except (ValueError, ValidationError) as exc:
            last = str(exc)[:300]
            messages = [*messages, {"role": "assistant", "content": reply},
                        {"role": "user", "content": f"That reply was invalid: {last}\n"
                                                    "Return the corrected JSON object only."}]
    return {"valid": False, "attempts": max_attempts, "error": last}


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    emails, playbook_path = Path(sys.argv[1]), Path(sys.argv[2])
    pb = json.loads(playbook_path.read_text("utf-8"))
    client = Client(name=pb.get("client", "Client"),
                    playbook={k: v for k, v in pb.items() if k != "client"})
    decomposer = GatewayDecomposer(get_settings())

    results = []
    for f in sorted(emails.glob("*.txt")):
        subject, _, body = f.read_text("utf-8").partition("\n")
        try:
            r = evaluate(decomposer, client, subject.strip(), body.strip())
        except TransportError as exc:
            r = {"valid": False, "attempts": 0, "error": f"gateway: {exc}"}
        r["file"] = f.name
        results.append(r)
        tasks = r.get("plan", {}).get("tasks", [])
        print(f"{f.name:<30} {'OK ' if r['valid'] else 'BAD'} attempts={r['attempts']} "
              f"tasks={len(tasks)} roles={sorted({t['role'] for t in tasks})}")

    ok = sum(r["valid"] for r in results)
    first = sum(r["valid"] and r["attempts"] == 1 for r in results)
    print(f"\n{ok}/{len(results)} valid ({first} on the first try)")
    out = emails.parent / "eval_results.json"
    out.write_text(json.dumps(results, indent=2), "utf-8")
    print(f"plans written to {out} for AM grading")


if __name__ == "__main__":
    main()
