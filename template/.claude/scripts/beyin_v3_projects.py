"""Folder-based project scope management (.beyin-projects.json) for explicit-project gates. No models."""
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
import tempfile
import unicodedata

from beyin_v3 import MANUAL_READ

try:
    from beyin_v3_preferences import read_settings_bytes
except ImportError:  # a 3.25.1 beyin_v3_preferences.py beside this file (interrupted update, rollback)
    def read_settings_bytes(path):
        return Path(path).read_bytes()

PROJECT_SCOPES_FILE = ".beyin-projects.json"
_PROJECT_JSON_LIMIT = 1024 * 1024


def _scope_path(value):
    if not isinstance(value, str):
        raise ValueError("project scope folder must be a string")
    folder = unicodedata.normalize("NFC", value.replace("\\", "/")).strip().strip("/")
    parts = folder.split("/")
    if not folder or value.strip().startswith(("/", "\\")) or re.match(r"[A-Za-z]:", folder) or ".." in parts or "." in parts:
        raise ValueError("project scope folder must be vault-relative")
    return folder


def _scope_key(value):
    return unicodedata.normalize("NFC", value.replace("\\", "/")).casefold()


def _scope_folder_exists(vault_root, folder):
    """Every configured folder must name a real vault folder under the matching rule.

    A mistyped or renamed folder would otherwise match nothing, and with shared_unscoped
    its notes would silently join every other project's scope.
    """
    current = Path(vault_root)
    for part in folder.split("/"):
        key = _scope_key(part)
        try:
            with os.scandir(current) as entries:
                match = next((entry.name for entry in entries if entry.is_dir() and _scope_key(entry.name) == key), None)
        except OSError:
            return False
        if match is None:
            return False
        current = current / match
    return True


def _scope_entry_label(value):
    """A bounded, quoted spelling of one configured entry for warnings."""
    text = value if isinstance(value, str) else repr(value)
    return repr(text[:120] + ("..." if len(text) > 120 else ""))


def _skipped_scope_targets(vault_root, value):
    """Scope keys of the vault folders a skipped entry may have meant; empty outside the vault.

    "" stands for the whole vault. A key only ever blocks records for every project (#419)
    and never grants a scope, so a generous guess cannot widen anything.
    """
    if not isinstance(value, str):
        return set()
    raw = unicodedata.normalize("NFC", value.replace("\\", "/")).strip()
    root = Path(vault_root)
    joined = raw if raw.startswith("/") or re.match(r"[A-Za-z]:", raw) else str(root).replace("\\", "/") + "/" + raw
    targets = [joined]
    # Follow links read-only, such as /var -> /private/var. Only an absolute path of this OS:
    # never a network share, nor a drive or root-relative path resolved against the process cwd.
    if os.path.isabs(joined) and not joined.startswith("//"):
        try:
            targets.append(os.path.realpath(joined))
        except (OSError, RuntimeError, ValueError):
            pass
    bases = [root]
    try:
        bases.append(root.resolve())
    except (OSError, RuntimeError, ValueError):
        pass
    keys = set()
    for base in bases:
        base = posixpath.normpath(_scope_key(str(base))).rstrip("/")
        for target in targets:
            target = posixpath.normpath(_scope_key(target))
            if target == base:
                keys.add("")
            elif target.startswith(base + "/"):
                keys.add(target[len(base) + 1:])
    return keys


