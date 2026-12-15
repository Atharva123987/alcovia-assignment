"""Message templates: `{{placeholder}}` text stored in the `templates` collection (editable from admin
later). Defaults live here and are seeded once; rendering falls back to them if the DB row is missing."""

import re

from ..core import timeutil
from ..db import get_db

DEFAULT_TEMPLATES = {
    "link": "Hi {{parent_name}}, welcome to Alcovia! Please fill in {{student_name}}'s onboarding form: {{link}} (valid {{ttl_hours}}h).",
    "link_cro": "New student enrolled: {{student_name}} (parent {{parent_name}}, {{parent_phone}}). Onboarding link sent to the parent.",
    "link_reminder_parent": "Reminder {{n}}/{{max}}: please complete {{student_name}}'s Alcovia onboarding form: {{link}}",
    "link_reminder_cro": "Reminder {{n}}/{{max}} sent to {{parent_name}} ({{parent_phone}}): {{student_name}}'s form is still pending.",
    "link_escalation_cro": "ESCALATION: {{parent_name}} has not filled {{student_name}}'s onboarding form after {{max}} reminders ({{stuck_for}} since the link was sent). Please call the parent: {{parent_phone}} {{parent_email}}",
    "apk_parent": "Thanks {{parent_name}}! Install the Alcovia app for {{student_name}}: {{apk_url}}",
    "apk_student": "Hi {{student_name}}, your parent has set you up on Alcovia. Install the app: {{apk_url}}",
    "link_form_done_cro": "Form completed: {{parent_name}} submitted {{student_name}}'s onboarding form (parent {{parent_phone}}). App link sent, waiting for the first app login.",
    "install_reminder_parent": "Reminder {{n}}/{{max}}: {{student_name}} hasn't logged in to the Alcovia app yet. Install and log in: {{apk_url}}",
    "install_reminder_student": "Reminder {{n}}/{{max}}: Hi {{student_name}}, please install the Alcovia app and log in: {{apk_url}}",
    "install_reminder_cro": "Reminder {{n}}/{{max}} sent to {{parent_name}}: {{student_name}} has not logged in to the app.",
    "install_escalation_cro": "ESCALATION: {{student_name}} has not logged in to the app after {{max}} reminders ({{stuck_for}} since the app link was sent). Please call the parent {{parent_name}}: {{parent_phone}} {{parent_email}}",
    "nudge_student": "Hi {{student_name}}, don't forget to log today's study session in the Alcovia app!",
    "nudge_parent": "Hi {{parent_name}}, {{student_name}} hasn't logged today's study session yet. A gentle nudge from you may help.",
    "study_escalation_cro": "STUDY INACTIVITY: {{student_name}} has not logged a study session for {{days_inactive}} day(s) in a row (since {{streak_start}}; last log: {{last_log}}). Student and parent were already nudged. Stage: {{stage}}. Please call the parent {{parent_name}}: {{parent_phone}} {{parent_email}}",
    "nudge_cro": "{{student_name}} has missed the study log {{missed_days}} day(s) in a row. Parent {{parent_name}} ({{parent_phone}}) was already nudged.",
}


class UnknownTemplate(KeyError):
    pass


def render(template_key: str, variables: dict) -> str:
    """DB template (admin-edited) wins over the default. A missing placeholder renders as '' (never crashes)."""
    row = get_db().templates.find_one({"key": template_key})
    text = row["body"] if row else DEFAULT_TEMPLATES.get(template_key)
    if text is None:
        raise UnknownTemplate(f"Unknown template '{template_key}'")
    return re.sub(r"{{\s*(\w+)\s*}}", lambda m: str(variables.get(m.group(1), "")), text)


