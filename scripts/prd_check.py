"""Compare what was built against the PRD (docs/PRD.pdf), requirement by requirement.

    uv run python -m scripts.prd_check

Runs the test suite (needs `docker compose up -d --wait`), maps each PRD requirement to the
tests that prove it, prints a summary and writes docs/PRD_COMPARISON.md.

Status values:
  BUILT      matches the PRD
  DIFFERENT  built, but deliberately done another way (reason given)
  PARTIAL    part of it is built (what's missing is stated)
  NOT BUILT  not implemented (reason given)
  PROCESS    a people/process item, not software
Test evidence proves behaviour against simulated services; live services are not verified.
"""

import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "docs" / "PRD_COMPARISON.md"


@dataclass
class Req:
    ref: str
    prd: str  # what the PRD says (paraphrased closely)
    status: str
    built: str  # what ATIOS does
    see: str = ""  # where to look in the app
    tests: list[str] = field(default_factory=list)


R = Req
REQUIREMENTS: list[Req] = [
    # ---------------------------------------------------------------- §1 objectives
    R("1.1", "Zero-friction intake: automated capture + decomposition of emails, transcripts, "
      "voice notes", "BUILT", "Gmail, Fireflies, WhatsApp text/voice and Slack become requests "
      "and are decomposed by the AI automatically", "/ (AM queue), /requests/{id}",
      ["test_poll_ingests_and_swaps_labels", "test_good_plan_becomes_assigned_draft",
       "test_fireflies_webhook_fetches_and_ingests_with_attendee_matching",
       "test_voice_note_waits_for_transcript_then_is_decomposable"]),
    R("1.2", "Single personalised, priority-sorted action queue for specialists", "BUILT",
      "My tasks on the home page, sorted by request priority", "/",
      ["test_my_tasks_shows_only_my_actionable_work"]),
    R("1.3", "Zero-latency handoffs: cascading unblock of downstream tasks on completion",
      "BUILT", "Done unblocks children in the same transaction and alerts the next person",
      "/tasks/{id} (Unlocks)", ["test_single_parent_done_unblocks_child",
                                "test_child_waits_for_all_parents",
                                "test_fan_in_unblocks_exactly_once"]),
    # ---------------------------------------------------------------- §2 ingestion
    R("2.1", "Gmail: Pub/Sub push to an HTTPS webhook when label ATIOS/Process is applied",
      "DIFFERENT", "Label ATIOS/Process is polled every 10 s instead of Pub/Sub push (no Pub/Sub "
      "topic or public endpoint needed; same trigger for the AM). Can be switched to push later.",
      "/settings → Mailboxes", ["test_poll_ingests_and_swaps_labels",
                                "test_request_is_committed_before_label_swap",
                                "test_failed_label_swap_does_not_duplicate_on_next_poll"]),
    R("2.2", "Client emails their dedicated account inbox", "BUILT",
      "Any number of mailboxes; a mailbox linked to an account assigns all its email to it",
      "/admin → Mailboxes, /settings", ["test_each_account_mailbox_assigns_its_client",
                                        "test_repolling_does_not_duplicate_and_inactive_boxes_are_skipped"]),
    R("2.3", "Match sender email / WhatsApp ID to client ID", "BUILT",
      "Exact contact, then @domain; free-mail domains never match; WhatsApp by phone",
      "/admin → Client contacts", ["test_exact_contact_beats_domain",
                                   "test_freemail_domain_never_matches_but_exact_freemail_contact_does",
                                   "test_whatsapp_text_message_becomes_matched_request"]),
    R("2.4", "WhatsApp via Twilio webhook: text and OGG/MP3 media, transcribed with Whisper",
      "BUILT", "Twilio webhook (signature checked); voice notes held until transcribed through "
      "the gateway's Whisper endpoint", "/requests/{id}",
      ["test_whatsapp_text_message_becomes_matched_request", "test_whatsapp_bad_signature",
       "test_voice_note_waits_for_transcript_then_is_decomposable",
       "test_voice_note_released_with_note_when_transcription_unconfigured"]),
    R("2.5", "AM forwards a WhatsApp voice note to the internal ATIOS bot number", "BUILT",
      "Messages to the bot become requests; unknown numbers go to admin triage",
      "/ (Needs client)", ["test_admin_triages_unmatched_sender"]),
    R("2.6", "Client posts in a WhatsApp group", "NOT BUILT",
      "Not possible: the WhatsApp Business API can't read groups. The AM forwards to the bot "
      "(2.5) or the client messages the bot directly."),
    R("2.7", "Meeting transcripts from Fireflies.ai or Otter.ai with speaker diarization and "
      "metadata", "PARTIAL", "Fireflies built (speaker-labelled transcript, title, attendees "
      "for client matching). Otter.ai not built: its API access is limited; add if you use it.",
      "/requests/{id}", ["test_fireflies_webhook_fetches_and_ingests_with_attendee_matching",
                         "test_fireflies_v1_payload_shape"]),
    R("2.8", "Slack channels as an inbound source (problem statement)", "BUILT",
      "'Send to ATIOS' message shortcut; client matched by Slack channel ID", "Slack message menu",
      ["test_send_to_atios_shortcut_creates_matched_request",
       "test_shortcut_refused_for_unknown_slack_user"]),
    R("2.9", "Zoom transcriptions as an inbound source (problem statement)", "DIFFERENT",
      "Covered through Fireflies, which joins and transcribes Zoom calls; no direct Zoom API."),
    # ---------------------------------------------------------------- §2 orchestration
    R("2.10", "Gateway (Fastify or n8n): request validation, rate limiting, normalization",
      "DIFFERENT", "Same responsibilities in the Python/FastAPI app (one language for the "
      "whole system)", "/webhooks/*", ["test_unconfigured_webhooks_refuse",
                                       "test_invalid_signatures_are_rate_limited_but_valid_ones_are_not",
                                       "test_rate_limiter_window"]),
    R("2.11", "Ingress HMAC validation", "BUILT", "Jira/Fireflies HMAC-SHA256, Slack v0 with "
      "5-minute replay window, Twilio official validator; duplicate deliveries ignored", "",
      ["test_hub_signature_accepts_prefixed_and_bare_and_rejects_tampering",
       "test_jira_bad_signature_and_replay", "test_slack_signature_and_replay_window",
       "test_whatsapp_bad_signature"]),
    R("2.12", "Queue (Redis/BullMQ): concurrency, 3x exponential backoff, dead-letter queue",
      "DIFFERENT", "Postgres-backed queue with SKIP LOCKED (concurrency-safe), exponential "
      "backoff, and failed/skipped states as the dead-letter list. Fewer moving parts than Redis.",
      "/admin → Outbox events, /ops", ["test_concurrent_workers_send_each_event_exactly_once",
                                       "test_send_failure_backs_off_then_dead_letters",
                                       "test_backoff_is_exponential_and_capped",
                                       "test_poisoned_request_does_not_block_the_next_one"]),
    # ---------------------------------------------------------------- §2 LLM
    R("2.13", "Model: Claude 3.5 Sonnet or GPT-4o", "DIFFERENT",
      "Any model through your Bifrost gateway (LLM_MODEL); the named models are outdated",
      "/settings", ["test_gateway_status_classification", "test_gateway_records_usage_and_latency"]),
    R("2.14", "Dynamic prompt: client guidelines, active team roster, allowed deliverable tags, "
      "output schema", "DIFFERENT", "Client rules, deliverable templates (incl. chains), lessons "
      "and schema are injected. Roster names/emails are deliberately NOT sent: code assigns "
      "people by role and capacity (no invented assignees, less personal data to the LLM).",
      "/ops/ai", ["test_prompt_has_no_people_and_delimits_untrusted_email",
                  "test_llm_template_choice_expands_into_validated_draft",
                  "test_lessons_are_injected_into_prompt"]),
    R("2.15", "Strict JSON schema (task_decomposition_schema)", "DIFFERENT",
      "Strictly validated, plus checks the PRD lacks (cycles, unknown deps, duplicates). "
      "No suggested_assignee_email field (see 2.14).",
      "", ["test_invented_assignee_field_is_rejected", "test_unknown_fields_rejected",
           "test_invalid_graphs_rejected", "test_duplicate_temp_ids_rejected"]),
    # ---------------------------------------------------------------- §2 work engine
    R("2.16", "Storage: PostgreSQL (or Airtable)", "BUILT", "PostgreSQL with migrations and "
      "database-level integrity checks", "", ["test_db_rejects_ready_with_open_parents"]),
    R("2.17", "Multi-tenant model: accounts, contacts, playbooks, team capacities, deliverable "
      "templates, work requests, chained tasks", "BUILT", "All present; ops loads them from one "
      "Excel sheet", "/admin, docs/ATIOS_setup_template.xlsx",
      ["test_template_import_roundtrip_and_rerun", "test_assignment_balances_hours_against_capacity",
       "test_expand_chain_rewires_dependencies"]),
    # ---------------------------------------------------------------- §2 sync layer
    R("2.18", "Jira bi-directional sync (REST v3 + webhooks)", "DIFFERENT",
      "ATIOS creates issues; status/dates/time flow Jira → ATIOS. Status isn't pushed back to "
      "Jira so updates can't loop; linked tasks change status in Jira only.",
      "/tasks/{id}", ["test_status_of_jira_linked_task_can_only_change_in_jira"]),
    R("2.19", "Projects with Jira disabled keep developer tasks natively in ATIOS", "BUILT",
      "Per-client jira_sync_enabled; otherwise tasks stay in ATIOS", "/admin → Clients",
      ["test_no_jira_event_for_clients_without_sync"]),
    R("2.20", "Messaging: Slack Bolt / MS Graph rich messages to private channels and DMs",
      "PARTIAL", "Slack: DMs + triage channel with buttons (slack_sdk). Teams: channel posts "
      "only; DMs would need a Microsoft Graph app.", "/settings (test alert)",
      ["test_draft_and_ready_alerts_reach_the_right_people",
       "test_teams_notifier_posts_adaptive_card",
       "test_teams_mode_routes_alerts_by_name_to_the_channel"]),
    # ---------------------------------------------------------------- §3 roles & flows
    R("3.1", "Client: zero workflow change, uses existing channels", "BUILT",
      "Clients just email / WhatsApp / talk on calls as before"),
    R("3.2", "AM: one-click triage (Gmail label or forward voice note)", "BUILT",
      "Label ATIOS/Process, or forward to the bot", "",
      ["test_poll_ingests_and_swaps_labels", "test_voice_note_waits_for_transcript_then_is_decomposable"]),
    R("3.3", "AM gets a Slack notification within 10 s: 'New Task Decomposition Draft Ready "
      "for Review [Client: …]'", "PARTIAL", "Message with client name and link is sent. Timing "
      "is not guaranteed: Gmail poll (≤10 s) + AI time (often 5–30 s).", "Slack DM",
      ["test_draft_message_has_approve_button_when_interactivity_configured",
       "test_draft_and_ready_alerts_reach_the_right_people"]),
    R("3.4", "Approval Staging Modal: review subtasks, roles, hours; adjust; Approve & Dispatch",
      "BUILT", "Staging page with full editing + approve/reject; one-click Approve button in "
      "Slack (editing happens on the page, not inside Slack)", "/requests/{id}",
      ["test_am_edits_draft_graph", "test_approve_dispatches", "test_reject",
       "test_slack_approve_button_dispatches_for_the_am", "test_other_am_cannot_approve_or_edit"]),
    R("3.5", "Specialist view 'My Actionable Tasks' filtered Assignee = me AND Status = Ready",
      "DIFFERENT", "Also shows their In progress / In review tasks so they can finish them; "
      "blocked tasks never show", "/", ["test_my_tasks_shows_only_my_actionable_work"]),
    R("3.6", "Specialist attaches deliverables, marks Done; task leaves the view; next assignee "
      "notified", "BUILT", "Files, Done button, cascade + alert", "/tasks/{id}",
      ["test_upload_and_download_is_safe", "test_assignee_moves_task_and_others_cannot",
       "test_single_parent_done_unblocks_child"]),
    R("3.7", "Developer dual mode: Jira for dev projects, native ATIOS for SEO/CMS work",
      "BUILT", "Per client + per task requires_jira", "",
      ["test_jira_issue_created_once_when_task_ready", "test_no_jira_event_for_clients_without_sync"]),
    R("3.8", "Jira dispatch: create linked issue and write back the key (e.g. DEV-402)",
      "BUILT", "Created when the task becomes Ready; retries never duplicate", "/tasks/{id}",
      ["test_jira_issue_created_once_when_task_ready",
       "test_jira_retry_finds_existing_issue_instead_of_duplicating",
       "test_jira_unconfigured_is_skipped_not_retried"]),
    R("3.9", "Jira due date sync", "BUILT", "issue.fields.duedate → task due date (and SLA "
      "tracking)", "/tasks/{id}, /ops", ["test_jira_done_walks_legal_path_and_unblocks_child"]),
    R("3.10", "Jira sprint target dates and updating dependent task timelines", "NOT BUILT",
      "Only the issue due date is synced; sprint dates (custom field per site) aren't read and "
      "downstream tasks' dates aren't shifted automatically."),
    R("3.11", "Worklog & budget burn sync (Time Spent, Remaining Estimate)", "BUILT",
      "Worklogs per id (edits replace, deletes subtract), Remaining Estimate stored, burn per "
      "client on /ops", "/ops, /tasks/{id}",
      ["test_worklog_deltas_never_double_count", "test_jira_remaining_estimate_syncs",
       "test_load_burn_breaches_and_health"]),
    R("3.12", "Jira Done updates ATIOS in real time and cascades unblocks", "BUILT",
      "Walks legal steps; impossible states are flagged to the AM instead of forced", "",
      ["test_jira_done_walks_legal_path_and_unblocks_child",
       "test_jira_status_on_blocked_task_is_a_conflict_alert"]),
    R("3.13", "Ops lead: master dashboard with utilisation, SLA breaches, unmapped tasks",
      "BUILT", "Team load vs capacity, past-due, long-blocked, unassigned/unmatched, budget, AI "
      "usage, draft edit rate", "/ops", ["test_load_burn_breaches_and_health", "test_ops_page_access"]),
    # ---------------------------------------------------------------- §4 logic
    R("4.1", "Pipeline: schema invalid → AM exception queue; valid → Draft", "BUILT", "", "/",
      ["test_create_draft_stages_graph", "test_failure_alerts_the_am_and_worker_can_send_it"]),
    R("4.2", "Statuses: Draft, Blocked, Ready to Start, In Progress, In Review/QA, Done", "BUILT",
      "All six, with an allowed-moves table", "/tasks/{id}",
      ["test_illegal_transitions_rejected", "test_review_cycle_allowed",
       "test_dispatch_sets_ready_and_blocked", "test_blocked_task_cannot_be_started"]),
    R("4.3", "handleTaskCompletion: unblock when all parents Done; create Jira issue; alert",
      "BUILT", "Same logic, but safe when two parents finish at once (the PRD version can leave "
      "a child stuck) and handles reopening", "",
      ["test_fan_in_unblocks_exactly_once", "test_overlapping_fan_ins_do_not_deadlock",
       "test_reopen_reblocks_ready_child", "test_reopen_alerts_started_child_without_moving_it"]),
    R("4.4", "Jira webhook on /api/v1/webhooks/jira, status mapped from status.name",
      "DIFFERENT", "Endpoint is /webhooks/jira; status mapped from Jira's status category so "
      "custom workflow names still work", "/settings", ["test_jira_done_walks_legal_path_and_unblocks_child"]),
    # ---------------------------------------------------------------- §6 risks
    R("6.1", "Mandatory AM approval for graphs with > 3 subtasks or > 20 h", "DIFFERENT",
      "Stricter: every draft needs AM approval", "/requests/{id}",
      ["test_dispatch_twice_and_redraft_rejected", "test_approve_dispatches"]),
    R("6.2", "Malformed LLM output: strict schema + fallback to AM triage view", "BUILT",
      "3 attempts with the error fed back, then FAILED + Slack alert + manual breakdown", "/",
      ["test_invalid_reply_is_fed_back_and_retried", "test_null_content_counts_as_attempt_and_fails",
       "test_failed_request_can_be_broken_down_manually"]),
    R("6.3", "Fallback: error queue, persist raw payload to unmapped bucket, Slack 'click to "
      "manually decompose'", "BUILT", "Original email always kept; alert links to the manual "
      "breakdown page", "/requests/{id}", ["test_failure_alerts_the_am_and_worker_can_send_it",
                                           "test_ai_quality_page_lists_failures"]),
    R("6.4", "Bi-weekly automated prompt parameter refresh", "BUILT", "Playbooks/roster are read "
      "live for every request; 14-day playbook review with weekly AM reminders", "/ops/ai",
      ["test_review_reminders_once_a_week_until_reviewed", "test_new_client_is_not_flagged_on_day_one"]),
    R("6.5", "Quarterly AM playbook audit protocol", "PROCESS",
      "Supported by the audit log, /ops/ai and lessons; the audit itself is a team routine"),
    R("6.6", "API rate limits (Jira/OpenAI/Gmail): backoff retries + throttling layer", "BUILT",
      "Per-API rate limits with 429 Retry-After handling", "/settings (limits)",
      ["test_token_bucket_spaces_calls", "test_call_retries_429_with_retry_after"]),
    R("6.7", "Change management: client zero change, 15-min specialist onboarding, AM training",
      "PROCESS", "Screens are kept minimal to fit a 15-minute onboarding"),
    # ---------------------------------------------------------------- §5 roadmap extras
    R("5.1", "Phase 4: continuous feedback loop for failed schema executions", "BUILT",
      "Failure reasons + heavily edited drafts on /ops/ai; AMs add lessons used in prompts",
      "/ops/ai", ["test_ai_quality_page_lists_failures",
                  "test_am_adds_and_removes_lessons_for_own_client_only",
                  "test_untouched_chain_template_draft_counts_as_unchanged"]),
]

