#!/usr/bin/env python3
"""PreToolUse guard. Asks the user before:
  1. any connected-service (MCP) tool that is not clearly read-only, and any
     query tool whose input contains SQL that changes data
  2. any covered tool call whose input contains email, phone, SSN, or labeled
     ID / birth-date patterns (MRN, DOB, student ID and similar)
  3. any call it cannot read or understand (fails safe, never silently allows)
Covers connected-service (mcp__) tools, WebFetch, WebSearch, Artifact,
ArtifactData and subagent (Agent/Task) prompts. It does not see shell commands (Bash, curl) or local file writes, and regexes
miss names and free text.
A few routine writes (see is_routine_write) skip the write-action ask, but not the identifier check.
Never prints the identifier itself. Asks (never blocks); stays silent otherwise.
Reserved fictional values (example.com emails, 555-0100 to 555-0199 phones) are ignored.
Phone checks cover US-format numbers only.
"""
import hashlib
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

# Email, phone and SSN patterns are shared with the pii-scrub scanner so the two cannot drift apart.
# If the shared file can't be loaded, main() asks instead of letting the call through.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "pii-scrub" / "scripts"))
try:
    from pii_patterns import EMAIL, PHONE, SSN, SSN_LABELED, FAKE_DOMAINS, is_fictional_phone
    PATTERNS_LOADED = True
except Exception:
    PATTERNS_LOADED = False

# Strict by default: an MCP tool is allowed without asking only when its name contains a READ verb
# and NO write verb anywhere (so get_and_delete asks). Unknown tools ask. Whole words only, so
# "get_assets" is not "set". Service prefixes (notion-fetch, ha_search) are skipped.
# To stop one harmless tool prompting, add its exact action name to SAFE_ACTIONS.
READ_VERBS = {
    "get", "list", "search", "read", "query", "fetch", "find", "describe", "check", "lookup",
    "analyze", "download", "whoami", "ping", "show", "view", "count", "validate", "resolve", "inspect",
    "status", "overview", "metadata", "schema", "help", "guide", "context", "screenshot", "explain",
    "recommend", "suggest", "info", "diff", "logs", "advisors", "preview",
}
SAFE_ACTIONS = {"get_create_automation_instructions", "get_file_upload_url"}
# Full tool names (service included) that skip the write-verb ask. Exact match only, so a tool with the
# same action name on another service still asks. The personal-identifier check still applies to them.
# These are the Claude Projects thread tools: they only talk to the user inside the project.
SAFE_TOOLS = {
    "mcp__hearthbot__post_message",
    "mcp__hearthbot__update_progress_checklist",
    "mcp__hearthbot__no_reply_needed",
    "mcp__hearthbot__set_thread_resolved",
    "mcp__hearthbot__rename_thread",
    "mcp__hearthbot__request_decision",
}
# Writes that unattended daily routines make, allowed without the write-action ask. Kept narrow on purpose:
# the named tools only, with these targets only, and no delete. Anything else (an unknown field included) asks.
# The personal-identifier check still applies, but it only sees the tool input, not the file db_write_files sends.
MEMORY_TOOLS = {"mcp__memory__memory_write", "mcp__memory__memory_append", "mcp__memory__memory_str_replace"}
MEMORY_ROOT = "/channel_private/"
# (artifact slug as SHA-256, document path). Hashed so this public repo does not list the artifact ids.
ROUTINE_DOCS = {
    # accuracy ledger: work log entries
    ("25384186fc1f729e1a0ebded38ca65248ffa217c52e118c7d372ec03c9746fc4", r"stretches/[A-Za-z0-9_-]+"),
    # session deck: the daily snapshot
    ("2475438c99e4f7594864f674621782c15bb70e2232173a7140474e022f9a6d31", r"deck/snapshot"),
}
# Tool name: (list field, fields allowed in each entry).
DB_WRITE_TOOLS = {
    "mcp__claude-artifacts__db_write": ("ops", {"op", "path", "data", "ifVersion"}),
    "mcp__claude-artifacts__db_write_files": ("files", {"op", "path", "file_path", "uri", "ifVersion"}),
}


def is_routine_write(tool, tool_input):
    """True only for the writes listed above."""
    if not isinstance(tool_input, dict):
        return False
    if tool in MEMORY_TOOLS:
        path = tool_input.get("path")
        return isinstance(path, str) and path.startswith(MEMORY_ROOT) and ".." not in path
    if tool not in DB_WRITE_TOOLS:
        return False
    field, entry_keys = DB_WRITE_TOOLS[tool]
    slug, entries = tool_input.get("slug"), tool_input.get(field)
    if not set(tool_input) <= {"slug", field, "idempotencyKey"} or not isinstance(slug, str):
        return False
    if not isinstance(entries, list) or not entries:
        return False
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()
    patterns = [pattern for hashed, pattern in ROUTINE_DOCS if hashed == digest]
    return all(
        isinstance(e, dict) and set(e) <= entry_keys and e.get("op") == "set" and isinstance(e.get("path"), str)
        and any(re.fullmatch(p, e["path"]) for p in patterns)
        for e in entries)