# ---- editing (task 28) -------------------------------------------------------------------------------------------
# SINGLE source of truth for which {{placeholders}} each template may use. render() hands every template the student's
# own string fields plus the callers' variables; these sets are what the callers really supply (see onboarding_link,
# app_link, reminders, escalation; the nudge keys are for task 29). Every default must validate (a test enforces it).
COMMON = ("parent_name", "parent_phone", "parent_email", "student_name", "student_phone")
EXTRA = {
    "link": ("link", "ttl_hours"),
    "link_reminder_parent": ("n", "max", "link"),
    "link_reminder_cro": ("n", "max"),
    "link_escalation_cro": ("max", "stuck_for"),
    "apk_parent": ("apk_url",),
    "apk_student": ("apk_url",),
    "install_reminder_parent": ("n", "max", "apk_url"),
    "install_reminder_student": ("n", "max", "apk_url"),
    "install_reminder_cro": ("n", "max"),
    "install_escalation_cro": ("max", "stuck_for"),
    "nudge_student": ("missed_days",),
    "nudge_parent": ("missed_days",),
    "nudge_cro": ("missed_days",),
    "study_escalation_cro": ("last_log", "days_inactive", "streak_start", "stage"),
}
SAMPLE = {
    "parent_name": "Meera Sharma",
    "parent_phone": "+919811112345",
    "parent_email": "meera@example.com",
    "student_name": "Riya",
    "student_phone": "+919822223456",
    "link": "https://app.example/onboard/SAMPLE-TOKEN",
    "ttl_hours": 72,
    "apk_url": "https://alcovia.example/app.apk",
    "n": 2,
    "max": 6,
    "stuck_for": "1d 4h",
    "missed_days": 2,
    "last_log": "2026-12-10",
    "days_inactive": 3,
    "streak_start": "2026-12-11",
    "stage": "Onboarded",
}
MAX_BODY = 1000
PLACEHOLDER = re.compile(r"{{\s*(\w+)\s*}}")


class TemplateError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def allowed_placeholders(key: str) -> list[str]:
    return list(COMMON) + list(EXTRA.get(key, ()))


def validate_body(key: str, body) -> list[str]:
    """Problems with a proposed body (empty list = fine)."""
    if not isinstance(body, str) or not body.strip():
        return ["The message cannot be empty"]
    problems = []
    if len(body) > MAX_BODY:
        problems.append(f"The message is {len(body)} characters; the limit is {MAX_BODY}")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", body):
        problems.append("The message contains control characters")
    allowed = set(allowed_placeholders(key))
    unknown = sorted({m for m in PLACEHOLDER.findall(body) if m not in allowed})
    if unknown:
        problems.append("Unknown placeholder(s): " + ", ".join("{{" + u + "}}" for u in unknown) + ". Allowed: " + ", ".join("{{" + a + "}}" for a in sorted(allowed)))
    if "{{" in PLACEHOLDER.sub("", body) or "}}" in PLACEHOLDER.sub("", body):
        problems.append("Unbalanced or malformed braces: every {{ must close with }} around one placeholder name")
    return problems


def preview(body: str) -> str:
    """Render a proposed body with sample data (never touches the DB)."""
    return PLACEHOLDER.sub(lambda m: str(SAMPLE.get(m.group(1), "")), body)


def get_template(key: str) -> dict | None:
    if key not in DEFAULT_TEMPLATES:
        return None
    row = get_db().templates.find_one({"key": key}) or {}
    body = row.get("body", DEFAULT_TEMPLATES[key])
    return {"key": key, "body": body, "default": DEFAULT_TEMPLATES[key], "is_default": body == DEFAULT_TEMPLATES[key], "updated_at": row.get("updated_at"), "allowed": allowed_placeholders(key)}


def list_templates() -> list[dict]:
    rows = {r["key"]: r for r in get_db().templates.find({"key": {"$in": list(DEFAULT_TEMPLATES)}})}
    return [
        {"key": k, "body": rows.get(k, {}).get("body", d), "is_default": rows.get(k, {}).get("body", d) == d, "updated_at": rows.get(k, {}).get("updated_at")} for k, d in DEFAULT_TEMPLATES.items()
    ]


def save_template(key: str, body: str) -> dict:
    """Validate then store (updated_at set). Affects the NEXT message only: sent rows hold their own rendered body."""
    if key not in DEFAULT_TEMPLATES:
        raise UnknownTemplate(f"Unknown template '{key}'")
    problems = validate_body(key, body)
    if problems:
        raise TemplateError(problems)
    get_db().templates.update_one({"key": key}, {"$set": {"body": body, "updated_at": timeutil.now()}}, upsert=True)
    return get_template(key)


def reset_template(key: str) -> dict:
    if key not in DEFAULT_TEMPLATES:
        raise UnknownTemplate(f"Unknown template '{key}'")
    get_db().templates.update_one({"key": key}, {"$set": {"body": DEFAULT_TEMPLATES[key], "updated_at": timeutil.now()}}, upsert=True)
    return get_template(key)
