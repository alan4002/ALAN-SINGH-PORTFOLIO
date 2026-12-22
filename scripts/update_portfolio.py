"""
Daily AI update of portfolio.json and suggestions.json using Google Gemini.

- Retries temporary errors with exponential backoff and jitter.
- Falls back to backup models.
- Validates everything in temporary files before replacing the real ones.
- If anything fails, your current files stay exactly as they were.
- Writes a readable report, and can raise a GitHub Issue or send an email.
"""
import copy
import glob
import http.client
import json
import os
import random
import re
import shutil
import smtplib
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage


def env(name, default):
    return (os.environ.get(name) or "").strip() or default


PRIMARY_MODEL = env("GEMINI_MODEL", "gemini-3.8-flash")
BACKUP_MODELS = env("GEMINI_BACKUP_MODELS", "gemini-3.5-flash-lite,gemini-3.6-flash")
BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models/"

PORTFOLIO_FILE = "portfolio.json"
SUGGESTIONS_FILE = "suggestions.json"
STATUS_FILE = "automation_status.json"
BACKUP_DIR = "backups"
JOBS_GLOB = "data/jobs/*.txt"
MAX_JOB_CHARS = 6000
MAX_INTRO = 400
MAX_DESC = 300
MAX_SUGGESTIONS = 6

BACKOFF = [30, 60, 120, 240, 300]   # seconds before retry 1..5
TEMPORARY = {408, 429, 500, 502, 503, 504}
MAX_BAD_REPLIES = 2                 # unusable answers before changing model
REQUEST_TIMEOUT = 120
RUN_BUDGET = 60 * 60                # stop trying after one hour
ISSUE_TITLE = "AI portfolio update is failing"

PROMPT = """You are helping a student keep their portfolio aligned with the job market.

You get (1) the student's current portfolio content as JSON and (2) several real job descriptions.

STRICT RULES
- Use ONLY skills, tools, projects and facts that already appear in the portfolio JSON. Never invent skills, projects, employers, numbers, certificates or achievements.
- "skills": return the SAME categories and the SAME skill names. You may only change the ORDER (put the skills most relevant to the job descriptions first). Do not add, remove or rename anything.
- "intro": rewrite in at most 350 characters. Plain, honest, professional English. Highlight strengths that match the jobs, but only real ones.
- "projects": for each project return its exact "name" and a rewritten "description" of at most 250 characters. Highlight relevant technologies that the project really uses.
- "suggestions": up to 6 skills or tools that appear often in the job descriptions but are NOT in the student's skills. For each give "skill" and a short "reason" (at most 120 characters). These are advice for the student, not claims about them.
- Reply with ONLY valid JSON in exactly this shape and nothing else:
{
  "intro": "...",
  "skills": {"Category name": ["skill", "skill"]},
  "projects": [{"name": "...", "description": "..."}],
  "suggestions": [{"skill": "...", "reason": "..."}]
}

PORTFOLIO JSON:
%s

JOB DESCRIPTIONS:
%s
"""


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def safe_view(portfolio):
    """Only the parts the AI is allowed to see. No email, phone or links."""
    return {
        "intro": portfolio.get("intro", ""),
        "skills": portfolio.get("skills", {}),
        "projects": [
            {
                "name": p.get("name", ""),
                "description": p.get("description", ""),
                "tech": p.get("tech", []),
                "features": p.get("features", []),
            }
            for p in portfolio.get("projects", [])
        ],
    }


def read_jobs():
    files = sorted(glob.glob(JOBS_GLOB))
    texts = []
    for i, path in enumerate(files, 1):
        with open(path, encoding="utf-8", errors="ignore") as f:
            text = f.read().strip()[:MAX_JOB_CHARS]
        if text:
            texts.append(f"--- JOB {i} ---\n{text}")
    return texts


def parse_ai_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"AI did not return valid JSON ({e})")


