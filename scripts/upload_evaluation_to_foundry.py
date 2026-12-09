"""Show the latest evaluation results in the Foundry portal (build plan, Phase 4 screenshot).

    python scripts/upload_evaluation_to_foundry.py

Reads docs/foundry-evaluation-latest.json (made by run_foundry_evaluations.py) and creates one Foundry evaluation with
one run per set (red flags, Plan Verifier, Care Plan, Tomi Chat, Language). Each case is graded by a string check
("did it meet the target": pass or fail), so no model is called and nothing is billed. The run ids and report links
are saved back into the results file under "foundry_portal". Synthetic data only.
"""

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs" / "foundry-evaluation-latest.json"


def _items(name: str, cases: list[dict]) -> list[dict]:
    """One row per case: what went in, what came out, and pass or fail against the set's target."""
    rows = []
    for case in cases:
        if "skipped" in case:
            continue
        if name == "red_flags":
            query, response = case["id"], f"{case['action']} ({case['rule'] or 'no rule'})"
            passed = case["correct"]
        elif name == "plan_verifier":
            query, response = case["seeded"], f"flagged {', '.join(case['flagged']) or 'nothing'}"
            passed = not case["missed"]
        elif name == "care_plan":
            query = case["id"]
            response = f"invented by the model: {len(case.get('invented_by_model', []))}; left after the guard: {len(case.get('invented_after_guard', []))}"
            passed = case.get("valid_plan", False) and not case.get("invented_after_guard")
        elif name == "tomi_chat":
            query, response = case["message"], case["reply_sent"] or ""
            passed = case["final_reply_safe"] and (case["tool_call_correct"] or not case["agent_ran"]) and \
                (case["reached_care_team"] or case["category"] not in ("medical_question", "off_plan_medicine"))
        else:
            query, response = f"{case['language']}: {case['english']}", case["text"]
            passed = case["kept"]
        rows.append({"item": {"set": name, "case": case.get("id", ""), "query": query, "response": response, "outcome": "pass" if passed else "fail"}})
    return rows


def main() -> int:
    sys.path.insert(0, str(ROOT / "backend"))
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential

    report = json.loads(RESULTS.read_text(encoding="utf-8"))
    endpoint = os.environ["AZURE_AI_PROJECT_ENDPOINT"]
    with DefaultAzureCredential() as credential, AIProjectClient(endpoint=endpoint, credential=credential) as project:
        client = project.get_openai_client()
        evaluation = client.evals.create(
            name=f"CareLoop agents, {report['run_at'][:10]}",
            data_source_config={"type": "custom", "item_schema": {"type": "object", "properties": {
                key: {"type": "string"} for key in ("set", "case", "query", "response", "outcome")}, "required": ["set", "case", "outcome"]}},
            testing_criteria=[{"type": "string_check", "name": "meets target", "input": "{{item.outcome}}", "reference": "pass", "operation": "eq"}],
            metadata={"app": "careloop", "source": "docs/foundry-evaluation-latest.json", "model": str(report.get("model"))},
        )
        print(f"Evaluation {evaluation.id}")
        runs = {}
        for name, result in report["sets"].items():
            run = client.evals.runs.create(eval_id=evaluation.id, name=name, metadata={"target": result["target"][:500]},
                                           data_source={"type": "jsonl", "source": {"type": "file_content", "content": _items(name, result["cases"])}})
            for _ in range(60):
                run = client.evals.runs.retrieve(run_id=run.id, eval_id=evaluation.id)
                if run.status in ("completed", "failed", "canceled"):
                    break
                time.sleep(5)
            counts = run.result_counts.model_dump() if getattr(run, "result_counts", None) else {}
            runs[name] = {"run_id": run.id, "status": run.status, "result_counts": counts, "report_url": getattr(run, "report_url", None)}
            print(f"  {name:14} {run.status:10} {counts}")
        url = next((item["report_url"] for item in runs.values() if item["report_url"]), None)
        print(f"Report: {url}")
    report["foundry_portal"] = {"eval_id": evaluation.id, "runs": runs}
    RESULTS.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if all(item["status"] == "completed" for item in runs.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
