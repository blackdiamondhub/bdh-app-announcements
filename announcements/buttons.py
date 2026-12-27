"""The announcement buttons and playing them.

Buttons live in the app's state as a list of dicts:
``{"id", "title", "icon", "message", "speakers"}``, where ``speakers`` is
``None`` for "All speakers" or a list of speaker ids. Older buttons hold
Home Assistant entity ids (``media_player.kitchen``); they are switched to the
hub's native ids (``sonos:RINCON_...``) the first time they are loaded. Both
forms play.
"""
import logging
import time
import uuid

from bdh_sdk.alerts import MAX_TTS_TEXT
from bdh_sdk.plugins import as_list
from bdh_sdk.settings import app_setting
from bdh_sdk.storage import app_state

log = logging.getLogger(__name__)

APP = "announcements"
KEY = "buttons"
MAX_BUTTONS = 20
MAX_TITLE = 40
MAX_MESSAGE = MAX_TTS_TEXT
ICONS = ("utensils", "car", "bed", "bullhorn", "person-walking",
         "gift", "phone", "book", "dog", "bell")
DEFAULT_ICON = "bullhorn"
KNOWN_TTL = 60  # seconds between speaker lookups for the homepage
NOT_SET_UP = "isn't set up"  # in the hub's error when it has no Home Assistant

_known = {"ids": None, "at": None}
_converted = {"done": False, "at": None}


def load():
    buttons = app_state(APP).get(KEY) or []
    buttons = [b for b in buttons if isinstance(b, dict) and b.get("id")]
    if not _converted["done"]:
        buttons = _convert_saved(buttons)
    return buttons


def native_map(ids):
    """``{id: native id}`` for ``ids`` (unknown ones map to themselves).

    Raises when the hub can't be asked."""
    from bdh_sdk import speakers as sp

    ids = list(dict.fromkeys(ids))
    out = sp.canonical(ids)
    if len(out) != len(ids):  # two of them were the same speaker
        out = [sp.canonical([i])[0] for i in ids]
    return dict(zip(ids, out))


def native(ids):
    """``ids`` as the hub's native ids, unchanged when the hub can't say."""
    ids = list(ids)
    try:
        mapping = native_map(ids)
    except Exception as exc:
        log.warning("couldn't look up native speaker ids: %s", exc)
        return list(dict.fromkeys(ids))
    return list(dict.fromkeys(mapping.get(i, i) for i in ids))


def _convert_saved(buttons):
    """Switch saved Home Assistant speaker ids to native ids, once.

    When the hub can't be asked the buttons are left as they are (they still
    play) and it is tried again a minute later."""
    now = time.monotonic()
    if _converted["at"] is not None and now - _converted["at"] < KNOWN_TTL:
        return buttons
    _converted["at"] = now
    ids = [s for b in buttons for s in (b.get("speakers") or [])]
    if ids:
        try:
            mapping = native_map(ids)
        except Exception as exc:
            log.warning("couldn't convert saved speaker ids, keeping them: %s", exc)
            return buttons
        changed = 0
        for b in buttons:
            if b.get("speakers"):
                new = list(dict.fromkeys(mapping.get(s, s) for s in b["speakers"]))
                if new != b["speakers"]:
                    b["speakers"] = new
                    changed += 1
        if changed:
            save(buttons)
            log.info("converted the speaker ids of %d button(s) to native ids", changed)
    _converted["done"] = True
    return buttons


def save(buttons):
    app_state(APP).set(KEY, buttons)


def find(button_id):
    return next((b for b in load() if b["id"] == button_id), None)


def clean(post_title, post_icon, post_message, mode, picked):
    """Validated button fields from a form; raises ValueError."""
    title = " ".join(str(post_title or "").split())[:MAX_TITLE]
    message = " ".join(str(post_message or "").split())
    if not title:
        raise ValueError("A button needs a name.")
    if not message:
        raise ValueError("A button needs something to say.")
    if len(message) > MAX_MESSAGE:
        raise ValueError(f"Keep what to say to {MAX_MESSAGE} characters (it has {len(message)}).")
    icon = post_icon if post_icon in ICONS else DEFAULT_ICON
    speakers = None
    if mode == "pick":
        speakers = list(dict.fromkeys(s for s in picked if s))
        if not speakers:
            raise ValueError("Pick at least one speaker, or play on all speakers.")
    return {"title": title, "icon": icon, "message": message, "speakers": speakers}


