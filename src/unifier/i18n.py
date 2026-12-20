"""Language preference and the shortcut CLI's Chinese/English messages.

The machine contract (command names, target IDs, JSON field names and native
package-manager diagnostics) is never translated.  This module only translates
the user-facing shortcut layer and wraps native diagnostics with one sentence
in the selected language.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from unifier.errors import UnifierError


SUPPORTED = ("zh-CN", "en")
PREFERENCE_FILE = "settings.json"
LOCALE_FILES = ("/etc/locale.conf", "/etc/default/locale")
LOCALE_KEYS = ("LC_ALL", "LC_MESSAGES", "LANG")

_DATA = json.loads(Path(__file__).with_name("i18n_catalogs.json").read_text(encoding="utf-8"))
_CATALOGS = _DATA["catalogs"]
_TEXTS = _DATA["texts"]
HELP = _DATA["help"]


def normalize_language(value: str) -> str:
    lowered = str(value).strip().lower().replace("_", "-")
    if lowered in {"zh", "zh-cn", "zh-hans", "zh-hans-cn"}:
        return "zh-CN"
    if lowered in {"en", "en-us", "en-gb", "c", "posix"}:
        return "en"
    if lowered.startswith("zh"):
        return "zh-CN"
    if lowered:
        return "en"
    return "en"


def preference_path(root: Path) -> Path:
    return Path(root) / PREFERENCE_FILE


def read_preference(root: Path) -> str | None:
    path = preference_path(root)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("language")
    if value in SUPPORTED:
        return value
    return None


def _read_locale_file(path: str) -> str | None:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    for key in LOCALE_KEYS:
        value = values.get(key)
        if value:
            return value
    return None


def resolve(root: Path, environ: dict | None = None,
            locale_files: tuple[str, ...] | None = None) -> dict:
    """Return language plus the source that selected it.

    Explicit preference wins.  Then LC_ALL, LC_MESSAGES, LANG, the distribution
    locale files and finally English.  Target names never choose a language.
    """
    values = dict(os.environ if environ is None else environ)
    preference = read_preference(root)
    if preference is not None:
        return {"language": preference, "source": "explicit",
                "preference": preference, "locale_value": None}
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = values.get(key)
        if value:
            return {"language": normalize_language(value), "source": key,
                    "preference": None, "locale_value": value}
    for path in (LOCALE_FILES if locale_files is None else locale_files):
        value = _read_locale_file(path)
        if value:
            label = "locale.conf" if path.endswith("locale.conf") else "default/locale"
            return {"language": normalize_language(value), "source": label,
                    "preference": None, "locale_value": value}
    return {"language": "en", "source": "default",
            "preference": None, "locale_value": None}


def save_preference(root: Path, language: str | None) -> None:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = preference_path(root)
    payload = {}
    if path.is_file():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(current, dict):
                payload = current
        except (OSError, json.JSONDecodeError):
            payload = {}
    if language is None:
        payload.pop("language", None)
    else:
        payload["language"] = language
    payload["schema_version"] = 1
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=".unifier-", dir=root)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def translate(language_code: str, key: str, **values) -> str:
    catalog = _CATALOGS.get(language_code) or _CATALOGS["en"]
    template = catalog.get(key) or _CATALOGS["en"].get(key) or key
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def source_label(language_code: str, source: str) -> str:
    return translate(language_code, "source." + source, source=source)


def command_specs(language: str) -> list[tuple[str, str]]:
    """Ordered shortcut command list used by top-level help."""
    return [
        ("init", _TEXTS[language]["init"]),
        ("configure", _TEXTS[language]["configure"]),
        ("list", _TEXTS[language]["list"]),
        ("status", _TEXTS[language]["status"]),
        ("dirs", _TEXTS[language]["dirs"]),
        ("path", _TEXTS[language]["path"]),
        ("ls", _TEXTS[language]["ls"]),
        ("install", _TEXTS[language]["install"]),
        ("offer", _TEXTS[language]["offer"]),
        ("run", _TEXTS[language]["run"]),
        ("start", _TEXTS[language]["start"]),
        ("stop", _TEXTS[language]["stop"]),
        ("adopt", _TEXTS[language]["adopt"]),
        ("language", _CATALOGS[language]["cli.language_summary"]),
        ("help", _CATALOGS[language]["cli.help_summary"]),
    ]


def full_help(language: str) -> str:
    lines = [
        _CATALOGS[language]["cli.tagline"],
        "",
        _CATALOGS[language]["cli.usage"],
        "",
        _CATALOGS[language]["cli.commands"],
    ]
    for name, summary in command_specs(language):
        lines.append(f"  {name:<10} {summary}")
    lines.extend(["", _CATALOGS[language]["cli.help_hint"]])
    return "\n".join(lines)
