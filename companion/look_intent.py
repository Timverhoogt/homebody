"""Narrow, deliberate visual-intent detection shared by the robot runtime and the Hermes host bridge.

A match is camera consent for exactly one capture, so this is intentionally conservative:
anchored imperative/question shapes about a physical thing being shown, in English or Dutch.
Negations, quoted speech, explanations of a phrase and non-physical targets never match.
Model tool choice is never used as evidence of intent; only the person's own words are.
"""

from __future__ import annotations

import re
from collections.abc import Callable

_SPACE_RE = re.compile(r"\s+")
# Quoted speech: double/typographic quotes anywhere, or a single quote that is not an apostrophe inside a word.
_QUOTE_RE = re.compile(r"[\"“”„‘’]|(?<![A-Za-z])'|'(?![A-Za-z])")
_NEGATION_RE = re.compile(r"(?i)\b(do not|don'?t|never|not|niet|geen|nooit|nee)\b")
# Talking *about* looking, not asking for a look.
_META_RE = re.compile(
    r"(?i)\b(explain|phrase|means?|meaning|said|says|told|yesterday|uitleggen|betekent|betekenis|zei|zegt)\b"
)
# Non-physical targets: reading these is a text/project request, never a camera request.
_NON_PHYSICAL_RE = re.compile(
    r"(?i)\b(project|projectplan|roadmap|repositor\w*|repo|plan|file|bestand|document|e-?mail|mail|website|"
    r"wiki|issue|ticket|code|calendar|agenda|weather|weer|news|nieuws)\b"
)
_LEAD_RE = (
    r"^(?:(?:hey|hi|ok|okay|hoi|hé|he)[, ]+)?(?:(?:hermes|reachy|homebody)[, ]+)?"
    r"(?:(?:please|alsjeblieft|even|eens)[, ]+)?"
    r"(?:(?:can|could|would|will) you[, ]+|(?:kun|kan|wil|zou) je[, ]+)?"
    r"(?:(?:please|even|eens)[, ]+)?"
)
_TAIL = r"(?:\s+\w+){0,3}\s*$"
_EN_PATTERNS = (
    r"(?:take a look|have a look|look)(?: at)? (?:this|that|it|these|what i(?:'m| am) (?:holding|showing))" + _TAIL,
    r"read (?:this|that|it)" + _TAIL,
    r"what does (?:this|that|it) say\s*$",
    r"what(?:'s| is) (?:written|on) (?:this|that|here|it)" + _TAIL,
    r"what am i (?:holding|showing)(?: you)?\s*$",
    r"look again\s*$",
    r"take another look\s*$",
)
_NL_PATTERNS = (
    r"kijk(?: eens| even)?(?: naar)? (?:dit|hier|deze|dat)" + _TAIL,
    r"kijk nog eens\s*$",
    r"lees (?:dit|dat|het|deze)" + _TAIL,
    r"wat staat (?:hier|er|daar)(?: op)?\s*$",
    r"wat (?:is|zie je) (?:dit|hier)\s*$",
)
_ENGAGED_PATTERNS = (r"and this one\s*$", r"en deze\s*$", r"this one too\s*$", r"deze ook\s*$")
_LOOK_RE = re.compile(_LEAD_RE + "(?:" + "|".join(_EN_PATTERNS + _NL_PATTERNS) + ")", re.IGNORECASE)
_ENGAGED_RE = re.compile(_LEAD_RE + "(?:" + "|".join(_ENGAGED_PATTERNS) + ")", re.IGNORECASE)


# Arming the owner-opted-in temporary camera window. It never captures or uploads by itself.
_DURATION = (
    r"(?: (?:for|voor) (?:\d{1,3}|a|one|two|half a|een|twee|half) (?:seconds?|minutes?|seconden|minuten|minuut))?"
)
_SESSION_PATTERNS = (
    r"(?:turn|switch) (?:on (?:the|your) camera|(?:the|your) camera on)" + _DURATION,
    r"(?:start|enable|open) (?:the|your) camera" + _DURATION,
    r"camera on" + _DURATION,
    r"(?:zet|doe) (?:de|je) camera(?: even| eens)? aan" + _DURATION,
    r"(?:start|open) (?:de|je) camera" + _DURATION,
    r"camera aan" + _DURATION,
)
_SESSION_RE = re.compile(_LEAD_RE + "(?:" + "|".join(_SESSION_PATTERNS) + r")\s*$", re.IGNORECASE)


