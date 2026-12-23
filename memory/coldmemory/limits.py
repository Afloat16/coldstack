"""Time limits whose only job is to stop a hang. Work that hits one says so with NOTICE instead of returning nothing."""

SAFETY_SECONDS = 5.0
SAFETY_MS = SAFETY_SECONDS * 1000
# The installed Claude Code, Codex and OpenCode hooks are killed after 5 seconds, so a hook stops itself just before.
HOOK_SECONDS = 4.5
# How long a hook waits for the watcher before it answers by itself.
WATCHER_SECONDS = 2.0
NOTICE = "ColdMemory hit its safety time limit, so this answer may be missing notes."
UNSAVED = "ColdMemory hit its safety time limit before it finished saving, so this turn may not be recorded."


def noted(text):
    return text if NOTICE in text else NOTICE + ("\n" + text if text else "")