def _scope_warning(message):
    try:
        sys.stderr.write("Warning: " + message + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _classify_scope_entries(vault_root, folders, warn):
    """Split configured entries into usable mappings and skipped ones, without raising (#419).

    A skipped entry (escaping or absolute path, empty project, folder assigned twice) blocks
    the vault folder it may name for every project; nothing it names becomes shared.
    """
    mapped, spelled, blocked = {}, {}, set()
    invalid, duplicate, missing = [], [], []

    def skip(raw, reason, targets):
        if warn:
            _scope_warning(f"skipped project scope entry {_scope_entry_label(raw)} in {PROJECT_SCOPES_FILE}: {reason}")
        blocked.update(targets)

    for raw, project in folders.items():
        try:
            folder = _scope_path(raw)
        except ValueError as exc:
            invalid.append(f"{raw}: {exc}")
            skip(raw, exc, _skipped_scope_targets(vault_root, raw))
            continue
        key = _scope_key(folder)
        if not isinstance(project, str) or not project.strip():
            invalid.append(f"{raw}: invalid project name")
            skip(raw, "project scope names must be non-empty strings", {key})
            continue
        if not _scope_folder_exists(vault_root, folder):
            missing.append(folder)
            if warn:
                _scope_warning(f"project scope folder not found in the vault: {folder}")
            # Retain the mapping so stale --no-sync rows never become shared notes.
        if mapped.get(key, project) != project:
            duplicate.append(f"{folder} (assigned to {mapped[key]} and {project})")
            skip(raw, "project scope folder is assigned twice", {key})
        mapped[key] = project
        spelled.setdefault(key, folder)
    for key in blocked:
        mapped.pop(key, None)
    return {"mapped": mapped, "spelled": spelled, "blocked": blocked,
            "invalid_entries": invalid, "duplicate_folders": duplicate, "missing_folders": missing}


def _unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("duplicate JSON key")
        values[key] = value
    return values


def _invalid_constant(_value):
    raise ValueError("invalid JSON number")


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_mode, info.st_nlink)


def _read_strict_json(path, *, private=False):
    """Read a bounded, single regular file and return its revision evidence."""
    limit = _PROJECT_JSON_LIMIT
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
            or getattr(info, "st_reparse_tag", 0) or info.st_size > limit):
        raise ValueError("unsafe project settings")
    if os.name == "posix" and (
            not info.st_mode & 0o444
            or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise ValueError("unreadable project settings")
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))
    stamp = _file_stamp(info)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if _file_stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError("project settings changed")
        raw = stream.read(limit + 1)
        if len(raw) != info.st_size or _file_stamp(path.lstat()) != stamp:
            raise ValueError("project settings changed")
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant)
    return data, (*stamp, hashlib.sha256(raw).hexdigest())


def _real_component(parent, name):
    """Use the directory entry's spelling after proving it is the requested object."""
    path = parent / name
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or not info.st_ino
            or getattr(info, "st_reparse_tag", 0)):
        raise ValueError("unsafe project folder")
    with os.scandir(parent) as entries:
        names = set()
        for entry in entries:
            if entry.name == name:
                break
            names.add(entry.name)
        else:
            # Windows DirEntry.stat can omit device and inode. lstat on the
            # enumerated path has the identity needed to prove case/Unicode aliases.
            aliases = [alias for alias in names if os.path.samestat(info, (parent / alias).lstat())]
            if len(aliases) != 1:
                raise ValueError("ambiguous project folder")
            path = parent / aliases[0]
    if not os.path.samestat(info, path.lstat()):
        raise ValueError("project folder changed")
    return path