EXTRAS = [
    ("Google sign-in limited to your domain + roster; roles admin / AM / member",
     ["test_google_identity_rejected", "test_dev_login_is_off_by_default"]),
    ("Audit trail of every change; comments; time logging for non-Jira work",
     ["test_every_status_change_is_audited_with_actor", "test_log_time_rules"]),
    ("Safe file attachments (download only, size limits, permission checks)",
     ["test_upload_limits_and_permissions", "test_download_requires_task_visibility"]),
    ("Privacy: emails/phones removed before the AI; old bodies deleted after 180 days",
     ["test_redact_emails_and_phones", "test_retention_purges_only_old_closed_requests"]),
    ("AI cost tracking (tokens, latency) on /ops", ["test_every_llm_call_is_recorded_and_summarised"]),
    ("Setup from one Excel sheet; /settings integration status; test alert",
     ["test_import_reports_every_problem_and_loads_nothing", "test_test_alert_is_queued_and_delivered"]),
    ("Offline AI quality check over sample emails (scripts/eval.py)",
     ["test_eval_harness_scores_without_db"]),
    ("Security: CSRF on every form, admin can't edit tasks directly, prod refuses without secret",
     ["test_post_without_csrf_is_rejected", "test_tasks_and_outbox_are_read_only_in_admin",
      "test_prod_requires_secret_key"]),
]


