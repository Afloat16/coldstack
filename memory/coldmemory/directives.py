"""Local detection only. Destructive and release requests require direct owner input."""
import re

_PREFIX = r"(?:(?:okay|ok|please|btw|actually|for now|on second thought|can you|could you|would you|i'd like you to)[, ]+)*"
_SAME_TURN = re.compile(
    _PREFIX + r"(?:"
    r"(?:(?:keep|make) (?:this|that|it) )?off[- ]the[- ]record"
    r"|(?:keep|treat) (?:this|that|it) (?:strictly )?(?:private|confidential|between us)"
    r"|(?:don't|do not|never|no need to) (?:save|store|remember|record|retain|memorize|log) "
    r"(?:(?:any of |anything from )?(?:this|that|it)(?: (?:after this (?:chat|session)|later|anywhere))?"
    r"|what i (?:just )?(?:told you|shared|said)"
    r"|[a-z0-9 -]{1,100} (?:in|to) (?:your )?(?:long[- ]term |persistent )?memory)"
    r"|(?:don't|do not|never) (?:remember|memorize|retain) my [a-z0-9 -]{1,80}"
    r"|(?:don't|do not) (?:keep|make|create) (?:a |any )?(?:memory|note|record) of (?:this|that|it)"
    r"|(?:use (?:this|that|it) )?(?:(?:just|only) for (?:this|the current|today's) (?:chat|session|conversation)"
    r"|for (?:this|the current) (?:chat|session|conversation) only)"
    r"|incognito mode)(?: please)?(?=$|[.,:;!?])"
)
_PRIVATE = re.compile(
    r"\b(?:off[- ]the[- ]record|(?:do not|don't|never) (?:save|store|remember|record|retain|memorize|log)\b"
    r"|(?:keep|treat) (?:this|that|it) (?:strictly )?(?:private|confidential|between us)"
    r"|(?:don't|do not|never) (?:add|put|keep|save|commit) .{0,90} (?:memory|records?)\b"
    r"|(?:just |only )for (?:this|the current|today's) (?:chat|session|conversation)\b"
    r"|for (?:this|the current) (?:chat|session|conversation) only\b|incognito mode\b"
    r"|(?:don't|do not|never) (?:keep|make|create) (?:a |any )?(?:memory|note|record) of\b"
    r"|(?:no need to|please avoid) (?:remember|save|saving|remembering|storing) (?:that|this|it)\b"
    r"|(?:not|don't|do not) (?:carry|take|bring) .{1,80} (?:into|to) (?:future|other|another) (?:chat|session|conversation)s?\b)"
)
_TARGET = r"(?:(?:we (?:talked|spoke) about|about) )?(?:(?:my|the|our) )?(.+?)"
_PATTERNS = {
    "withhold": (
        r"(?:don't|do not|please don't|avoid) (?:bring up|mention|use|share|discuss|refer to|talk about) " + _TARGET,
        r"(?:set|put) " + _TARGET + r" aside",
        r"(?:withhold|hold back|ignore|shelve|pause using|stop using|answer without using) " + _TARGET,
    ),
    "release": (
        r"(?:you (?:can|may) (?:go back to )?|resume )(?:use|using|share|sharing|mention|discuss|bring up) " + _TARGET,
    ),
    "forget": (
        r"(?:forget|erase|delete|remove|discard) " + _TARGET + r"(?: from (?:your )?memory)?",
    ),
}
_REQUESTS = [(action, re.compile(_PREFIX + pattern)) for action, forms in _PATTERNS.items() for pattern in forms]
_END = re.compile(r" (?:for now|temporarily|until .+|again|now|please)$")


def _normalize(text):
    return " ".join(text.lower().replace("’", "'").split())


def incognito(text):
    if not isinstance(text, str):
        return False
    return any(_SAME_TURN.match(_normalize(part)) for part in re.split(r"[.!?;\n]+", text))


def _direct(text):
    text = _normalize(text).strip(" .!?")
    if incognito(text) or _PRIVATE.search(text):
        return "incognito", ""
    if not text or re.search(r"\bdon't forget\b|\bdo not forget\b|[\x22`]", text):
        return None, ""
    for action, pattern in _REQUESTS:
        match = pattern.fullmatch(text)
        if match:
            target = match[1].strip(" ,")
            if action == "withhold":
                target = _END.sub("", target)
            elif action == "release":
                target = re.sub(r" (?:again|now)$", "", target)
            if action == "forget" and target.startswith("to "):
                return None, ""
            return action, target
    return None, ""


def parse(text):
    """Broader suggestions have no executable target."""
    action, target = _direct(text)
    if action:
        return action, target
    text = _normalize(text)
    if re.search(r"""["`]|(?:don't|do not|never) (?:forget|erase|delete)|^(?:how|why|what|can we) """, text):
        return None, ""
    if re.search(r"\b(?:you (?:may|can)|feel free to|it's (?:ok|okay|fine) to|go ahead and) "
                 r"(?:now |start |go back to )?(?:use|using|refer|mention|share|include|discuss|bring up)\b"
                 r"|\b(?:lift|remove|end) (?:the |that )?(?:hold|restriction|pause)\b", text):
        return "release", ""
    if re.search(r"\b(?:for now|temporarily|until |for the (?:next|time being)|for a while|just for today)"
                 r"|\b(?:without (?:considering|using)|leave out|hold off|set aside|avoid mentioning|disregard)\b"
                 r"|\b(?:don't|do not|stop) (?:mention|bring|share|factor|rely|use|using|include|reference)\b", text):
        if re.search(r"\b(?:avoid|don't|do not|stop|without|leave|ignore|skip|exclude|pause|hold|aside|disregard|keep out|not use|refrain)\b", text):
            return "withhold", ""
    if re.search(r"(?:^|[.!?,] |\bplease |\byou )(?:forget(?! to )|delete|erase|purge|wipe|discard)\b"
                 r"|\b(?:remove|clear|drop|delete|erase)\b.{0,120}\b(?:memory|record|history|saved|stored)\b", text):
        return "forget", ""
    return None, ""


def detect(text):
    return parse(text)[0]


def request(folder, text):
    from . import ledger, memory_control

    action, target = parse(text)
    if action == "incognito" and incognito(text):
        return "incognito"
    if not action or not re.fullmatch(r"[a-z0-9 -]+", target):
        raise ValueError("use a single direct control request naming a key")
    keys = {d.key for d in ledger.load(folder)} | memory_control.policy(folder).keys()
    name = target.replace("-", " ")
    matches = [k for k in keys if re.search(r"\b" + re.escape(k.replace("-", " ")) + r"\b", name)]
    if len(matches) != 1 or matches[0].replace("-", " ") != name:
        raise ValueError("name one unambiguous existing key or use the explicit control command")
    ledger.control(folder, action, matches[0])
    return "withhold (explicit release required)" if action == "withhold" else action