def canonical_directory(path):
    """Canonical spelling with no links or relative traversal, even in ancestors."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("project folder must be absolute")
    # Windows resolves drive/volume spelling apart from individual directory entries.
    root = Path(os.path.realpath(path.anchor, strict=True))
    for part in path.parts[1:]:
        root = _real_component(root, part)
    return root


def _strict_scope_entries(vault, folders):
    mapped, blocked, missing, identities = {}, set(), set(), {}
    for raw, project in folders.items():
        # Keep the disk spelling. The loose lookup's NFC/casefold key is unsuitable here.
        spelling = raw.replace("\\", "/").strip()
        path = Path(posixpath.normpath(spelling))
        try:
            _scope_path(raw)
            valid = "//" not in spelling
        except ValueError:
            valid = False
        if path.is_absolute():
            if path.parts[:len(vault.parts)] != vault.parts:
                # It cannot grant a scope. An unverified absolute spelling could
                # still name a folder in the vault on a case-insensitive volume.
                raise ValueError("unsafe absolute project scope")
            path = Path(*path.parts[len(vault.parts):])
        if ".." in path.parts or path.drive:
            raise ValueError("escaping project scope")

        current = vault
        for index, part in enumerate(path.parts):
            try:
                current = _real_component(current, part)
            except FileNotFoundError:
                missing.add(current.parts[len(vault.parts):] + path.parts[index:])
                break
        else:
            key = current.parts[len(vault.parts):]
            if not key or not valid or not isinstance(project, str) or not project.strip():
                blocked.add(key)
                continue
            info = current.lstat()
            identity = (info.st_dev, info.st_ino)
            if identities.setdefault(identity, key) != key:
                blocked.update((identities[identity], key))
            if mapped.setdefault(key, (project, identity)) != (project, identity):
                blocked.add(key)
    return {"folders": mapped, "blocked": blocked, "missing_folders": missing}


def _read_selective_scopes(vault):
    vault = canonical_directory(vault)
    data, revision = _read_strict_json(vault / PROJECT_SCOPES_FILE)
    if revision is None:
        return None
    if (not isinstance(data, dict) or data.keys() - {"folders", "shared_unscoped"}
            or not isinstance(data.get("folders", {}), dict)
            or type(data.get("shared_unscoped", False)) is not bool):
        raise ValueError("invalid project scopes")
    return dict(_strict_scope_entries(vault, data.get("folders", {})), revision=revision)


def read_project_scopes(vault_root, *, strict=False):
    """None when the vault has no scope file: every gate keeps its exact-field behavior.

    folders maps a vault-relative folder to a project; a record's own non-empty project
    field wins. shared_unscoped lets a project query also see records no folder or field
    assigns to any project. Another project's records never enter a project's scope.
    Missing folders are skipped with a warning so unrelated projects remain fully functional.
    An invalid entry is skipped with a warning (#419): the folder it may name is blocked for
    every project and shared_unscoped stays off until it is fixed. A malformed file still
    fails closed. Strict mode is silent and returns real component keys, identities
    and a file revision for selective recording. An unsafe read raises.
    """
    if strict:
        return _read_selective_scopes(vault_root)
    path = Path(vault_root) / PROJECT_SCOPES_FILE
    if path.is_symlink():
        raise ValueError("project scopes must be a regular vault-local file")
    if not path.exists():
        return None
    try:
        data = json.loads(read_settings_bytes(path).decode("utf-8-sig"))
    except (ValueError, OSError, RecursionError) as exc:  # RecursionError: nested too deeply
        raise ValueError("invalid project scopes file; expected JSON") from exc
    if not isinstance(data, dict) or set(data) - {"folders", "shared_unscoped"}:
        raise ValueError("project scopes accept only folders and shared_unscoped")
    folders = data.get("folders", {})
    shared = data.get("shared_unscoped", False)
    if not isinstance(folders, dict) or not isinstance(shared, bool):
        raise ValueError("folders must be an object and shared_unscoped a boolean")
    entries = _classify_scope_entries(vault_root, folders, warn=True)
    skipped = bool(entries["invalid_entries"] or entries["duplicate_folders"])
    if skipped and shared:
        _scope_warning(f"shared_unscoped stays off until the skipped {PROJECT_SCOPES_FILE} entries are fixed")
    # Longest folder first, so a nested folder can belong to a different project.
    return {
        "folders": sorted(entries["mapped"].items(), key=lambda item: -len(item[0])),
        "shared_unscoped": shared and not skipped,
        "blocked": sorted(entries["blocked"], key=len, reverse=True),
        "missing_folders": entries["missing_folders"],
    }


def check_project_scopes(vault_root):
    """Inspect .beyin-projects.json for doctor. Reads only local file and vault directory names."""
    path = Path(vault_root) / PROJECT_SCOPES_FILE
    if not path.exists() and not path.is_symlink():
        return {"status": "absent", "folders": {}, "shared_unscoped": False,
                "missing_folders": [], "duplicate_folders": [], "invalid_entries": [], "warnings": []}
    if path.is_symlink():
        return {"status": "error", "error": "project scopes must be a regular vault-local file",
                "folders": {}, "shared_unscoped": False, "missing_folders": [],
                "duplicate_folders": [], "invalid_entries": [], "warnings": ["symlink_not_allowed"]}
    try:
        from beyin_v3 import load_json  # nested too deeply reads as the same JSONDecodeError
    except ImportError:  # a 3.25.0 beyin_v3.py beside this file: the handler below takes any error
        load_json = json.loads
    try:
        data = load_json(read_settings_bytes(path).decode("utf-8-sig"))
    except Exception as exc:
        if type(exc) is ValueError:  # a pipe, device or folder under this name: named, never waited on
            return {"status": "error", "error": str(exc),
                    "folders": {}, "shared_unscoped": False, "missing_folders": [],
                    "duplicate_folders": [], "invalid_entries": [], "warnings": ["not_a_regular_file"]}
        return {"status": "error", "error": f"invalid JSON: {type(exc).__name__}",
                "folders": {}, "shared_unscoped": False, "missing_folders": [],
                "duplicate_folders": [], "invalid_entries": [], "warnings": ["invalid_json"]}
    if not isinstance(data, dict):
        return {"status": "error", "error": "expected JSON object",
                "folders": {}, "shared_unscoped": False, "missing_folders": [],
                "duplicate_folders": [], "invalid_entries": [], "warnings": ["not_an_object"]}
    unknown_keys = sorted(set(data) - {"folders", "shared_unscoped"})
    if unknown_keys:
        return {"status": "error", "error": "unsupported keys: " + ", ".join(unknown_keys),
                "folders": {}, "shared_unscoped": False, "missing_folders": [],
                "duplicate_folders": [], "invalid_entries": [], "warnings": ["unsupported_keys"]}
    folders = data.get("folders", {})
    shared = data.get("shared_unscoped", False)
    if not isinstance(folders, dict) or not isinstance(shared, bool):
        return {"status": "error", "error": "folders must be an object and shared_unscoped a boolean",
                "folders": {}, "shared_unscoped": False, "missing_folders": [],
                "duplicate_folders": [], "invalid_entries": [], "warnings": ["invalid_types"]}

    entries = _classify_scope_entries(vault_root, folders, warn=False)
    missing_folders = entries["missing_folders"]
    duplicate_folders = entries["duplicate_folders"]
    invalid_entries = entries["invalid_entries"]
    missing_keys = {_scope_key(folder) for folder in missing_folders}
    valid_folders = {entries["spelled"][key]: project for key, project in entries["mapped"].items()
                     if key not in missing_keys}

    warnings = []
    if missing_folders:
        warnings.append(f"missing_folders: {len(missing_folders)}")
    if duplicate_folders:
        warnings.append(f"duplicate_folders: {len(duplicate_folders)}")
    if invalid_entries:
        warnings.append(f"invalid_entries: {len(invalid_entries)}")

    skipped = bool(duplicate_folders or invalid_entries)
    status = "error" if skipped else ("warning" if missing_folders else "ok")
    return {
        "status": status,
        "folders": valid_folders,
        "shared_unscoped": shared,
        # What explicit project reads actually apply while skipped entries remain (#419).
        "shared_unscoped_effective": shared and not skipped,
        "blocked_folders": sorted(key or "." for key in entries["blocked"]),
        "missing_folders": missing_folders,
        "duplicate_folders": duplicate_folders,
        "invalid_entries": invalid_entries,
        "warnings": warnings,
    }


def _save_project_scopes(vault_root, data):
    path = Path(vault_root) / PROJECT_SCOPES_FILE
    content = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, temp_path = tempfile.mkstemp(prefix=".beyin-projects-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def manage(vault_root, action, folder=None, project=None, shared_unscoped=None):
    # Only real edits take the writer lock, which creates .beyin-note-write/ in the vault.
    # Listing, an unknown action and --shared-unscoped outside add (#607) are refused or
    # answered by _manage before any write, so they must leave the vault untouched.
    if action not in ('add', 'remove', 'prune') or (shared_unscoped is not None and action != 'add'):
        return _manage(vault_root, action, folder, project, shared_unscoped)
    from types import SimpleNamespace
    from beyin_v3_notes import locked
    with locked(SimpleNamespace(root=Path(vault_root).resolve())):
        return _manage(vault_root, action, folder, project, shared_unscoped)


def _manage(vault_root, action, folder=None, project=None, shared_unscoped=None):
    """CLI handler for beyin.py project-scope list|add|remove|prune."""
    if shared_unscoped is not None and action != "add":
        raise ValueError("--shared-unscoped is only supported with project-scope add; "
                         "use project-scope add --folder <existing-folder> --project <project> "
                         "--shared-unscoped on|off")
    vault_root = Path(vault_root)
    path = vault_root / PROJECT_SCOPES_FILE

    if action == "list":
        report = check_project_scopes(vault_root)
        report["action"] = "list"
        return report

    if path.is_symlink():
        raise ValueError('project scopes must be a regular vault-local file')
    if path.exists():
        # Never replace malformed user configuration with an empty object.
        data = json.loads(read_settings_bytes(path).decode('utf-8-sig'))
        if (not isinstance(data, dict) or set(data) - {'folders', 'shared_unscoped'} or
                not isinstance(data.get('folders', {}), dict) or
                not isinstance(data.get('shared_unscoped', False), bool)):
            raise ValueError('invalid project scopes configuration; preserve and repair it first')
        # prune is the repair: it removes the entries these checks refuse (#419).
        for configured_folder, configured_project in (data.get('folders', {}).items() if action != "prune" else ()):
            try:
                _scope_path(configured_folder)
            except ValueError as exc:
                # Name the entry; prune or a manual edit repairs it (#419).
                raise ValueError(f"{exc}: {_scope_entry_label(configured_folder)} in {PROJECT_SCOPES_FILE}; "
                                 "fix it or run project-scope prune") from None
            if not isinstance(configured_project, str) or not configured_project.strip():
                raise ValueError(f"project scope names must be non-empty strings: "
                                 f"{_scope_entry_label(configured_folder)} in {PROJECT_SCOPES_FILE}; "
                                 "fix it or run project-scope prune")

    if action == "add":
        if not folder or not isinstance(project, str) or not project.strip():
            raise ValueError("project-scope add requires both --folder and --project")
        folder_norm = _scope_path(folder)
        if not _scope_folder_exists(vault_root, folder_norm):
            raise ValueError("project scope folder not found in the vault: " + folder_norm)
        data = {}
        if path.exists():
            try:
                data = json.loads(read_settings_bytes(path).decode("utf-8-sig"))
            except Exception as exc:
                raise ValueError(f"existing {PROJECT_SCOPES_FILE} is invalid JSON: {exc}") from exc
            if not isinstance(data, dict):
                data = {}
        folders = data.get("folders", {})
        if not isinstance(folders, dict):
            folders = {}
        # An explicit add reassigns this folder's existing normalized spelling.
        for existing in list(folders):
            if _scope_key(existing) == _scope_key(folder_norm):
                del folders[existing]
        folders[folder_norm] = project.strip()
        data["folders"] = folders
        if shared_unscoped is not None:
            data["shared_unscoped"] = (shared_unscoped == "on")
        elif "shared_unscoped" not in data:
            data["shared_unscoped"] = False
        _save_project_scopes(vault_root, data)
        return {"status": "saved", "action": "add", "folder": folder_norm, "project": project.strip(),
                "folders": folders, "shared_unscoped": data["shared_unscoped"]}

    if action == "remove":
        if not folder:
            raise ValueError("project-scope remove requires --folder")
        folder_norm = _scope_path(folder)
        if not path.exists():
            raise ValueError(f"{PROJECT_SCOPES_FILE} does not exist")
        try:
            data = json.loads(read_settings_bytes(path).decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"existing {PROJECT_SCOPES_FILE} is invalid JSON: {exc}") from exc
        folders = data.get("folders", {})
        if not isinstance(folders, dict):
            raise ValueError(f"{PROJECT_SCOPES_FILE} folders must be an object")

        target_key = _scope_key(folder_norm)
        matched_folder = next((f for f in folders if _scope_key(f) == target_key), None)
        if not matched_folder:
            raise ValueError(f"folder not found in project scopes: {folder_norm}")
        del folders[matched_folder]
        data["folders"] = folders
        _save_project_scopes(vault_root, data)
        return {"status": "saved", "action": "remove", "folder": matched_folder,
                "folders": folders, "shared_unscoped": data.get("shared_unscoped", False)}

    if action == "prune":
        if not path.exists():
            return {"status": "ok", "action": "prune", "pruned": [], "message": f"{PROJECT_SCOPES_FILE} absent", "folders": {}}
        try:
            data = json.loads(read_settings_bytes(path).decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"existing {PROJECT_SCOPES_FILE} is invalid JSON: {exc}") from exc
        folders = data.get("folders", {})
        if not isinstance(folders, dict):
            raise ValueError(f"{PROJECT_SCOPES_FILE} folders must be an object")
        # A missing folder, and an entry the scope reader skips as invalid (#419): a path that is
        # not vault-relative, or an empty or non-string project. Every other entry stays as written.
        pruned, invalid, missing = [], [], []
        for raw_folder, configured_project in list(folders.items()):
            try:
                norm = _scope_path(raw_folder)
            except ValueError as exc:
                reason = str(exc)
            else:
                if not isinstance(configured_project, str) or not configured_project.strip():
                    reason = "project scope names must be non-empty strings"
                elif not _scope_folder_exists(vault_root, norm):
                    reason = None
                else:
                    continue
            pruned.append(raw_folder)
            if reason:
                invalid.append(f"{_scope_entry_label(raw_folder)}: {reason}")
            else:
                missing.append(raw_folder)
            del folders[raw_folder]
        if pruned:
            data["folders"] = folders
            _save_project_scopes(vault_root, data)
            return {"status": "saved", "action": "prune", "pruned": pruned, "pruned_invalid": invalid,
                    "pruned_missing": missing, "folders": folders,
                    "shared_unscoped": data.get("shared_unscoped", False)}
        return {"status": "ok", "action": "prune", "pruned": [], "message": "no missing folders to prune",
                "folders": folders, "shared_unscoped": data.get("shared_unscoped", False)}

    raise ValueError("unknown project-scope action: " + str(action))





def candidate_project_folders(vault_root=None) -> list[str]:
    """Candidate project parent folders for rule discovery and project resolution (#467).
    Prioritizes standard conventions and discovers root directories ending with
    '-Projects' or '-Projeler' (such as official template '🏰 300-Projects').
    """
    seen = set()
    result = []

    def add(name: str):
        if name and name not in seen:
            seen.add(name)
            result.append(name)

    for folder in ('projects', 'Projeler', 'projeler', 'Projects', '🏰 300-Projects', '300-Projects'):
        add(folder)

    if vault_root is not None:
        try:
            root = Path(vault_root)
            if root.is_dir():
                for entry in sorted(root.iterdir()):
                    if entry.is_dir() and not entry.is_symlink():
                        name = entry.name
                        lower = name.lower()
                        if (
                            lower.endswith(('-projects', '-projeler', '_projects', '_projeler')) or
                            lower in ('projects', 'projeler')
                        ):
                            add(name)
        except OSError:
            pass

    return result


def is_project_parent_folder(name: str, vault_root=None) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if name in candidate_project_folders(vault_root):
        return True
    lower = name.lower()
    return (
        lower in ('projects', 'projeler') or
        lower.endswith(('-projects', '-projeler', '_projects', '_projeler'))
    )


def trusted_project(vault, payload: dict, harness: str) -> str | None:
    """Resolve identity from the explicit payload or a configured vault folder."""
    project = payload.get("project")
    if isinstance(project, str) and project.strip():
        return project

    from beyin_v3_bridge import working_directory

    current = working_directory(payload, harness)
    try:
        root = Path(vault).resolve(strict=True)
        if current is None or not current.is_relative_to(root) or not current.is_dir():
            return None
        scopes = read_project_scopes(root)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if scopes is None:
        return None

    target = _scope_key(current.relative_to(root).as_posix())

    def contains(folder):
        return folder == target or target.startswith(folder + "/")

    matches = [(folder, name) for folder, name in scopes.get("folders", ()) if contains(folder)]
    if not matches:
        return None
    folder, name = matches[0]  # read_project_scopes orders the longest match first.
    if len(matches) > 1 and len(matches[1][0]) == len(folder):
        return None
    if any(len(key) >= len(folder) and contains(key) for key in scopes.get("blocked", ())):
        return None
    return name


def timed_read_options(now, timed_project):
    """Leave the manual default to the store, including an engine loaded under another name."""
    options = {"now": now}
    if timed_project is not MANUAL_READ:
        options["timed_project"] = timed_project
    return options


def resolve_active_project(vault, cwd):
    """Resolve the active project name from the current working directory.
    Matches .beyin-projects.json rules and standard/discovered project folders.
    Also handles sibling/external repositories outside the vault.
    Returns None if unscoped or ambiguous.
    """
    if vault is None or cwd is None:
        return None
    try:
        vault_root = Path(vault).resolve(strict=True)
        current = Path(cwd).resolve(strict=True)
    except (RuntimeError, OSError, TypeError, ValueError):
        # Handle symlink loops, deleted directories, or permission issues gracefully
        return None

    try:
        scopes = read_project_scopes(vault_root)
    except ValueError:
        scopes = None

    if not current.is_relative_to(vault_root):
        cand_names = [current.name]
        for p in current.parents:
            if p == p.parent:
                break
            cand_names.append(p.name)
            if len(cand_names) >= 4:
                break
        # Consider all discovery sources at each depth before walking outward.
        for cand in cand_names:
            cand_key = _scope_key(cand)
            mapped = {project for folder, project in (scopes or {}).get("folders", [])
                      if cand_key in (_scope_key(project), _scope_key(folder.split("/")[-1]))}
            if mapped:
                return next(iter(mapped)) if len(mapped) == 1 else None
            for folder in candidate_project_folders(vault_root):
                target = vault_root / folder / cand
                if target.is_dir() and not target.is_symlink():
                    return cand
        return None

    try:
        rel_path = current.relative_to(vault_root).as_posix()
    except (ValueError, TypeError):
        return None

    if scopes and "folders" in scopes:
        target = _scope_key(rel_path)
        # A folder named only by a skipped entry never takes its parent's project (#419).
        blocked = max((len(key) for key in scopes.get("blocked", ())
                       if key in ("", target) or target.startswith(key + "/")), default=-1)
        for folder, project in scopes.get("folders", []):
            if target == folder or target.startswith(folder + "/"):
                if len(folder) > blocked:
                    return project
                break

    parts = rel_path.split("/")
    if len(parts) >= 2 and is_project_parent_folder(parts[0], vault_root):
        return parts[1]

    return None


def _project_rule_triggers(store, query, *, now=None, timed_project=MANUAL_READ):
    """Read opted-in triggers only from current, agent-visible Markdown rule records."""
    from beyin_v3 import _status_allowed
    from beyin_v3_recap import source_filter
    timed_read = timed_read_options(now, timed_project)
    allowed = None
    superseded = None
    with store._connect() as db:
        rows = db.execute("""
            SELECT m.source, r.payload FROM markdown_sources m JOIN records r ON r.id=m.id
            WHERE m.source LIKE '%/Kurallar.md' AND instr(r.payload, '"tetikler"') > 0
        """).fetchall()
    matched = set()
    for source, payload in rows:
        path = Path(source)
        folder = _scope_key(path.parent.as_posix())
        if path.name != 'Kurallar.md':
            continue
        record = json.loads(payload)
        if not _status_allowed(record, None):
            continue
        triggers = record.get('tetikler')
        if not isinstance(triggers, list) or not any(
            isinstance(term, str) and _query_mentions(_scope_key(term.strip()), query) for term in triggers
        ):
            continue
        if allowed is None:
            allowed = source_filter(store.vault_root, store.state_dir)
        if allowed(source):
            if superseded is None:
                superseded = store._superseded_ids()
            if record['id'] in superseded:
                continue
            snapshot = store.source_snapshot([path.name], source_directory=path.parent.as_posix(),
                                             budget_chars=2048, **timed_read)
            if any(item['source'] == source for item in snapshot['records']):
                matched.add(folder)
    return matched


def _query_mentions(key, query):
    # casefold() keeps İ as i + U+0307 and ı apart from i: "izmir", "İZMİR" and "İzmir" name one project.
    key, query = (text.replace('i\u0307', 'i').replace('ı', 'i') for text in (key, query))
    return len(key) >= 3 and re.search(r'(?<![\w\-])' + re.escape(key) + r'(?![\w\-])', query)


def resolve_project_from_query(vault, query, *, store=None, require_trigger=False,
                               now=None, timed_project=MANUAL_READ):
    """Detect if the query explicitly mentions a known project scope from the vault.
    Returns the canonical project name if exactly one known project is mentioned,
    or None if ambiguous (multiple mentioned) or none mentioned.
    """
    if not vault or not query or not isinstance(query, str) or not query.strip():
        return None
    try:
        vault_root = Path(vault).resolve(strict=True)
    except (RuntimeError, OSError, TypeError, ValueError):
        return None

    q_folded = _scope_key(query)
    trigger_folders = set()
    if store is not None:
        import sqlite3
        try:
            trigger_folders = _project_rule_triggers(store, q_folded, now=now, timed_project=timed_project)
        except (ValueError, OSError, sqlite3.Error):
            pass  # An unavailable index cannot disable explicit project-name matching.
    if require_trigger and not trigger_folders:
        return None

    try:
        scopes = read_project_scopes(vault_root)
    except ValueError:
        scopes = None

    known = {}
    folders = {}
    if scopes and "folders" in scopes:
        for folder, proj in scopes.get("folders", []):
            folders[_scope_key(folder)] = proj
            known.setdefault(_scope_key(proj), set()).add(proj)
            base = folder.split("/")[-1]
            if base:
                known.setdefault(_scope_key(base), set()).add(proj)

    for folder in candidate_project_folders(vault_root):
        p_dir = vault_root / folder
        if p_dir.is_dir():
            try:
                for cand in p_dir.iterdir():
                    if cand.is_dir() and not cand.is_symlink():
                        folders.setdefault(_scope_key(cand.relative_to(vault_root).as_posix()), cand.name)
                        known.setdefault(_scope_key(cand.name), {cand.name})
            except OSError:
                pass

    if not known:
        return None

    triggers = {folders[folder] for folder in trigger_folders if folder in folders}
    matches = set(triggers)
    for key, canon in known.items():
        if _query_mentions(key, q_folded):
            matches.update(canon)
    if len(matches) == 1 and (triggers or not require_trigger):
        return next(iter(matches))
    return None
