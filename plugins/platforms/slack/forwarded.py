"""Pure helpers for Slack shared-message (forwarded-message) payloads.

Slack puts a shared message in ``attachments`` and reuses the same flags for
an automatic preview of a message that was already written by the bot.  Keep
that distinction and the nested-file merging in one place so live messages,
thread history, and thread-root media use identical rules.
"""

from collections.abc import Iterable, Mapping
from typing import Any


_MESSAGE_UNFURL_FLAGS = ("is_share", "is_msg_unfurl", "is_reply_unfurl")
_FILE_ID_FIELDS = ("id", "file_id")
_FILE_URL_FIELDS = ("url_private_download", "url_private", "permalink")


def _as_mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _message_sources(attachment: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    """Yield an attachment and any nested message objects once each."""
    pending = [attachment]
    seen: set[int] = set()
    while pending:
        source = pending.pop(0)
        marker = id(source)
        if marker in seen:
            continue
        seen.add(marker)
        yield source
        for key in ("message", "original_message"):
            nested = _as_mapping(source.get(key))
            if nested is not None:
                pending.append(nested)
        # Slack's message_blocks entries wrap the original message, rather than
        # being Block Kit blocks themselves (ConversationsHistoryResponse).
        for entry in source.get("message_blocks") or []:
            if isinstance(entry, Mapping):
                nested = _as_mapping(entry.get("message"))
                if nested is not None:
                    pending.append(nested)


def is_message_unfurl_attachment(attachment: Any) -> bool:
    """Return whether Slack marked *attachment* as a shared/message unfurl."""
    mapping = _as_mapping(attachment)
    return bool(mapping and any(mapping.get(flag) for flag in _MESSAGE_UNFURL_FLAGS))


def is_explicit_share_attachment(attachment: Any) -> bool:
    """Return whether Slack explicitly marked the attachment as a user share."""
    mapping = _as_mapping(attachment)
    return bool(mapping and mapping.get("is_share"))


def forwarded_author_id(attachment: Any) -> str:
    """Return the original author's Slack user id, when the payload includes it."""
    mapping = _as_mapping(attachment)
    if mapping is None:
        return ""
    for source in _message_sources(mapping):
        value = source.get("author_id") or source.get("user")
        if value:
            return str(value)
    return ""


def is_self_echo_attachment(attachment: Any, bot_uid: str = "") -> bool:
    """Return whether a message-preview attachment repeats this bot's own message.

    ``is_share`` is an explicit user action.  Keep it even when the original
    author happens to be this bot: the user deliberately forwarded that
    message and the agent must see the quote.  The author check is only used
    for automatic/reply unfurls.  Missing author data fails open so a real
    forwarded message is not silently discarded.
    """
    return bool(
        is_message_unfurl_attachment(attachment)
        and not is_explicit_share_attachment(attachment)
        and bot_uid
        and forwarded_author_id(attachment) == str(bot_uid)
    )


def iter_forwarded_attachments(
    attachments: Any, bot_uid: str = ""
) -> Iterable[Mapping[str, Any]]:
    """Yield real shared-message attachments, excluding known self echoes."""
    if not isinstance(attachments, (list, tuple)):
        return
    for attachment in attachments:
        mapping = _as_mapping(attachment)
        if mapping is None:
            continue
        if is_message_unfurl_attachment(mapping) and not is_self_echo_attachment(mapping, bot_uid):
            yield mapping


def forwarded_attachment_block_sets(attachment: Any) -> list[list[Mapping[str, Any]]]:
    """Return ``blocks``/``message_blocks`` payloads from all message objects."""
    mapping = _as_mapping(attachment)
    if mapping is None:
        return []
    result: list[list[Mapping[str, Any]]] = []
    seen: set[str] = set()
    for source in _message_sources(mapping):
        for key in ("message_blocks", "blocks"):
            value = source.get(key)
            if isinstance(value, Mapping) and isinstance(value.get("blocks"), list):
                value = value["blocks"]
            elif isinstance(value, Mapping):
                value = [value]
            if not isinstance(value, (list, tuple)):
                continue
            blocks = [block for block in value if isinstance(block, Mapping) and block.get("type")]
            if not blocks:
                continue
            # Slack can include both ``message_blocks`` and a copied ``blocks``
            # field. Avoid rendering an identical payload twice.
            marker = repr(blocks)
            if marker in seen:
                continue
            seen.add(marker)
            result.append(blocks)
    return result


def iter_forwarded_files(attachments: Any, bot_uid: str = "") -> Iterable[Mapping[str, Any]]:
    """Yield files nested in real forwarded attachments only."""
    for attachment in iter_forwarded_attachments(attachments, bot_uid=bot_uid):
        for source in _message_sources(attachment):
            files = source.get("files")
            if not isinstance(files, (list, tuple)):
                continue
            for file_obj in files:
                mapping = _as_mapping(file_obj)
                if mapping is not None:
                    yield mapping


def _file_identity(file_obj: Mapping[str, Any]) -> tuple[str, str] | None:
    for key in _FILE_ID_FIELDS:
        value = file_obj.get(key)
        if value:
            return "id", str(value)
    for key in _FILE_URL_FIELDS:
        value = file_obj.get(key)
        if value:
            return "url", str(value)
    return None


def merge_slack_files(
    event_files: Any, attachments: Any, bot_uid: str = ""
) -> list[dict[str, Any]]:
    """Merge direct and forwarded files, preserving order and removing duplicates.

    Records with the same identity contribute missing fields without replacing
    a usable URL with richer display metadata. Files without a stable identity
    are retained rather than guessed to be duplicates.
    """
    merged: list[dict[str, Any]] = []
    positions: dict[tuple[str, str], int] = {}

    def add(file_obj: Mapping[str, Any]) -> None:
        record = dict(file_obj)
        identity = _file_identity(record)
        if identity is None:
            merged.append(record)
            return
        existing_position = positions.get(identity)
        if existing_position is None:
            positions[identity] = len(merged)
            merged.append(record)
            return
        existing = merged[existing_position]
        for key, value in record.items():
            if value and not existing.get(key):
                existing[key] = value
        # The hydrated record is already available; retaining the stub marker
        # would unnecessarily require another files.info permission check.
        if (existing.get("url_private_download") or existing.get("url_private")) and (
            existing.get("file_access") == "check_file_info"
        ):
            del existing["file_access"]

    if isinstance(event_files, (list, tuple)):
        for file_obj in event_files:
            mapping = _as_mapping(file_obj)
            if mapping is not None:
                add(mapping)
    for file_obj in iter_forwarded_files(attachments, bot_uid=bot_uid):
        add(file_obj)
    return merged


def normalize_forwarded_attachment(attachment: dict) -> dict:
    """Project SDK message envelopes onto the upstream renderer's attachment shape."""
    result = dict(attachment)
    for source in _message_sources(attachment):
        for key, value in source.items():
            if value and not result.get(key):
                result[key] = value
    result["author_id"] = forwarded_author_id(attachment)
    block_sets = forwarded_attachment_block_sets(attachment)
    result["blocks"] = [block for blocks in block_sets for block in blocks]
    result["message_blocks"] = []
    result["files"] = merge_slack_files(None, [attachment])
    return result
