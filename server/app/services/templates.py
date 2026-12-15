"""Message templates: `{{placeholder}}` text stored in the `templates` collection (editable from admin
later). Defaults live here and are seeded once; rendering falls back to them if the DB row is missing."""
import re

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