def add(fields):
    buttons = load()
    if len(buttons) >= MAX_BUTTONS:
        raise ValueError(f"You can have up to {MAX_BUTTONS} buttons.")
    button = {"id": uuid.uuid4().hex[:10], **fields}
    save(buttons + [button])
    return button


def update(button_id, fields):
    buttons = load()
    for b in buttons:
        if b["id"] == button_id:
            b.update(fields)
            save(buttons)
            return b
    raise KeyError(button_id)


def delete(button_id):
    save([b for b in load() if b["id"] != button_id])


def move(button_id, step):
    buttons = load()
    i = next((n for n, b in enumerate(buttons) if b["id"] == button_id), None)
    j = None if i is None else i + step
    if i is not None and 0 <= j < len(buttons):
        buttons[i], buttons[j] = buttons[j], buttons[i]
        save(buttons)


def all_speakers():
    raw = app_setting(APP, "speakers", None)
    return as_list(raw) if raw else []


def volume():
    try:
        return max(0, min(100, int(app_setting(APP, "volume", 50))))
    except (TypeError, ValueError):
        return 50


def chime():
    value = app_setting(APP, "chime", "westminster")
    return None if value in (None, "", "none") else value


def forget_speakers():
    _known.update(ids=None, at=None)
    _converted.update(done=False, at=None)


def known_speakers():
    """Ids of the speakers the hub has (both their Home Assistant and native
    ids), or None when it has none to give.

    Looked up at most every ``KNOWN_TTL`` seconds. When Home Assistant is
    unreachable the last list is kept, so a blip doesn't hide the buttons;
    when the hub has no Home Assistant set up there are no speakers at all.
    """
    from bdh_sdk import speakers as sp

    now = time.monotonic()
    if _known["at"] is not None and now - _known["at"] < KNOWN_TTL:
        return _known["ids"]
    try:
        listed = [sid for sid, _name in sp.list_speakers()]
        ids = frozenset(listed) | frozenset(native(listed))
    except Exception as exc:
        log.warning("couldn't list speakers: %s", exc)
        ids = None if NOT_SET_UP in str(exc) else _known["ids"]
    _known.update(ids=ids, at=now)
    return ids


def targets(button):
    return button.get("speakers") or all_speakers()


def playable(button):
    """Whether at least one of the button's speakers exists on the hub."""
    known = known_speakers()
    return bool(known) and any(s in known for s in targets(button))


def play(button):
    """Announce ``button``; returns a short result for the user."""
    from bdh_sdk import speakers as sp

    speakers = targets(button)
    if not speakers:
        raise sp.AnnounceError('No speakers set up. Pick them under Settings › Announcements.')
    result = sp.announce(button["message"], speakers, volume=volume(), chime=chime(), voice=None, detail=True)
    return summary(result)


# Statuses that mean the hub chose not to play there (a wall screen overnight, or one this app
# may not use), as opposed to a speaker that failed or is offline.
SKIPPED = {"quiet": "{names} {verb} quiet overnight", "unsupported": "{names} skipped"}


def _labels():
    """``{id: label}`` from the hub, without the picker's " - offline"; {} when it can't say."""
    from bdh_sdk import speakers as sp

    try:
        return {sid: name.removesuffix(" - offline") for sid, name in sp.list_speakers()}
    except Exception as exc:  # noqa: BLE001 - the labels only word the result
        log.warning("couldn't list speakers: %s", exc)
        return {}


def _names(ids, labels):
    names = [labels.get(s) or "a speaker" for s in ids]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def summary(result):
    """The short result of ``announce(detail=True)``: only ``played`` counts as announced, skips
    are said apart from failures, and "didn't respond" is kept for failed and offline speakers."""
    from bdh_sdk import speakers as sp

    played = [s for s, status in result.items() if status == "played"]
    missed = [s for s, status in result.items() if status != "played" and status not in SKIPPED]
    skipped = {status: [s for s, st in result.items() if st == status] for status in SKIPPED}
    if not played and missed and not any(skipped.values()):
        raise sp.AnnounceError("announcement failed on every speaker")
    labels = _labels() if any(skipped.values()) else {}
    skips = [SKIPPED[status].format(names=_names(ids, labels), verb="is" if len(ids) == 1 else "are")
             for status, ids in skipped.items() if ids]
    if played:
        noun = "speaker" if len(played) == 1 else "speakers"
        text = f"Announced on {len(played)} {noun}"
    else:
        text = "Not announced"
    if missed:
        text += f", {len(missed)} didn't respond"
    if skips:
        text += "; " + "; ".join(s[0].upper() + s[1:] for s in skips)
    return text