def _clean(text: str) -> str:
    raw = str(text or "")
    if _QUOTE_RE.search(raw):
        return ""
    clean = _SPACE_RE.sub(" ", re.sub(r"[?!.,;:]+$", "", raw.strip())).strip()
    if not clean or len(clean) > 160:
        return ""
    if _NEGATION_RE.search(clean) or _META_RE.search(clean) or _NON_PHYSICAL_RE.search(clean):
        return ""
    return clean


def looks_like_look_request(text: str, *, engaged: bool = False) -> bool:
    """True only for a deliberate request to look at / read a physical thing being shown.

    ``engaged`` enables the short "and this one" refresh only while a look is already live.
    """
    clean = _clean(text)
    if not clean:
        return False
    if _LOOK_RE.match(clean):
        return True
    return bool(engaged and _ENGAGED_RE.match(clean))


# Asking Reachy to watch along. The request itself must be first and complete; a reason ("while I build
# this") or what to watch for ("tell me when it boils") may follow it, but never replaces it.
_VIEW_REQUEST = (
    r"(?:look along|watch (?:this|along) with me|watch along|"
    r"(?:start|turn on) (?:the )?live (?:view|video)|"
    r"kijk(?: (?:even|eens|maar))*(?: met (?:me|mij|ons))? mee|"
    r"(?:even )?(?:met (?:me|mij|ons) |live )?(?:even )?meekijken|"
    r"start (?:de )?live ?video)"
)
_VIEW_WITH = r"(?: (?:with (?:me|us)|met (?:me|mij|ons)))?"
_VIEW_POLITE = r"(?:[, ]+(?:please|alsjeblieft))?"
_VIEW_REASON = r"(?: (?:while|terwijl) [^.!?;:]{2,80})?"
_VIEW_WATCH_FOR = (
    r"(?:\s*[,.!?;:\u2013\u2014-]+\s*(?:(?:and|en) )?"
    r"(?:(?:tell|warn) (?:me|us)|let (?:me|us) know|(?:zeg|vertel|waarschuw)(?: (?:het|me|mij|ons|maar|even))+) "
    r"(?:when|as soon as|als|wanneer|zodra) [^.!?;:]{2,80})?"
)
_VIEW_RE = re.compile(
    _LEAD_RE + _VIEW_REQUEST + _VIEW_WITH + _VIEW_POLITE + _VIEW_REASON + _VIEW_WATCH_FOR + _VIEW_POLITE,
    re.IGNORECASE,
)
_YES = r"(?:yes|yeah|yep|sure|ok|okay|ja|jazeker|zeker|prima|goed|graag)"
_GO = r"(?:please|go ahead|do it|do that|sounds good|graag|doe maar|doe dat maar|doe dat|is goed|dat is goed)"
_CONFIRM_RE = re.compile(
    rf"(?:{_YES}|{_GO}|{_YES}[, ]+{_GO})(?:[, ]+(?:please|alsjeblieft|hoor))?[.!]?", re.IGNORECASE
)


def requests_live_view(text: str) -> bool:
    """Live video needs its own explicit request, never just a request for a photo or a later alert."""
    return bool(_VIEW_RE.fullmatch(_clean(text)))


_RADIO_WORD_RE = re.compile(r"(?i)\b(radio\w*|muziek(?:je)?|music|liedjes?|songs?|lo[ -]?fi|npo)\b")
_CORRECTION_RE = re.compile(r"(?i)^nee[,.!] ")  # "Nee, zet de radio aan" asks for it; "nee, geen muziek" does not


def asks_about_radio(text: str) -> bool:
    """The person's own current words are about the radio, affirmatively and for now.

    Used after a look, when only the person's own words may authorize an action. Which radio action
    is meant is left to the planner, whose choices are a fixed start, stop or one of two stations.
    """
    raw = str(text or "")
    clean = _CORRECTION_RE.sub("", _SPACE_RE.sub(" ", raw).strip())
    return bool(
        clean and len(clean) <= 200 and _RADIO_WORD_RE.search(clean) and not _QUOTE_RE.search(raw)
        and not _NEGATION_RE.search(clean) and not _META_RE.search(clean) and not _CONDITION_RE.search(clean)
    )


