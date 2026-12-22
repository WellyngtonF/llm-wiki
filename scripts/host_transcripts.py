"""Where the hosts keep their session transcripts.

Both hosts let the user move their directory — `CLAUDE_CONFIG_DIR` for Claude
Code, `CODEX_HOME` for Codex — and a hook inherits the host's environment, so the
variable names the directory this very host writes to. The defaults stay on the
list because the scheduler's environment is not the host's. See
`docs/research/2026-09-17-a-moved-host-directory-is-still-the-host.md`.

Antigravity keeps a conversation under `<gemini dir>/<product>/brain/<id>/`, and
its gemini directory is `~/.gemini`, the one `GEMINI_HOME` names, or one per T3
Code provider instance under `~/.t3/userdata/providers/antigravity/` (ADR 0010).

T3 Code can also run Claude Code under a second account: a provider instance whose
`homePath` is its own `CLAUDE_CONFIG_DIR`. Each one is a Claude profile, an
installation like `~/.claude` (ADR 0024).
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

# (environment variable, default directory under home, where transcripts live inside it)
_HOSTS = (
    ("CLAUDE_CONFIG_DIR", ".claude", "projects"),
    ("CODEX_HOME", ".codex", "sessions"),
)
ANTIGRAVITY_PRODUCTS = ("antigravity", "antigravity-cli", "antigravity-ide", "antigravity-acp")
T3_ANTIGRAVITY_PROVIDERS = Path(".t3") / "userdata" / "providers" / "antigravity"
T3_SETTINGS = Path(".t3") / "userdata" / "settings.json"
T3_CLAUDE_DRIVER = "claudeAgent"
MAX_T3_SETTINGS_BYTES = 4 * 1024 * 1024


def _configured(environ: Mapping[str, str], variable: str) -> list[Path]:
    value = environ.get(variable, "").strip()
    return [Path(value).expanduser()] if value else []


def t3_antigravity_dirs(home: Path) -> list[Path]:
    """Each T3 Code Antigravity provider instance's gemini directory, sorted."""
    providers = home / T3_ANTIGRAVITY_PROVIDERS
    try:
        found = [entry for entry in providers.iterdir() if entry.is_dir()]
    except OSError:
        return []
    return sorted(entry for entry in found if not entry.is_symlink())


def _t3_provider_instances(home: Path) -> list[object]:
    """What T3 Code's settings list as provider instances; nothing when unreadable."""
    path = home / T3_SETTINGS
    try:
        if path.stat().st_size > MAX_T3_SETTINGS_BYTES:
            return []
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    instances = settings.get("providerInstances") if isinstance(settings, dict) else None
    return list(instances.values()) if isinstance(instances, dict) else []


def _claude_home_path(instance: object, home: Path) -> Path | None:
    """The absolute `homePath` of a Claude instance, `~` read as `home`."""
    if not isinstance(instance, dict) or instance.get("driver") != T3_CLAUDE_DRIVER:
        return None
    config = instance.get("config")
    value = config.get("homePath") if isinstance(config, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    path = home / text[2:] if text.startswith("~/") else Path(text)
    return path if path.is_absolute() else None


def _same_directory(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def claude_profiles(home: Path) -> list[Path]:
    """Every Claude configuration directory T3 Code adds to `~/.claude`, sorted (ADR 0024)."""
    home = Path(home)
    named = (_claude_home_path(item, home) for item in _t3_provider_instances(home))
    found = {path for path in named if path is not None and path.is_dir()}
    return sorted(path for path in found if not _same_directory(path, home / ".claude"))


def is_claude_profile(value: str, home: Path) -> bool:
    """True when a `CLAUDE_CONFIG_DIR` value names one of those profiles."""
    if not value.strip():
        return False
    named = Path(value.strip()).expanduser()
    return any(_same_directory(named, profile) for profile in claude_profiles(home))


def antigravity_gemini_dirs(environ: Mapping[str, str], home: Path) -> list[Path]:
    """`~/.gemini`, the one `GEMINI_HOME` names, then T3 Code's, without repeats."""
    dirs = [home / ".gemini", *_configured(environ, "GEMINI_HOME"), *t3_antigravity_dirs(home)]
    return list(dict.fromkeys(dirs))


def host_transcript_roots(
    environ: Mapping[str, str] | None = None, home: Path | None = None
) -> tuple[Path, ...]:
    """The default transcript directories, then the configured ones, without repeats."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else home
    roots: list[Path] = []
    for variable, directory, inner in _HOSTS:
        bases = [home / directory, *_configured(environ, variable)]
        roots.extend(base / inner for base in bases)
    roots.extend(profile / "projects" for profile in claude_profiles(home))
    for gemini in antigravity_gemini_dirs(environ, home):
        roots.extend(gemini / product / "brain" for product in ANTIGRAVITY_PRODUCTS)
    return tuple(dict.fromkeys(roots))
