import json
import os
import re
import time
from typing import List, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from prompts import BUILDER_PROMPT, FIXER_PROMPT, PLANNER_PROMPT, REVIEWER_PROMPT

load_dotenv(override=True)

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

client = genai.Client(api_key=API_KEY) if API_KEY else None


class AppPlan(BaseModel):
    app_name: str
    summary: str
    layout_sections: List[str] = Field(default_factory=list)
    data_fields: List[str] = Field(default_factory=list)
    interactive_actions: List[str] = Field(default_factory=list)
    design_notes: str = ""


class ReviewResult(BaseModel):
    approved: bool
    score: int = 8
    issues: List[str] = Field(default_factory=list)
    summary: str


def _retry_call(fn):
    last_err = None
    for attempt in range(3):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if "503" in str(e) or "UNAVAILABLE" in str(e):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err


def _call_json(system_prompt: str, contents: str, schema, temperature: float = 0.2):
    def _do():
        res = client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                response_schema=schema,
                temperature=temperature,
            ),
        )
        return schema.model_validate_json(res.text)

    return _retry_call(_do)


def _call_html(system_prompt: str, contents: str, temperature: float = 0.35) -> str:
    def _do():
        res = client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=temperature,
            ),
        )
        return _extract_html(res.text or "")

    return _retry_call(_do)


def _extract_html(text: str) -> str:
    cleaned = re.sub(r"^```(?:html)?\s*", "", text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    idx = cleaned.lower().find("<!doctype html")
    if idx != -1:
        cleaned = cleaned[idx:]
    return cleaned


def _static_qa_checks(html: str) -> List[str]:
    low = html.lower()
    issues = []
    if "<!doctype html" not in low:
        issues.append("Missing <!DOCTYPE html> declaration.")
    if "<script" not in low or "</script>" not in low:
        issues.append("Missing complete <script> block.")
    if "</html>" not in low:
        issues.append("HTML document looks truncated (missing </html>).")
    for bad in ("localstorage", "sessionstorage"):
        if bad in low:
            issues.append(f"Uses forbidden {bad} (blocked inside sandboxed iframe).")
    for fn_name in ("alert(", "confirm(", "prompt("):
        if re.search(rf"\b{re.escape(fn_name)}", low):
            issues.append(f"Uses forbidden {fn_name}) popup (blocked inside sandboxed iframe).")
    return issues


def run_build_pipeline(
    prompt: str,
    existing_html: Optional[str] = None,
    existing_plan: Optional[dict] = None,
) -> dict:
    trace = []

    if not client:
        return {
            "ok": False,
            "error": "GEMINI_API_KEY is missing in .env. Add it and restart the server.",
            "trace": [],
        }

    is_iteration = bool(existing_html and existing_html.strip())

    try:
        # 1) PLANNER AGENT
        t0 = time.perf_counter()
        if is_iteration and existing_plan:
            plan_input = (
                f"Existing plan: {json.dumps(existing_plan)}\n"
                f"User requested change: {prompt}\n"
                "Update the plan to incorporate the change cleanly."
            )
        else:
            plan_input = f"Build request: {prompt}"

        plan: AppPlan = _call_json(PLANNER_PROMPT, plan_input, AppPlan, temperature=0.25)
        trace.append({
            "agent": "Planner",
            "status": "done",
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "summary": f"Planned '{plan.app_name}' ({len(plan.layout_sections)} sections, {len(plan.interactive_actions)} actions).",
        })

        # 2) BUILDER AGENT
        t0 = time.perf_counter()
        if is_iteration:
            build_input = (
                f"Updated plan: {plan.model_dump_json()}\n"
                f"User requested change: {prompt}\n"
                f"Existing HTML app to modify (keep all working features and apply the requested change):\n{existing_html}"
            )
        else:
            build_input = (
                f"User request: {prompt}\n"
                f"Architecture plan: {plan.model_dump_json()}\n"
                "Build the complete working app now."
            )

        html = _call_html(BUILDER_PROMPT, build_input, temperature=0.35)
        trace.append({
            "agent": "Builder",
            "status": "updated" if is_iteration else "built",
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "summary": f"{'Updated' if is_iteration else 'Generated'} self-contained app ({len(html):,} bytes).",
        })

        # 3) REVIEWER AGENT (Static Rules + LLM QA)
        t0 = time.perf_counter()
        static_issues = _static_qa_checks(html)
        review_input = (
            f"User request: {prompt}\n"
            f"Plan: {plan.model_dump_json()}\n"
            f"Static check issues found: {json.dumps(static_issues)}\n"
            f"Generated HTML:\n{html}"
        )
        review: ReviewResult = _call_json(REVIEWER_PROMPT, review_input, ReviewResult, temperature=0.1)
        all_issues = list(dict.fromkeys(static_issues + review.issues))
        approved = review.approved and not static_issues

        trace.append({
            "agent": "Reviewer",
            "status": "approved" if approved else "issues_found",
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "summary": f"Score {review.score}/10 — {review.summary}" + (
                f" | Issues: {'; '.join(all_issues[:3])}" if all_issues else ""
            ),
        })

        # 4) AUTO-FIX AGENT (Runs automatically only if Reviewer caught issues)
        if not approved and all_issues:
            t0 = time.perf_counter()
            fix_input = (
                f"Plan: {plan.model_dump_json()}\n"
                f"Issues to fix: {json.dumps(all_issues)}\n"
                f"Broken HTML:\n{html}"
            )
            html = _call_html(FIXER_PROMPT, fix_input, temperature=0.2)
            recheck_issues = _static_qa_checks(html)
            trace.append({
                "agent": "Fixer",
                "status": "repaired" if not recheck_issues else "partial",
                "duration_ms": int((time.perf_counter() - t0) * 1000),
                "summary": (
                    f"Auto-repaired {len(all_issues)} issue(s); static QA now passes ({len(html):,} bytes)."
                    if not recheck_issues
                    else f"Auto-repair ran; remaining static check notes: {'; '.join(recheck_issues)}"
                ),
            })

        return {
            "ok": True,
            "plan": plan.model_dump(),
            "html": html,
            "review": review.model_dump(),
            "trace": trace,
        }
    except Exception as e:
        print("APP BUILDER AGENT ERROR:", repr(e))
        trace.append({
            "agent": "System",
            "status": "error",
            "duration_ms": 0,
            "summary": f"{type(e).__name__}: {e}",
        })
        return {
            "ok": False,
            "error": f"{type(e).__name__}: Check VS Code terminal for details.",
            "trace": trace,
        }