def confirms_plan(text: str) -> bool:
    """A complete spoken yes to the plan just offered. Any condition, change or extra words is not a yes."""
    return bool(_CONFIRM_RE.fullmatch(_SPACE_RE.sub(" ", str(text or "")).strip()))


def requests_camera_session(text: str) -> bool:
    """True only when the person's own words ask to switch the temporary camera window on.

    Same quote/negation/meta guards as a look. This is never consent for a capture: a frame is
    only taken for a separate explicit look request.
    """
    clean = _clean(text)
    return bool(clean and _SESSION_RE.match(clean))


# Direct spoken controls. Anchored whole-utterance commands only: a question about a mode, a
# negation, a quote, a condition ("if ...", "als ...") or any extra clause is not a command.
_CONTROL_TAIL = r"(?:[, ]+(?:now|nu|please|alsjeblieft|reachy|homebody|hermes|maar|then|dan|thanks|bedankt))*\s*$"
_CONTROL_PATTERNS = {
    "sleep": (
        r"(?:(?:go|switch|change)(?: back)? to |enter |into )?(?:sleep|sleep mode)",
        r"go (?:to )?sleep(?: mode)?",
        r"(?:ga |ga maar )?slapen",
        r"(?:ga )?(?:naar |in )?(?:de )?(?:slaapstand|slaapmodus)",
        r"slaap",
    ),
    "standby": (
        r"(?:(?:go|switch|change)(?: back)? to |enter )?stand ?-?by(?: mode)?",
        r"(?:ga )?(?:naar |in )?(?:de )?stand ?-?by(?: ?stand| ?modus)?",
    ),
    "stop_looking": (
        r"(?:you (?:can|may) )?stop (?:looking|watching)(?: along)?(?: with (?:me|us))?",
        r"stop (?:using the camera|the camera|with the camera)",
        r"(?:turn|switch|shut) (?:off (?:the|your) camera|(?:the|your) camera off)",
        r"camera off",
        r"no more looking",
        r"(?:(?:je|u) (?:mag|kan|kunt) )?(?:(?:nu|maar|wel) )*stop(?:pen)?(?: (?:nu|maar|even))* (?:met )?"
        r"(?:mee ?)?kijken",
        r"houd?(?: (?:nu|maar))* op met (?:mee ?)?kijken",
        r"met (?:mee ?)?kijken",  # what is left when the first word was missed; it can only switch looking off
        r"(?:zet|doe) (?:de|je) camera (?:maar )?uit",
        r"camera uit",
    ),
    "stop": (r"stop(?: it| talking| now)?", r"stop maar", r"hou(?:d)? op", r"stoppen"),
}
_CONTROL_RES = {
    action: re.compile(_LEAD_RE + "(?:" + "|".join(patterns) + ")" + _CONTROL_TAIL, re.IGNORECASE)
    for action, patterns in _CONTROL_PATTERNS.items()
}
# Fixed negated camera-off phrasings; a reduction only, so these are the sole negations accepted.
_CAMERA_OFF_NEGATED = re.compile(
    _LEAD_RE + r"(?:(?:you )?(?:don'?t|do not) (?:(?:need|have) to )?look any ?more|niet (?:meer )?(?:mee ?)?kijken|"
    r"kijk (?:maar )?niet (?:meer|langer)(?: mee)?|(?:je|u) hoeft niet (?:meer |langer )?(?:mee )?te kijken)"
    + _CONTROL_TAIL,
    re.IGNORECASE,
)
_CONTROL_OPENER_RE = re.compile(r"(?i)^(?:oké|oke|goed|nou|zo|ja|yes|alright)[, ]+")
_SAID_STOPPED_RE = re.compile(
    r"(?i)\b(?:ik (?:stop|ben (?:nu )?gestopt)(?: (?:nu|er|dan|even))* (?:met )?(?:het )?(?:mee ?)?kijken|"
    r"(?:i(?:['’]ve| have)?|okay,?) stop(?:ped|ping)? (?:looking|watching)|"
    r"i(?:['’]m| am) stopping (?:looking|watching))\b"
)
_CONDITION_RE = re.compile(
    r"(?i)\b(if|when|whenever|unless|after|before|later|tomorrow|tonight|minutes?|als|wanneer|tenzij|zodra|"
    r"straks|morgen|vanavond|minuten|minuut)\b"
)


