# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Files sent to a model with a prompt (the "attachments" param of prompt and run_agent).

Each attachment names a file in the app's storage: {"path": "...", "provider": "..."}. Files are
read through the storage module with the caller's path scoping, so a user can attach only files they could read
themselves, never another user's. Everything is checked before the first file is read: the list,
the file types Kirak sends, and whether the model reads that type.
"""
from typing import Any, Dict, List, Optional

from kirak.core.exceptions import KirakException, ValidationError

MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

# The types Anthropic, OpenAI and Gemini all read, by file extension.
MEDIA_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "pdf": "application/pdf",
}
_FIELD = "attachments"


async def load_attachments(ai: Any, raw: Any, model: str, current_user: Any) -> List[Any]:
    """The files of raw as pydantic-ai BinaryContent, in order; [] when there are none."""
    if raw is None or raw == []:
        return []
    items = _checked(raw)
    media_types = [MEDIA_TYPES[_extension(item["path"])] for item in items]
    _refuse_unreadable(model, media_types)
    storage = _storage(ai)

    from pydantic_ai.messages import BinaryContent
    from kirak.storage.operations.manage import read_file

    contents = []
    for item, media_type in zip(items, media_types):
        data = await read_file(storage, item["path"], item.get("provider"), MAX_ATTACHMENT_BYTES, current_user)
        contents.append(BinaryContent(data=data, media_type=media_type))
    return contents


def user_prompt(text: str, contents: List[Any]) -> Any:
    """The prompt pydantic-ai is given: the text alone, or the text followed by the files."""
    return [text, *contents] if contents else text


def _checked(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValidationError("attachments must be a list of {\"path\": ...} objects", field=_FIELD)
    if len(raw) > MAX_ATTACHMENTS:
        raise ValidationError(f"attachments takes at most {MAX_ATTACHMENTS} files", field=_FIELD)
    for item in raw:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path.strip():
            raise ValidationError("Each attachment needs a \"path\": a file in the app's storage "
                                  "(upload the file first)", field=_FIELD)
        provider = item.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValidationError("An attachment's \"provider\" is a storage instance name", field=_FIELD)
        if _extension(path) not in MEDIA_TYPES:
            raise ValidationError(f"Attachment '{path}': file type not supported; send "
                                  f"{', '.join(sorted(MEDIA_TYPES))}", field=_FIELD)
    return raw


def _extension(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _refuse_unreadable(model: str, media_types: List[str]) -> None:
    profile = _model_profile(model)
    for media_type in dict.fromkeys(media_types):
        if not _reads(profile, media_type):
            raise ValidationError(f"Model '{model}' cannot read {media_type} files", field=_FIELD)


def _model_profile(model: str) -> Dict[str, Any]:
    from pydantic_ai.models import infer_model
    return infer_model(model).profile


def _reads(profile: Dict[str, Any], media_type: str) -> bool:
    """Whether the model's pydantic-ai profile says it reads this type of file."""
    if media_type.startswith("image/"):
        listed: Optional[frozenset] = profile.get("supported_image_media_types")
        return profile.get("supports_image_input", True) and (listed is None or media_type in listed)
    listed = profile.get("supported_document_media_types")
    return profile.get("supports_document_input", True) and (listed is None or media_type in listed)


def _storage(ai: Any) -> Any:
    storage = getattr(ai._kirak_instance, "storage", None)
    if storage is None:
        raise KirakException("attachments need the storage module: enable \"storage\" in kirak.json",
                             code="AI_CONFIGURATION_ERROR", status_code=500)
    return storage