def validate_and_merge(original, result):
    """Returns (new_portfolio, suggestions). Raises ValueError if anything is off."""
    if not isinstance(result, dict):
        raise ValueError("AI result is not a JSON object")

    # intro
    intro = result.get("intro")
    if not isinstance(intro, str) or not intro.strip() or len(intro) > MAX_INTRO:
        raise ValueError("intro is missing, empty or too long")

    # skills: same categories, same skills, order may change
    orig_skills = original.get("skills", {})
    new_skills = result.get("skills")
    if not isinstance(new_skills, dict) or set(new_skills) != set(orig_skills):
        raise ValueError("skills categories were added, removed or renamed")
    for cat, items in orig_skills.items():
        got = new_skills[cat]
        if not isinstance(got, list) or sorted(map(str, got)) != sorted(map(str, items)):
            raise ValueError(f"skills in '{cat}' were added, removed or renamed")

    # projects: same names, new descriptions
    orig_projects = original.get("projects", [])
    new_projects = result.get("projects")
    if not isinstance(new_projects, list):
        raise ValueError("projects is not a list")
    desc_by_name = {}
    for p in new_projects:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str) or not isinstance(p.get("description"), str):
            raise ValueError("a project entry is malformed")
        if not p["description"].strip() or len(p["description"]) > MAX_DESC:
            raise ValueError(f"description for '{p['name']}' is empty or too long")
        desc_by_name[p["name"]] = p["description"].strip()
    if set(desc_by_name) != {p["name"] for p in orig_projects}:
        raise ValueError("project names do not match your original projects")

    # suggestions
    have = {str(s).lower() for items in orig_skills.values() for s in items}
    suggestions = []
    for s in (result.get("suggestions") or [])[:MAX_SUGGESTIONS]:
        if isinstance(s, dict) and isinstance(s.get("skill"), str) and isinstance(s.get("reason"), str):
            if s["skill"].strip() and s["skill"].lower() not in have:
                suggestions.append({"skill": s["skill"].strip(), "reason": s["reason"].strip()[:160]})

    merged = copy.deepcopy(original)
    merged["intro"] = intro.strip()
    merged["skills"] = {cat: new_skills[cat] for cat in new_skills}
    for p in merged.get("projects", []):
        p["description"] = desc_by_name[p["name"]]
    return merged, suggestions


def log(message):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S} UTC] {message}", flush=True)


def today_ist():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")


class GiveUp(Exception):
    """A problem that trying again (or another model) will not fix."""


class ModelFailed(Exception):
    """This model did not work; the next one may."""


def clean(text, key):
    """Never let the API key appear in logs or reports."""
    text = str(text).replace(key, "***") if key else str(text)
    return " ".join(text.split())[:300]


def error_details(e, key):
    """Returns (message, seconds Google asked us to wait or None)."""
    try:
        raw = e.read().decode("utf-8", errors="ignore")
    except Exception:
        raw = ""
    wait = None
    header = (e.headers or {}).get("Retry-After")
    if header and str(header).isdigit():
        wait = int(header)
    found = re.search(r'"retryDelay"\s*:\s*"(\d+)', raw)
    if wait is None and found:
        wait = int(found.group(1))
    try:
        message = json.loads(raw)["error"]["message"]
    except Exception:
        message = raw or str(e.reason)
    if "API_KEY_INVALID" in raw:
        message = "API key not valid. " + message
    return clean(message, key), wait


def is_key_problem(code, message):
    return code == 401 or (code in (400, 403) and "api key" in message.lower())