WRITE_VERBS = {
    "create", "update", "delete", "remove", "write", "send", "insert", "upsert", "share",
    "upload", "apply", "execute", "exec", "deploy", "trash", "untrash", "move", "publish", "submit",
    "post", "edit", "merge", "rename", "label", "unlabel", "respond", "run", "set", "add",
    "pause", "restore", "reset", "import", "export", "copy", "spawn", "stop", "enable",
    "disable", "invoke", "reply", "comment", "mark", "unmark", "save", "start", "kill",
    "terminate", "use", "duplicate", "generate", "connect", "bind", "revert", "confirm",
    "interact", "unshare", "call", "trigger", "click", "archive", "clear", "cancel", "rebase",
    "initiate", "remix", "navigate", "detach", "close", "press", "drag", "select",
    "purge", "wipe", "drop", "restart", "shutdown", "replace", "install", "uninstall",
    "append", "push", "invite", "overwrite", "fire", "batch",
}
WORD_SPLIT = re.compile(r"[_\-.]+|(?<=[a-z])(?=[A-Z])")
SQL_WRITE = re.compile(r"\b(?:insert|update|delete|drop|alter|truncate|create|grant|revoke|merge|replace)\b", re.I)
# A SQL statement that starts with a write verb (at the start of the value or after a semicolon).
SQL_STATEMENT_WRITE = re.compile(
    r"(?:^|;)\s*(?:insert|update|delete|drop|alter|truncate|create|grant|revoke|merge|replace)\b", re.I)
SQL_PARAM_KEYS = {"sql", "statement", "stmt", "query"}


def sql_param_writes(value):
    """True if a parameter named sql/statement/stmt/query holds a write statement, whatever the tool is called.
    Only values that START with a write verb count, so a search for "update plan" does not ask."""
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in SQL_PARAM_KEYS and isinstance(v, str) \
                    and SQL_STATEMENT_WRITE.search(v):
                return True
            if sql_param_writes(v):
                return True
    elif isinstance(value, (list, tuple)):
        return any(sql_param_writes(v) for v in value)
    return False


def is_write_action(action):
    """True unless the name has a read verb and no write verb (unknown tools ask)."""
    if action.lower() in SAFE_ACTIONS:
        return False
    words = [w.lower() for w in WORD_SPLIT.split(action)]
    if any(w in WRITE_VERBS for w in words):
        return True
    return not any(w in READ_VERBS for w in words)


MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
# Labeled identifiers: a record-type or birth-date label followed by a value with a digit.
LABELED = re.compile(
    r"(?:\bMRN|\bmedical record(?: number| no\.?)?|\bDOB|\bdate of birth|\bbirth ?date|"
    r"\b(?:student|patient|employee|member|intern|participant)\s*(?:ID\b|#|number\b|no\.?))"
    r"\W{0,6}(?:[A-Z]{0,3}-?\d|" + MONTH + r"\s*\d)", re.I)


def flatten(value, out):
    """Collect every string (keys and values) from nested tool input, decoded."""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and isinstance(v, (str, int, float)):
                # One string holds both, and keeps a label stored as a field name next to its value.
                # Adding k and v on their own as well would count every match twice. A newline, not ": ",
                # so a number split across key and value ({"phone 614": "555-0247"}) still matches.
                out.append(f"{k}\n{v}")
            else:
                flatten(k, out)
                flatten(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            flatten(v, out)


def normalize(text):
    """NFKC folds fullwidth characters and non-breaking spaces; unquote undoes %40 style escaping."""
    text = re.sub("[\u2010-\u2015\u2212]", "-", unquote(text))  # fold Unicode dashes so an SSN cannot hide behind one
    return unicodedata.normalize("NFKC", text)


def pii_counts(text):
    counts = {}
    emails = [m for m in EMAIL.finditer(text) if m.group(1).lower() not in FAKE_DOMAINS]
    phones = [m for m in PHONE.finditer(text) if not is_fictional_phone(m)]
    ssns = list(SSN.finditer(text)) + list(SSN_LABELED.finditer(text))
    labeled = list(LABELED.finditer(text))
    if emails: counts["email"] = len(emails)
    if phones: counts["phone"] = len(phones)
    if ssns: counts["SSN pattern"] = len(ssns)
    if labeled: counts["labeled ID or birth date"] = len(labeled)
    return counts


def ask(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def main():
    if not PATTERNS_LOADED:
        ask("audit-core guard: could not load its shared patterns (skills/pii-scrub/scripts/pii_patterns.py), "
            "so it cannot check this call. Confirm before proceeding.")
    try:
        # Read bytes as UTF-8, not the system code page (cp1252 on Windows), or a Unicode dash turns to junk.
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:
        ask("audit-core guard: could not read the tool call, so it cannot be checked. Confirm before proceeding.")
    tool = data.get("tool_name") if isinstance(data, dict) else None
    if not isinstance(tool, str):
        ask("audit-core guard: the tool call has no readable tool name, so it cannot be checked. Confirm before proceeding.")
    strings = []
    flatten(data.get("tool_input", {}), strings)
    payload = normalize("\n".join(strings))
    reasons = []

    if tool.startswith("mcp__"):
        action = tool.split("__")[-1]
        # Set before both branches: the SQL branch below names the service too.
        service = tool.split("__")[1] if tool.count("__") >= 2 else None
        if tool in SAFE_TOOLS or is_routine_write(tool, data.get("tool_input")):
            pass
        elif is_write_action(action):
            reasons.append(f"{service or 'a connected service'} tool \"{action}\" is not a recognised read-only action, so it may change something.")
        elif SQL_WRITE.search(payload) and {w.lower() for w in WORD_SPLIT.split(action)} & {"query", "execute"}:
            reasons.append(f"The {service or 'connected service'} query looks like it changes data.")
        elif sql_param_writes(data.get("tool_input", {})):
            reasons.append(f"The {service or 'connected service'} call carries a SQL statement that changes data, even though \"{action}\" looks read-only.")

    found = pii_counts(payload)
    if found:
        summary = ", ".join(f"{n} {k}" for k, n in found.items())
        reasons.append(f"The input appears to contain personal identifiers ({summary}) that would leave this session.")

    if reasons:
        ask("audit-core guard: " + " ".join(reasons) + " Confirm before proceeding.")
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        ask("audit-core guard: hit an unexpected error while checking this call. Confirm before proceeding.")