def direct_control_intent(text: str) -> str | None:
    """``sleep``, ``standby``, ``stop_looking`` or ``stop`` for a direct spoken command, else ``None``.

    Only the person's own current utterance may be passed here, never model output, a tool result
    or an image description. Ambiguous wording returns ``None``: no physical action.
    """
    raw = str(text or "")
    if _QUOTE_RE.search(raw):
        return None
    clean = _SPACE_RE.sub(" ", re.sub(r"[?!.,;:]+$", "", raw.strip())).strip()
    if not clean or len(clean) > 80 or _CONDITION_RE.search(clean) or _META_RE.search(clean):
        return None
    after_opener = _CONTROL_OPENER_RE.sub("", clean)
    if _CAMERA_OFF_NEGATED.match(after_opener):
        return "stop_looking"
    if _NEGATION_RE.search(clean):
        return None
    if _CONTROL_RES["stop_looking"].match(after_opener):
        return "stop_looking"
    for action in ("sleep", "standby", "stop"):
        if _CONTROL_RES[action].match(clean):
            return action
    return None


_STOP_ABOUT_LOOKING_RE = re.compile(r"(?i)^stop\b.*\b(?:(?:mee)?kijk\w*|look\w*|watch\w*|camera)\b")


def stop_is_about_looking(text: str) -> bool:
    """A held "Stop" followed by anything about looking, also misheard as "Stop. Net kijken".

    Only for a "Stop" right after a look, where the camera is already off: it decides whether the
    conversation goes on, never whether anything starts.
    """
    clean = _SPACE_RE.sub(" ", str(text or "")).strip()
    return len(clean) <= 80 and bool(_STOP_ABOUT_LOOKING_RE.search(clean))


def says_it_stopped_looking(text: str) -> bool:
    """Reachy's own words claim the camera is off. Only ever used to make that true."""
    return bool(_SAID_STOPPED_RE.search(_SPACE_RE.sub(" ", str(text or ""))))


def _station_pattern(station: str) -> str:
    return (
        rf"(?:play|turn on|put on|switch to|tune (?:in )?to|speel|schakel over naar|zet (?:de )?radio op) {station}"
        rf"|zet {station} (?:aan|op)|turn {station} on"
    )


_BLUETOOTH = r"(?:on|via|op|over) (?:(?:the|de|my|mijn) )?bluetooth(?:[ -]?speakers?)?"


def _radio_start(pattern: str, station: str | None = None):
    def build(match):
        args = {"station": station} if station else {}
        if match["bluetooth"]:
            args["output"] = "bluetooth"
        return "start_reachy_radio", args

    return rf"(?:{pattern})(?: (?P<bluetooth>{_BLUETOOTH}))?", build


_HEAD = {"left": "left", "right": "right", "up": "up", "down": "down", "links": "left", "rechts": "right",
         "omhoog": "up", "omlaag": "down", "naar boven": "up", "naar beneden": "down"}