def run_tests() -> dict[str, str]:
    """name -> 'passed' | 'failed' (parametrized cases folded: any failure = failed)."""
    with tempfile.TemporaryDirectory() as tmp:
        xml_path = Path(tmp) / "results.xml"
        subprocess.run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p",
                        "no:cacheprovider", f"--junitxml={xml_path}"], cwd=ROOT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if not xml_path.exists():
            raise SystemExit("pytest did not run. Is Postgres up? (docker compose up -d --wait)")
        results: dict[str, str] = {}
        for case in ET.parse(xml_path).iter("testcase"):
            name = case.get("name", "").split("[")[0]
            failed = any(child.tag in ("failure", "error") for child in case)
            if failed or name not in results:
                results[name] = "failed" if failed else "passed"
        return results


def evidence(tests: list[str], results: dict[str, str]) -> tuple[str, list[str]]:
    if not tests:
        return "—", []
    missing = [t for t in tests if t not in results]
    failed = [t for t in tests if results.get(t) == "failed"]
    ok = len(tests) - len(missing) - len(failed)
    mark = "✅" if ok == len(tests) else "❌"
    return f"{mark} {ok}/{len(tests)}", failed + [f"{m} (missing)" for m in missing]


def main() -> None:
    print("Running the test suite...")
    results = run_tests()
    counts: dict[str, int] = {}
    problems: list[str] = []
    rows = []
    for r in REQUIREMENTS:
        counts[r.status] = counts.get(r.status, 0) + 1
        ev, bad = evidence(r.tests, results)
        problems += [f"{r.ref}: {b}" for b in bad]
        rows.append((r, ev))

    total = len(results)
    passed = sum(v == "passed" for v in results.values())
    icons = {"BUILT": "✅ Built", "DIFFERENT": "🔄 Different", "PARTIAL": "🟡 Partial",
             "NOT BUILT": "❌ Not built", "PROCESS": "👥 Process"}
    lines = [
        "# ATIOS vs PRD: requirement-by-requirement comparison",
        "",
        "Generated by `uv run python -m scripts.prd_check`. PRD: `docs/PRD.pdf`.",
        "",
        f"**Tests:** {passed}/{total} test functions passing. Tests use simulated Jira, Slack, Gmail, Fireflies, "
        "Twilio and AI services; behaviour against the real services is not verified yet.",
        "",
        "| Status | Count |", "|---|---|",
        *[f"| {icons[k]} | {counts.get(k, 0)} |" for k in icons],
        "",
        "| PRD § | PRD requirement | Status | What ATIOS does | Where to see it | Tests |",
        "|---|---|---|---|---|---|",
    ]
    for r, ev in rows:
        built = r.built.replace("|", "/")
        lines.append(f"| {r.ref} | {r.prd} | {icons[r.status]} | {built} | {r.see or '—'} | {ev} |")
    lines += ["", "## Built beyond the PRD", "", "| Feature | Tests |", "|---|---|"]
    for text, tests in EXTRAS:
        lines.append(f"| {text} | {evidence(tests, results)[0]} |")
    lines += ["", "## PRD defects fixed (see docs/DECISIONS.md §5)", "",
              "- Unblock race when two parents finish together (4.3)",
              "- Worklog edits double-counted; deletes ignored (3.11)",
              "- Reopened tasks left downstream work unblocked (4.3)",
              "- Jira issue creation could duplicate on retry (3.8)",
              "- LLM could invent assignees via suggested_assignee_email (2.15)",
              "- No graph validation: cycles / dangling dependencies (2.15)",
              "- Status list in the PRD code omitted In Review (4.2)"]
    if problems:
        lines += ["", "## ❌ Failing or missing evidence", "", *[f"- {p}" for p in problems]]
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    print(f"\nTest functions: {passed}/{total} passing")
    for k, label in icons.items():
        print(f"  {label:<14} {counts.get(k, 0)}")
    print("\nNot fully built:")
    for r in REQUIREMENTS:
        if r.status in ("PARTIAL", "NOT BUILT"):
            print(f"  {r.ref:<5} {icons[r.status]:<14} {r.prd[:70]}")
    if problems:
        print("\nFailing evidence:")
        for p in problems:
            print(f"  - {p}")
    print(f"\nFull comparison written to {REPORT.relative_to(ROOT)}")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