def check_model(model, key):
    """Ask Google whether this model exists for your key."""
    req = urllib.request.Request(BASE_URL + model, headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            methods = json.loads(resp.read().decode("utf-8")).get("supportedGenerationMethods", [])
    except urllib.error.HTTPError as e:
        message, _ = error_details(e, key)
        if is_key_problem(e.code, message):
            raise GiveUp(f"HTTP {e.code}: {message}")
        if e.code in (403, 404):
            raise ModelFailed(f"not available for this key (HTTP {e.code}: {message})")
        log(f"Could not check {model} (HTTP {e.code}). Trying it anyway.")
        return
    except (OSError, ValueError, http.client.HTTPException) as e:
        log(f"Could not check {model} ({clean(e, key)}). Trying it anyway.")
        return
    if "generateContent" not in methods:
        raise ModelFailed("does not support generateContent")
    log(f"{model} is available.")


def request_reply(model, prompt, key):
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + model + ":generateContent", data=body, method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidate = data["candidates"][0]
    if candidate.get("finishReason", "STOP") != "STOP":
        raise ValueError(f"answer was cut off ({candidate['finishReason']})")
    return "".join(p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought"))


def try_model(model, prompt, original, key, deadline, record):
    """Returns (portfolio, suggestions) or raises ModelFailed / GiveUp."""
    check_model(model, key)
    bad_replies = 0
    for attempt in range(1, len(BACKOFF) + 2):
        if time.monotonic() > deadline:
            raise ModelFailed("the one hour time limit for this run was reached")
        record["attempts"] = attempt
        log(f"{model}: attempt {attempt} of {len(BACKOFF) + 1}")
        asked = None
        try:
            reply = request_reply(model, prompt, key)
            merged, suggestions = validate_and_merge(original, parse_ai_json(reply))
            log("Google answered and the content passed all safety checks.")
            return merged, suggestions
        except urllib.error.HTTPError as e:
            message, asked = error_details(e, key)
            record["codes"].append(str(e.code))
            reason = f"HTTP {e.code}: {message}"
            log(f"{model}: {reason}")
            if is_key_problem(e.code, message):
                raise GiveUp(reason)
            if e.code == 400:
                raise GiveUp("Google rejected the request. " + reason)
            if e.code not in TEMPORARY:
                raise ModelFailed(reason)
            if asked and asked > 600:
                raise ModelFailed(f"{reason} (Google asks to wait {asked}s, probably a quota limit)")
        except (OSError, http.client.HTTPException) as e:
            record["codes"].append("network")
            reason = f"network problem or timeout: {clean(e, key)}"
            log(f"{model}: {reason}")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            record["codes"].append("bad reply")
            reason = f"unusable answer: {clean(e, key)}"
            log(f"{model}: {reason}. Nothing was saved.")
            bad_replies += 1
            if bad_replies >= MAX_BAD_REPLIES:
                raise ModelFailed(reason)
        if attempt <= len(BACKOFF):
            wait = max(BACKOFF[attempt - 1], asked or 0) + random.uniform(0, 10)
            log(f"Waiting {wait:.0f}s before retrying.")
            time.sleep(wait)
    raise ModelFailed(reason)


def generate(prompt, original, key, records):
    models = [PRIMARY_MODEL] + [m.strip() for m in BACKUP_MODELS.split(",") if m.strip()]
    models = list(dict.fromkeys(models))
    deadline = time.monotonic() + RUN_BUDGET
    log(f"Primary model: {models[0]}. Backups: {', '.join(models[1:]) or 'none'}")
    for number, model in enumerate(models):
        if number:
            log(f"BACKUP MODEL ACTIVATED: {model}")
        record = {"model": model, "attempts": 0, "codes": [], "reason": ""}
        records.append(record)
        try:
            merged, suggestions = try_model(model, prompt, original, key, deadline, record)
            return model, merged, suggestions
        except ModelFailed as e:
            record["reason"] = str(e)
            log(f"{model} failed: {e}")
        except GiveUp as e:
            record["reason"] = str(e)
            raise
    raise GiveUp("All models failed.")


def check_portfolio(data):
    types = {"name": str, "intro": str, "skills": dict, "projects": list,
             "experience": list, "education": list, "certifications": list, "social": dict}
    for field, kind in types.items():
        if not isinstance(data, dict) or not isinstance(data.get(field), kind):
            raise ValueError(f"portfolio.json: '{field}' is missing or has the wrong type")
    if not data["name"].strip() or not data["intro"].strip():
        raise ValueError("portfolio.json: name or intro is empty")
    if not all(isinstance(v, list) for v in data["skills"].values()):
        raise ValueError("portfolio.json: every skills category must be a list")
    if not all(isinstance(p, dict) and isinstance(p.get("name"), str)
               and isinstance(p.get("description"), str) for p in data["projects"]):
        raise ValueError("portfolio.json: a project is missing its name or description")


def check_suggestions(data):
    if not isinstance(data, dict) or not isinstance(data.get("note"), str) \
            or not isinstance(data.get("suggestions"), list):
        raise ValueError("suggestions.json has the wrong structure")


def save_both(portfolio, suggestions):
    """Write temporary files, validate them, back up, then replace. All or nothing."""
    plan = [(PORTFOLIO_FILE, portfolio, check_portfolio),
            (SUGGESTIONS_FILE, suggestions, check_suggestions)]
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        for path, data, check in plan:
            draft = os.path.join(tmp, path)
            save_json(draft, data)
            check(load_json(draft))
            log(f"Validated new {path}: OK")
        os.makedirs(BACKUP_DIR, exist_ok=True)
        existed = [path for path, _, _ in plan if os.path.exists(path)]
        for path in existed:
            shutil.copy2(path, os.path.join(BACKUP_DIR, path))
        try:
            for path, _, _ in plan:
                os.replace(os.path.join(tmp, path), path)
                log(f"Updated {path}")
        except OSError:
            for path in existed:
                shutil.copy2(os.path.join(BACKUP_DIR, path), path)
            raise


def run_url():
    repo, run = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{repo}/actions/runs/{run}" if repo and run else "(not running on GitHub)"


def failure_report(problem, records):
    lines = ["## AI portfolio update FAILED", "", f"Reason: {problem}", "",
             "Your website data was NOT changed.", "",
             "| Model | Attempts | Error codes | What happened |", "|---|---|---|---|"]
    for r in records:
        reason = r["reason"].replace("|", "/")
        lines.append(f"| {r['model']} | {r['attempts']} | {', '.join(r['codes']) or '-'} | {reason} |")
    lines += ["", f"Run: {run_url()}",
              "A recovery run will try again later today, or tomorrow morning."]
    return "\n".join(lines)


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def github_api(method, path, token, data=None):
    req = urllib.request.Request(
        "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + path,
        data=json.dumps(data).encode("utf-8") if data else None, method=method,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def update_issue(report):
    """report=None means success: close the open failure issue."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token or not os.environ.get("GITHUB_REPOSITORY"):
        return
    try:
        found = [i for i in github_api("GET", "/issues?state=open&per_page=100", token)
                 if i["title"] == ISSUE_TITLE and "pull_request" not in i]
        if report and found:
            github_api("POST", f"/issues/{found[0]['number']}/comments", token, {"body": report})
        elif report:
            github_api("POST", "/issues", token, {"title": ISSUE_TITLE, "body": report})
        elif found:
            github_api("PATCH", f"/issues/{found[0]['number']}", token, {"state": "closed"})
    except Exception as e:
        log(f"Could not update the GitHub issue: {clean(e, token)}")


def send_email(report):
    """Optional. Only runs if both email secrets are set."""
    user, password = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not password:
        return
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = ISSUE_TITLE, user, user
    message.set_content(report)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(message)
        log("Failure email sent.")
    except Exception as e:
        log(f"Could not send email: {clean(e, password)}")


def already_done_today():
    try:
        return load_json(STATUS_FILE).get("last_success_date") == today_ist()
    except (OSError, ValueError, AttributeError):
        return False


def main():
    log("Portfolio update started.")
    if os.environ.get("FORCE") != "true" and already_done_today():
        log("Today's update already succeeded. Nothing to do.")
        write_summary("Skipped: today's update already succeeded.")
        return
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    records = []
    try:
        if not key:
            raise GiveUp("GEMINI_API_KEY secret is not set.")
        original = load_json(PORTFOLIO_FILE)
        check_portfolio(original)
        jobs = read_jobs()
        if not jobs:
            raise GiveUp("No job descriptions found in data/jobs/.")
        log(f"Read {len(jobs)} job descriptions.")
        prompt = PROMPT % (json.dumps(safe_view(original), indent=2, ensure_ascii=False), "\n\n".join(jobs))
        model, merged, suggestions = generate(prompt, original, key, records)
        save_both(merged, {
            "note": "Skills seen often in the job descriptions that are not on your portfolio. Advice only.",
            "suggestions": suggestions,
        })
        save_json(STATUS_FILE, {"last_success_date": today_ist(), "model": model})
    except Exception as e:
        report = failure_report(clean(e, key), records)
        log(f"FINAL RESULT: FAILED. {clean(e, key)}")
        write_summary(report)
        update_issue(report)
        send_email(report)
        sys.exit(1)
    write_summary(f"## AI portfolio update succeeded\n\nModel used: {model}")
    update_issue(None)
    log(f"FINAL RESULT: SUCCESS using {model}.")


if __name__ == "__main__":
    main()