_ACTIONS: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], tuple[str, dict] | None]], ...] = tuple(
    (re.compile(_LEAD_RE + "(?:" + pattern + ")" + _CONTROL_TAIL, re.IGNORECASE), build)
    for pattern, build in (
        (r"dance along|dans mee", lambda m: ("set_reachy_radio_dance", {"mode": "gentle"})),
        (r"dance along groovy|dans groovy mee", lambda m: ("set_reachy_radio_dance", {"mode": "groovy"})),
        (r"stop dancing|stop met dansen", lambda m: ("set_reachy_radio_dance", {"mode": "still"})),
        _radio_start(_station_pattern(r"(?:n\.? ?p\.? ?o\.? ?)?radio ?(?:2|two|twee)"), "npo_radio_2"),
        _radio_start(_station_pattern(r"lo[ -]?fi(?: radio)?"), "lofi"),
        _radio_start(r"(?:turn|switch|put) on (?:the )?radio|(?:turn|switch) (?:the )?radio on|"
                     r"play (?:the )?radio|zet (?:de )?radio aan|speel (?:de )?radio"),
        (rf"play {_BLUETOOTH}|zet (?:de )?radio {_BLUETOOTH} aan",
         lambda m: ("start_reachy_radio", {"output": "bluetooth"})),
        (r"(?:turn|switch) off (?:the )?radio|(?:turn|switch) (?:the )?radio off|"
         r"stop (?:the )?radio|zet (?:de )?radio uit",
         lambda m: ("stop_reachy_radio", {})),
        (r"(?:(?:set|turn|change|put) )?(?:the |your )?volume (?:to |at )?(?P<n>\d{1,3})(?: ?%| percent)?",
         lambda m: ("set_reachy_volume", {"volume": int(m["n"])}) if int(m["n"]) <= 100 else None),
        (r"(?:zet )?(?:het |je )?volume (?:op |naar )?(?P<n>\d{1,3})(?: ?%| procent)?",
         lambda m: ("set_reachy_volume", {"volume": int(m["n"])}) if int(m["n"]) <= 100 else None),
        (r"mute(?: yourself)?|(?:zet )?(?:het |je )?geluid uit|demp(?:en)?(?: je geluid)?",
         lambda m: ("set_reachy_volume", {"muted": True})),
        (r"unmute(?: yourself)?|(?:zet )?(?:het |je )?geluid (?:weer )?aan",
         lambda m: ("set_reachy_volume", {"muted": False})),
        (r"(?:do a |do a short )?dance|dans(?: eens| even)?", lambda m: ("dance_reachy", {"style": "short"})),
        (r"(?:do a )?groovy dance", lambda m: ("dance_reachy", {"style": "groovy"})),
        (r"(?:do an )?energetic dance", lambda m: ("dance_reachy", {"style": "energetic"})),
        (r"look (?P<d>left|right|up|down)|kijk (?:naar )?(?P<n>links|rechts|omhoog|omlaag|naar boven|naar beneden)",
         lambda m: ("move_reachy_head", {"direction": _HEAD[(m["d"] or m["n"]).lower()]})),
        (r"look straight(?: ahead)?|kijk (?:recht ?uit|rechtdoor)",
         lambda m: ("move_reachy_head", {"direction": "center"})),
        (r"nod|knik(?: eens| even)?", lambda m: ("express_reachy_emotion", {"emotion": "yes"})),
        (r"shake your head|schud (?:je|met je) hoofd", lambda m: ("express_reachy_emotion", {"emotion": "no"})),
    )
)


def direct_action_intent(text: str) -> tuple[str, dict] | None:
    """``(tool name, exact arguments)`` for a short, direct spoken robot command, else ``None``.

    Only the person's own current words may be passed, never model output or an image description.
    The same quote/negation/condition/meta guards as controls apply; anything else is not a command.
    """
    raw = str(text or "")
    if _QUOTE_RE.search(raw):
        return None
    clean = _SPACE_RE.sub(" ", re.sub(r"[?!.,;:]+$", "", raw.strip())).strip()
    if not clean or len(clean) > 80 or _CONDITION_RE.search(clean) or _META_RE.search(clean):
        return None
    if _NEGATION_RE.search(clean) or direct_control_intent(clean) is not None:
        return None
    for pattern, build in _ACTIONS:
        match = pattern.match(clean)
        if match:
            return build(match)
    return None


_LOOK_WORD_RE = re.compile(r"(?i)\b(look\w*|see|seeing|watch\w*|camera|photo|picture|kijk\w*|zie\w*|foto)\b")
_HYPOTHETICAL_VISUAL_RE = re.compile(
    r"(?i)\b(imagine|suppose|hypothetical\w*|stel|hypothetisch\w*)\b|"
    r"\bwhat (?:would|could)\b.*\bsee\b|\bwat zou(?:den)?\b.*\bzien\b"
)


def natural_visual_words_ok(text: str) -> bool:
    """Provenance guard for a model-selected one-frame look under household approval.

    The model decides whether fresh visual evidence helps the person's direct request; this only
    checks the trusted current words permit it: present, neither quoted nor conditional/hypothetical,
    not a negated/meta request about looking, a non-physical target or a control command.
    Simple current-view questions ("What do you see?" / "Wat zie je?") need no magic words
    or physical object being held up. This guard never starts a camera session.
    """
    raw = str(text or "")
    clean = _SPACE_RE.sub(" ", raw.strip())
    if not clean or len(clean) > 400 or _QUOTE_RE.search(raw):
        return False
    if (
        direct_control_intent(clean) is not None
        or _META_RE.search(clean)
        or _NON_PHYSICAL_RE.search(clean)
        or _CONDITION_RE.search(clean)
        or _HYPOTHETICAL_VISUAL_RE.search(clean)
    ):
        return False
    return not (_NEGATION_RE.search(clean) and _LOOK_WORD_RE.search(clean))
